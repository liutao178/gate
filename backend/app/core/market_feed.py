from __future__ import annotations

import asyncio
import logging
import random
import time
import uuid
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import select

from app.core.gate_client import gate_client
from app.core.gate_endpoints import futures_ws_host
from app.core.notifier import notifier
from app.core.shared_bus import MarketEvent, bus
from app.core.strategy_engine import evaluate_strategy
from app.database import SessionLocal, get_system_settings
from app.models import Strategy

logger = logging.getLogger(__name__)

TF_SECONDS = {"5m": 300, "15m": 900, "1h": 3600, "4h": 14400}
DEFAULT_SYMBOLS = ["BTC_USDT", "ETH_USDT", "SOL_USDT"]
TF_TO_GATE = {"5m": "5m", "15m": "15m", "1h": "1h", "4h": "4h"}


class MarketFeed:
    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._ws_task: Optional[asyncio.Task] = None
        self._running = False
        self._rng = random.Random(42)
        self._prices = {
            "BTC_USDT": 95000.0,
            "ETH_USDT": 3500.0,
            "SOL_USDT": 180.0,
        }
        self._candle_buckets: dict[str, dict] = {}
        self._ws_mode_active = False
        self._last_ws_msg_ms = 0
        self._ws_disconnect_since: Optional[float] = None
        self._rest_fallback = False
        self._conn = None
        self._stale_alerted = False

    # How many past bars to synthesise per symbol/timeframe in mock mode.
    # Two reasons: the chart has something to draw, and `_evaluate_strategies`
    # skips any timeframe with fewer than 40 candles (so nothing ever traded in mock).
    MOCK_HISTORY_BARS = 500

    def seed_mock_history(self) -> None:
        """Fill `bus.klines` with plausible past bars around the current price.

        Mock only: no exchange call, deterministic (seeded rng), and a no-op once candles
        already exist for the key — so a restart over a warm bus won't duplicate history.
        """
        now = time.time()
        for symbol, anchor in self._prices.items():
            for tf, sec in TF_SECONDS.items():
                key = f"{symbol}:{tf}"
                if bus.get_klines(symbol, tf):
                    continue
                bars: list[dict] = []
                # Walk backwards from the current bucket, then reverse into ascending order.
                price = anchor
                for i in range(self.MOCK_HISTORY_BARS):
                    ts = int((now // sec) * sec) - (self.MOCK_HISTORY_BARS - 1 - i) * sec
                    drift = self._rng.gauss(0, 0.0025)
                    open_px = price
                    close_px = max(open_px * (1 + drift), 0.01)
                    span = abs(self._rng.gauss(0, 0.0015)) * open_px
                    high = max(open_px, close_px) + span
                    low = min(open_px, close_px) - span
                    bars.append(
                        {
                            "ts": ts,
                            "open": round(open_px, 2),
                            "high": round(high, 2),
                            "low": round(max(low, 0.01), 2),
                            "close": round(close_px, 2),
                            "volume": round(abs(self._rng.gauss(100, 30)), 2),
                        }
                    )
                    price = close_px
                for bar in bars:
                    bus.append_kline(key, bar)
                # Leave the live bucket aligned with the seeded tail so the next tick extends it.
                self._prices[symbol] = round(bars[-1]["close"], 2) if bars else anchor

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._running = True
        self._task = asyncio.create_task(self._run(), name="market_feed")
    async def stop(self) -> None:
        self._running = False
        await self._stop_ws()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _stop_ws(self) -> None:
        self._ws_mode_active = False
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
        if self._ws_task and not self._ws_task.done():
            self._ws_task.cancel()
            try:
                await self._ws_task
            except asyncio.CancelledError:
                pass
        self._ws_task = None

    async def _run(self) -> None:
        bus.market_source = "mock"
        while self._running:
            started = time.perf_counter()
            try:
                async with SessionLocal() as session:
                    settings = await get_system_settings(session)
                    symbols = list(settings.allowed_symbols_json or DEFAULT_SYMBOLS)
                    for s in DEFAULT_SYMBOLS:
                        if s not in symbols:
                            symbols.append(s)
                    use_ws = not settings.mock_market
                    max_age = int(settings.max_market_data_age_ms or 5000)

                    if use_ws:
                        if not self._ws_mode_active and not self._rest_fallback:
                            await self._start_ws(
                                test_net=settings.execution_mode != "LIVE",
                                symbols=symbols[:8],
                            )
                        self._mark_stale_if_needed(max_age)
                        # WS dead >30s → REST poll fallback (open blocked if still stale)
                        now_s = time.time()
                        if self._last_ws_msg_ms:
                            silent = (int(now_s * 1000) - self._last_ws_msg_ms) / 1000.0
                            if silent > 30:
                                if not self._rest_fallback:
                                    self._rest_fallback = True
                                    bus.market_source = "gate-rest"
                                    await notifier.emit(
                                        event_key="WS_DISCONNECT",
                                        level="P1",
                                        title="WS 断线 >30s",
                                        message="行情降级为 REST 轮询",
                                        dedupe_key="ws-disconnect",
                                    )
                                await self._tick_rest(session, settings, symbols[:8])
                            else:
                                self._rest_fallback = False
                                if not bus.market_source.startswith("gate-ws-stale"):
                                    bus.market_source = "gate-ws"
                        await self._evaluate_strategies(session)
                    else:
                        if self._ws_mode_active:
                            await self._stop_ws()
                        self._rest_fallback = False
                        bus.market_source = "mock"
                        bus.open_blocked_stale_market = False
                        self.seed_mock_history()
                        await self._tick_mock(session, max_age)
            except Exception as exc:  # noqa: BLE001
                logger.debug("market_feed loop error: %s", exc)
            latency = (time.perf_counter() - started) * 1000
            bus.touch_feed(latency)
            await asyncio.sleep(0.5)

    def _mark_stale_if_needed(self, max_age_ms: int) -> None:
        now = int(time.time() * 1000)
        stale = False
        if self._last_ws_msg_ms and now - self._last_ws_msg_ms > max_age_ms:
            stale = True
        for _symbol, ts in list(bus.price_ts_ms.items()):
            if now - ts > max_age_ms:
                stale = True
        if stale:
            bus.market_source = "gate-ws-stale" if not self._rest_fallback else "gate-rest-stale"
            # Stale market only blocks NEW opens; stops keep working
            bus.open_blocked_stale_market = True
            if not self._stale_alerted:
                self._stale_alerted = True
        else:
            bus.open_blocked_stale_market = False
            self._stale_alerted = False

    async def _tick_rest(self, session, settings, symbols: list[str]) -> None:
        """1s-class REST fallback when WS is down."""
        for symbol in symbols:
            try:
                meta = await gate_client.get_market_meta(symbol, settings=settings)
                # Use last known or funding-adjacent public contract fields if present
                last = bus.latest_prices.get(symbol)
                if last is None and symbol in self._prices:
                    last = Decimal(str(self._prices[symbol]))
                if last is not None:
                    bus.set_price(symbol, Decimal(str(last)), Decimal(str(last)))
                    now = time.time()
                    for tf, sec in TF_SECONDS.items():
                        self._update_candle(symbol, tf, sec, float(last), now)
                _ = meta
            except Exception as exc:  # noqa: BLE001
                logger.debug("rest tick %s: %s", symbol, exc)
        await self._evaluate_strategies(session)

    async def _start_ws(self, *, test_net: bool, symbols: list[str]) -> None:
        await self._stop_ws()
        self._ws_mode_active = True
        self._ws_task = asyncio.create_task(
            self._ws_loop(test_net=test_net, symbols=symbols),
            name="gate-ws-feed",
        )

    async def _ws_loop(self, *, test_net: bool, symbols: list[str]) -> None:
        try:
            from gate_ws import Configuration, Connection
            from gate_ws.futures import FuturesCandlesticksChannel, FuturesTickerChannel
        except Exception as exc:  # noqa: BLE001
            logger.error("gate-ws import failed: %s", exc)
            bus.market_source = "gate-ws-error"
            self._ws_mode_active = False
            return

        while self._running and self._ws_mode_active:
            try:
                conf = Configuration(
                    app="futures",
                    settle="usdt",
                    test_net=test_net,
                    host=futures_ws_host(test_net),
                    max_retry=20,
                    ping_interval=5,
                )
                conn = Connection(conf)
                self._conn = conn

                def on_ticker(_channel: Any, response: Any) -> None:
                    try:
                        result = getattr(response, "result", None) or response
                        rows = result if isinstance(result, list) else [result]
                        for row in rows:
                            if not isinstance(row, dict):
                                continue
                            symbol = row.get("contract") or row.get("currency_pair")
                            if not symbol:
                                continue
                            last = Decimal(str(row.get("last") or 0))
                            mark = Decimal(str(row.get("mark_price") or last))
                            if last <= 0:
                                continue
                            bus.set_price(symbol, last, mark)
                            self._prices[symbol] = float(last)
                            self._last_ws_msg_ms = int(time.time() * 1000)
                            if bus.market_source.startswith("gate-ws"):
                                bus.market_source = "gate-ws"
                            now = time.time()
                            for tf, sec in TF_SECONDS.items():
                                self._update_candle(symbol, tf, sec, float(last), now)
                    except Exception as cb_exc:  # noqa: BLE001
                        logger.debug("ticker callback error: %s", cb_exc)

                def on_candle(_channel: Any, response: Any) -> None:
                    try:
                        result = getattr(response, "result", None) or response
                        rows = result if isinstance(result, list) else [result]
                        for row in rows:
                            if not isinstance(row, dict):
                                continue
                            # name like "15m_BTC_USDT" or fields n/o/c/h/l
                            name = str(row.get("n") or row.get("name") or "")
                            parts = name.split("_", 1)
                            tf = None
                            symbol = None
                            if len(parts) == 2 and parts[0] in TF_TO_GATE.values():
                                tf = parts[0]
                                symbol = parts[1] if "_" in parts[1] else name.split("_", 1)[-1]
                                # "15m_BTC_USDT" -> after first _: BTC_USDT
                                symbol = name[len(tf) + 1 :] if name.startswith(tf + "_") else None
                            if not symbol or not tf:
                                continue
                            ts = int(row.get("t") or time.time())
                            candle = {
                                "ts": ts if ts > 1_000_000_000 else ts,
                                "open": float(row.get("o") or 0),
                                "high": float(row.get("h") or 0),
                                "low": float(row.get("l") or 0),
                                "close": float(row.get("c") or 0),
                                "volume": float(row.get("v") or 0),
                            }
                            if candle["close"] <= 0:
                                continue
                            bus.append_kline(f"{symbol}:{tf}", candle)
                            bus.set_price(
                                symbol,
                                Decimal(str(candle["close"])),
                                bus.latest_marks.get(symbol),
                            )
                            self._last_ws_msg_ms = int(time.time() * 1000)
                    except Exception as cb_exc:  # noqa: BLE001
                        logger.debug("candle callback error: %s", cb_exc)

                ticker_ch = FuturesTickerChannel(conn, on_ticker)
                ticker_ch.subscribe(symbols)

                candle_ch = FuturesCandlesticksChannel(conn, on_candle)
                payloads = []
                for sym in symbols:
                    for tf in ("15m", "5m", "1h"):
                        payloads.append([tf, sym])
                # gate-ws subscribe accepts list of contracts for ticker;
                # candlesticks typically one interval+contract per subscribe call
                for p in payloads:
                    try:
                        candle_ch.subscribe([p])
                    except Exception:
                        try:
                            candle_ch.subscribe(p)
                        except Exception:
                            pass

                bus.market_source = "gate-ws"
                await conn.run()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("gate-ws disconnected: %s; reconnecting", exc)
                bus.market_source = "gate-ws-reconnect"
                await asyncio.sleep(2.0)
            finally:
                self._conn = None

    async def _tick_mock(self, session, max_age_ms: int) -> None:
        now = time.time()
        for symbol, px in list(self._prices.items()):
            shock = self._rng.gauss(0, 0.0008)
            px = max(px * (1 + shock), 0.01)
            self._prices[symbol] = px
            last = Decimal(str(round(px, 2)))
            bus.set_price(symbol, last, last)
            for tf, sec in TF_SECONDS.items():
                self._update_candle(symbol, tf, sec, px, now)
        await self._evaluate_strategies(session)

    async def _evaluate_strategies(self, session) -> None:
        now = time.time()
        strategies = (
            await session.scalars(
                select(Strategy).where(Strategy.status == "RUNNING", Strategy.archived.is_(False))
            )
        ).all()
        for st in strategies:
            candles = bus.get_klines(st.symbol, st.timeframe)
            if len(candles) < 40:
                continue
            last_ts = candles[-1]["ts"]
            sec = TF_SECONDS.get(st.timeframe, 900)
            if int(now) % sec > 2:
                if self._rng.random() > 0.02:
                    continue
            result = evaluate_strategy(st.strategy_type, st.params_json or {}, candles, st.market_type)
            if result.get("signal") in {"LONG", "SHORT"}:
                dedupe = f"{st.id}:{st.symbol}:{st.timeframe}:{last_ts}:{result['signal']}"
                bus.push_event(
                    MarketEvent(
                        event_id=uuid.uuid4().hex,
                        event_type="SIGNAL",
                        symbol=st.symbol,
                        market_type=st.market_type,
                        timeframe=st.timeframe,
                        strategy_id=st.id,
                        strategy_version=st.version,
                        exchange_event_time=now,
                        received_at=now,
                        snapshot=result,
                        source="STRATEGY_SIGNAL",
                    ),
                    dedupe_key=dedupe,
                )

    def _update_candle(self, symbol: str, tf: str, sec: int, price: float, now: float) -> None:
        bucket = int(now // sec) * sec
        key = f"{symbol}:{tf}"
        cur = self._candle_buckets.get(key)
        if cur is None or cur["ts"] != bucket:
            if cur is not None:
                bus.append_kline(key, cur)
            self._candle_buckets[key] = {
                "ts": bucket,
                "open": price,
                "high": price,
                "low": price,
                "close": price,
                "volume": abs(self._rng.gauss(10, 3)),
            }
        else:
            cur["high"] = max(cur["high"], price)
            cur["low"] = min(cur["low"], price)
            cur["close"] = price
            cur["volume"] += abs(self._rng.gauss(1, 0.3))
            bus.append_kline(key, dict(cur))


market_feed = MarketFeed()
