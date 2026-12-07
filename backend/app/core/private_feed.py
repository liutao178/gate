from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional

from app.core.fill_ingest import ingest_orders, ingest_user_trades
from app.core.notifier import notifier
from app.core.reconciler import reconciler
from app.core.gate_endpoints import futures_ws_host
from app.core.shared_bus import bus
from app.database import SessionLocal, get_system_settings

logger = logging.getLogger(__name__)


class PrivateFeed:
    """Gate private WS: orders / positions / user trades → event-driven reconcile."""

    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._conn = None
        self._last_event_ms = 0
        self._debounce: dict[str, float] = {}

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._running = True
        self._task = asyncio.create_task(self._run(), name="private_feed")

    async def stop(self) -> None:
        self._running = False
        await self._close_conn()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _close_conn(self) -> None:
        if self._conn is not None:
            try:
                close = getattr(self._conn, "close", None)
                if callable(close):
                    res = close()
                    if asyncio.iscoroutine(res):
                        await res
            except Exception:
                pass
            self._conn = None

    def _schedule_reconcile(self, symbol: str | None, reason: str) -> None:
        key = symbol or "*"
        now = time.time()
        last = self._debounce.get(key, 0)
        if now - last < 1.0:
            return
        self._debounce[key] = now
        asyncio.create_task(self._reconcile_safe(symbol, reason), name=f"recon-evt-{key}")

    def _schedule_ingest(self, kind: str, result: Any) -> None:
        fn = ingest_orders if kind == "orders" else ingest_user_trades
        asyncio.create_task(self._ingest_safe(fn, result, kind), name=f"ingest-{kind}")

    async def _ingest_safe(self, fn: Any, result: Any, kind: str) -> None:
        try:
            await fn(result)
        except Exception as exc:  # noqa: BLE001 - ingestion must never take the feed down
            logger.warning("private %s ingest failed: %s", kind, exc)

    async def _reconcile_safe(self, symbol: str | None, reason: str) -> None:
        try:
            result = await reconciler.run(trigger="EVENT", symbol=symbol)
            bus.reconcile_ok = bool(result.get("ok"))
            bus.private_ws_status = "CONNECTED"
            logger.debug("private evt reconcile %s ok=%s", reason, result.get("ok"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("event reconcile failed: %s", exc)
            bus.private_ws_status = "DEGRADED"

    async def _run(self) -> None:
        while self._running:
            try:
                async with SessionLocal() as session:
                    settings = await get_system_settings(session)
                    if settings.execution_mode == "DRY_RUN" or settings.mock_market:
                        bus.private_ws_status = "DISABLED"
                        await asyncio.sleep(5)
                        continue
                    if settings.execution_mode == "LIVE":
                        key = settings.gate_live_api_key_enc or ""
                        secret = settings.gate_live_api_secret_enc or ""
                        test_net = False
                    else:
                        key = settings.gate_testnet_api_key_enc or ""
                        secret = settings.gate_testnet_api_secret_enc or ""
                        test_net = True
                    if not key or not secret:
                        bus.private_ws_status = "NO_CREDENTIALS"
                        await asyncio.sleep(10)
                        continue
                await self._ws_loop(api_key=key, api_secret=secret, test_net=test_net)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                bus.private_ws_status = "RECONNECT"
                logger.warning("private_feed error: %s", exc)
                await asyncio.sleep(3)

    async def _ws_loop(self, *, api_key: str, api_secret: str, test_net: bool) -> None:
        try:
            from gate_ws import Configuration, Connection
            from gate_ws.futures import (
                FuturesOrderChannel,
                FuturesPositionsChannel,
                FuturesUserTradesChannel,
            )
        except Exception as exc:  # noqa: BLE001
            bus.private_ws_status = "IMPORT_ERROR"
            logger.error("gate-ws private import failed: %s", exc)
            await asyncio.sleep(10)
            return

        conf = Configuration(
            app="futures",
            settle="usdt",
            test_net=test_net,
            host=futures_ws_host(test_net),
            api_key=api_key,
            api_secret=api_secret,
            max_retry=20,
            ping_interval=5,
        )
        conn = Connection(conf)
        self._conn = conn

        def _extract_symbol(payload: Any) -> Optional[str]:
            if isinstance(payload, dict):
                return payload.get("contract") or payload.get("symbol")
            if isinstance(payload, list) and payload:
                first = payload[0]
                if isinstance(first, dict):
                    return first.get("contract") or first.get("symbol")
            return None

        def on_orders(_channel: Any, response: Any) -> None:
            try:
                self._last_event_ms = int(time.time() * 1000)
                result = getattr(response, "result", None) or response
                symbol = _extract_symbol(result)
                self._schedule_ingest("orders", result)
                self._schedule_reconcile(symbol, "orders")
            except Exception as exc:  # noqa: BLE001
                logger.debug("orders callback: %s", exc)

        def on_positions(_channel: Any, response: Any) -> None:
            try:
                self._last_event_ms = int(time.time() * 1000)
                result = getattr(response, "result", None) or response
                symbol = _extract_symbol(result)
                self._schedule_reconcile(symbol, "positions")
            except Exception as exc:  # noqa: BLE001
                logger.debug("positions callback: %s", exc)

        def on_trades(_channel: Any, response: Any) -> None:
            try:
                self._last_event_ms = int(time.time() * 1000)
                result = getattr(response, "result", None) or response
                symbol = _extract_symbol(result)
                self._schedule_ingest("usertrades", result)
                self._schedule_reconcile(symbol, "usertrades")
            except Exception as exc:  # noqa: BLE001
                logger.debug("usertrades callback: %s", exc)

        FuturesOrderChannel(conn, on_orders).subscribe(["!all"])
        FuturesPositionsChannel(conn, on_positions).subscribe(["!all"])
        FuturesUserTradesChannel(conn, on_trades).subscribe(["!all"])

        bus.private_ws_status = "CONNECTING"
        try:
            await conn.run()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            bus.private_ws_status = "DEGRADED"
            await notifier.emit(
                event_key="PRIVATE_WS_DOWN",
                level="P1",
                title="私有 WS 断线",
                message=str(exc)[:200],
                dedupe_key="private-ws-down",
            )
            raise
        finally:
            self._conn = None


private_feed = PrivateFeed()
