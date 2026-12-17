from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional

from app.core.fill_ingest import ingest_orders, ingest_user_trades
from app.core.gate_endpoints import futures_ws_host
from app.core.notifier import notifier
from app.core.reconciler import reconciler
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
        # Set when the execution mode changed under a live connection, so `conn.run()` stopping is
        # treated as "reconnect with the new host", not as a failure of the feed task.
        self._reconnect_requested = False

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

    def _mark_alive(self) -> None:
        self._last_event_ms = int(time.time() * 1000)
        if bus.private_ws_status != "CONNECTED":
            bus.private_ws_status = "CONNECTED"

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

        cbs = build_callbacks(self)
        FuturesOrderChannel(conn, cbs["orders"]).subscribe(["!all"])
        FuturesPositionsChannel(conn, cbs["positions"]).subscribe(["!all"])
        FuturesUserTradesChannel(conn, cbs["usertrades"]).subscribe(["!all"])

        bus.private_ws_status = "CONNECTING"
        self._reconnect_requested = False

        async def _watch_mode() -> None:
            """TESTNET <-> LIVE swaps the host AND the keys. `conn.run()` never returns by itself,
            so without this watcher the private feed stayed on the old account after a switch."""
            while self._running:
                await asyncio.sleep(5)
                try:
                    async with SessionLocal() as s:
                        st = await get_system_settings(s)
                except Exception:  # noqa: BLE001
                    continue
                mode = st.execution_mode
                prefix = "gate_testnet_" if test_net else "gate_live_"
                credentials_changed = (
                    getattr(st, prefix + "api_key_enc") != api_key
                    or getattr(st, prefix + "api_secret_enc") != api_secret
                )
                if mode == "DRY_RUN" or (mode != "LIVE") != test_net or credentials_changed:
                    logger.warning(
                        "private WS environment or credentials changed (test_net=%s, mode=%s); reconnecting", test_net, mode
                    )
                    self._reconnect_requested = True
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass
                    return

        watcher = asyncio.create_task(_watch_mode(), name="private-ws-mode")
        try:
            await conn.run()
        except asyncio.CancelledError:
            if self._reconnect_requested:
                return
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
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass
            self._conn = None


def _extract_symbol(payload: Any) -> Optional[str]:
    if isinstance(payload, dict):
        return payload.get("contract") or payload.get("symbol")
    if isinstance(payload, list) and payload:
        first = payload[0]
        if isinstance(first, dict):
            return first.get("contract") or first.get("symbol")
    return None


def _data_rows(result: Any) -> list[dict[str, Any]]:
    """Only real payloads count; a subscribe ack (`{"status": "success"}`) carries no contract/id."""
    rows = result if isinstance(result, list) else [result]
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if _extract_symbol(row) is None and not (row.get("id") or row.get("order_id")):
            continue
        out.append(row)
    return out


def build_callbacks(feed: "PrivateFeed") -> dict[str, Any]:
    """The three private-WS callbacks, deliberately `async def`.

    `gate_ws` dispatches a *coroutine function* with `loop.create_task`, but a plain function with
    `loop.run_in_executor` — i.e. on a worker thread, where `asyncio.create_task` raises
    `RuntimeError: no running event loop`. The per-callback `try/except` swallowed that, so from the
    day it was written the private feed ingested nothing and event-driven reconcile never fired;
    the only symptom was a `RuntimeWarning: coroutine ... was never awaited` in stderr.

    Keep them `async def`. `tests/unit/test_private_feed.py` pins that.
    """

    async def on_orders(_channel: Any, response: Any) -> None:
        try:
            feed._mark_alive()
            result = getattr(response, "result", None) or response
            if not _data_rows(result):
                return
            feed._schedule_ingest("orders", result)
            feed._schedule_reconcile(_extract_symbol(result), "orders")
        except Exception as exc:  # noqa: BLE001 - a callback must never kill the socket
            logger.warning("orders callback failed: %s", exc)

    async def on_positions(_channel: Any, response: Any) -> None:
        try:
            feed._mark_alive()
            result = getattr(response, "result", None) or response
            if not _data_rows(result):
                return
            feed._schedule_reconcile(_extract_symbol(result), "positions")
        except Exception as exc:  # noqa: BLE001
            logger.warning("positions callback failed: %s", exc)

    async def on_trades(_channel: Any, response: Any) -> None:
        try:
            feed._mark_alive()
            result = getattr(response, "result", None) or response
            if not _data_rows(result):
                return
            feed._schedule_ingest("usertrades", result)
            feed._schedule_reconcile(_extract_symbol(result), "usertrades")
        except Exception as exc:  # noqa: BLE001
            logger.warning("usertrades callback failed: %s", exc)

    return {"orders": on_orders, "positions": on_positions, "usertrades": on_trades}


private_feed = PrivateFeed()
