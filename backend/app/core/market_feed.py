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
# Timeframes pushed over the WS candlestick channel. 4h is deliberately absent: it is rebuilt from
# the ticker stream plus the boot backfill, so subscribing to it would only add traffic.
WS_CANDLE_TFS = ("5m", "15m", "1h")

# A strategy needs this many bars before `_evaluate_strategies` will run it (indicators need ~40).
NEEDED_BARS = 40
# REST history pulled per symbol/timeframe at boot. 300 bars = 3 days of 15m, 5 days of 5m, 50 of 4h:
# enough for EMA50 plus the gap a multi-hour outage leaves behind.
BACKFILL_BARS = 300
BACKFILL_TFS = ("5m", "15m", "1h", "4h")
BACKFILL_RETRY_DELAYS = (5, 20, 60, 180, 600)
# WS silence (or no first message since connect) that counts as a dead feed.
WS_SILENT_SECONDS = 30.0
# Minimum spacing between WS restart attempts (the old loop respawned the task every 0.5s).
WS_RETRY_SECONDS = 60.0
# REST fallback poll spacing. One quote per second is enough for stops and staleness, and it keeps
# a multi-hour outage at ~3 req/s instead of 6.
REST_TICK_MIN_INTERVAL = 1.0


def _positive_decimal(value: Any) -> Optional[Decimal]:
    """Parse a price-like field; anything missing/zero/garbage becomes None."""
    try:
        if value in (None, "", 0, "0"):
            return None
        parsed = Decimal(str(value))
    except Exception:  # noqa: BLE001
        return None
    return parsed if parsed > 0 else None


def _candle_subscriptions(symbols: list[str]) -> list[list[str]]:
    """`futures.candlesticks` wants ONE `[interval, contract]` pair per subscribe frame.

    Sending `[[interval, contract]]` (a list of one pair) is answered with
    `error: {code: 1, message: "request payload does not follow ..."}`, not an exception — so the
    shape is pinned here and covered by a unit test. Verified against Gate testnet on 2026-12-13:
    `["15m", "ETH_USDT"]` -> `{"status": "success"}` plus an update every 2s; the nested form only
    ever produced the error.
    """
    return [[tf, sym] for sym in symbols for tf in WS_CANDLE_TFS]


class MarketFeed:
    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._ws_task: Optional[asyncio.Task] = None
        self._backfill_task: Optional[asyncio.Task] = None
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
        # Last time a REAL price arrived, from WS or REST. Drives staleness: the old code only
        # watched WS timestamps, so a frozen REST fallback still looked live in some paths.
        self._last_price_ok_ms = 0
        self._ws_started_at = 0.0
        self._ws_next_attempt_ts = 0.0
        self._ws_error: Optional[str] = None
        # Which WS host the current task was started for (TESTNET vs LIVE). Used to detect a mode
        # change at runtime and rebuild the connection + price buffers.
        self._ws_test_net: Optional[bool] = None
        # Boot history backfill: runs once, then again on demand to fill a WS gap.
        self._backfill_done = False
        self._gap_fill_requested = False
        self._backfill_alerted = False
        self._last_rest_tick = 0.0
        # Log a rejected candlestick subscription once per connection rather than every retry.
        self._candle_error_logged = False
        self._last_use_ws: Optional[bool] = None

    # How many past bars to synthesise per symbol/timeframe in mock mode.
    # Two reasons: the chart has something to draw, and `_evaluate_strategies`
    # skips any timeframe with fewer than 40 candles (so nothing ever traded in mock).
    MOCK_HISTORY_BARS = 500

    def _reset_market_buffers(self, reason: str) -> None:
        """Throw away simulated bars before real ones (or the reverse).

        Nothing else clears `bus.klines`: 500 mock bars per key (seeded at a made-up price) would
        otherwise merge into the real series, and `_candle_buckets` holding a mock OHLC in the current
        bucket makes the first real tick one giant bar — which inflates ATR and widens every stop.
        """
        series = len(bus.klines)
        bus.klines.clear()
        self._candle_buckets.clear()
        self._backfill_done = False
        self._gap_fill_requested = True
        logger.info("market buffers cleared on %s (%d series)", reason, series)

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
        if self._backfill_task is None or self._backfill_task.done():
            self._backfill_task = asyncio.create_task(
                self._backfill_loop(), name="market_backfill"
            )
        self._task = asyncio.create_task(self._run(), name="market_feed")

    async def stop(self) -> None:
        self._running = False
        await self._stop_ws()
        for task in (self._task, self._backfill_task):
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._backfill_task = None

    async def resume(self) -> None:
        await self.stop()
        self._reset_market_buffers("resume")
        self._last_price_ok_ms = self._last_ws_msg_ms = 0
        self._ws_next_attempt_ts = 0.0
        bus.price_ts_ms.clear()
        bus.kline_backfill = {}
        bus.open_blocked_stale_market = True
        await self.start()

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
                    symbols = self._symbols_from(settings)
                    use_ws = not settings.mock_market
                    max_age = int(settings.max_market_data_age_ms or 5000)
                    if self._last_use_ws is not None and self._last_use_ws != use_ws:
                        # Switching at runtime (PUT /api/settings) must not mix the two price series.
                        self._reset_market_buffers("mock -> live" if use_ws else "live -> mock")
                    self._last_use_ws = use_ws

                    if use_ws:
                        test_net = settings.execution_mode != "LIVE"
                        if self._ws_test_net is not None and self._ws_test_net != test_net:
                            # TESTNET <-> LIVE changes the WS host (and the whole price series).
                            # `_ensure_ws` refuses to restart a live task, so without this the feed
                            # stayed on testnet while REST orders went to LIVE — the strategy would
                            # trade live on testnet prices.
                            await self._stop_ws()
                            self._reset_market_buffers("testnet <-> live")
                            self._ws_next_attempt_ts = 0.0
                        self._ws_test_net = test_net
                        await self._ensure_ws(
                            test_net=test_net,
                            symbols=symbols[:8],
                        )
                        # WS dead (or never delivered) >30s → REST poll fallback.
                        if self._ws_silent_seconds() > WS_SILENT_SECONDS:
                            await self._enter_degraded(settings, symbols[:8])
                        else:
                            await self._leave_degraded()
                        tradeable = await self._tradeable_symbols(session)
                        self._refresh_market_state(max_age, symbols[:8], tradeable)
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

    @staticmethod
    def _symbols_from(settings: Any) -> list[str]:
        symbols = list(settings.allowed_symbols_json or DEFAULT_SYMBOLS)
        for s in DEFAULT_SYMBOLS:
            if s not in symbols:
                symbols.append(s)
        return symbols

    # ---- WS lifecycle + REST degradation ------------------------------------------------

    async def _ensure_ws(self, *, test_net: bool, symbols: list[str]) -> None:
        """(Re)start the WS task, at most once per `WS_RETRY_SECONDS`.

        The old inline check respawned the task on every 0.5s loop iteration when `gate_ws`
        could not be imported, so a broken install produced a restart storm instead of one alert.
        It also refused to restart while in REST fallback, which stranded a WS task that died
        mid-outage for as long as the process lived.
        """
        if self._ws_task and not self._ws_task.done():
            return
        now = time.time()
        if now < self._ws_next_attempt_ts:
            return
        self._ws_next_attempt_ts = now + WS_RETRY_SECONDS
        self._ws_started_at = now
        await self._start_ws(test_net=test_net, symbols=symbols)

    def _ws_silent_seconds(self, now: Optional[float] = None) -> float:
        """Seconds since the last WS message; before the first message the clock starts at connect.

        The old code wrapped this in `if self._last_ws_msg_ms:`, so a WS that connected but never
        delivered a message (bad subscription, wrong payload shape) never entered the REST
        fallback and never alerted — the only symptom was silently stopped strategies.
        """
        now = time.time() if now is None else now
        since = self._last_ws_msg_ms / 1000.0 if self._last_ws_msg_ms else self._ws_started_at
        return (now - since) if since else 0.0

    async def _enter_degraded(self, settings, symbols: list[str]) -> None:
        """WS is silent: switch to REST polling and say so once."""
        if not self._rest_fallback:
            self._rest_fallback = True
            await notifier.emit(
                event_key="WS_DISCONNECT",
                level="P1",
                title="WS 断线 >30s",
                message="行情降级为 REST 轮询（取真实价格，但禁止开仓）",
                dedupe_key="ws-disconnect",
            )
        await self._tick_rest(settings, symbols)

    async def _leave_degraded(self) -> None:
        """WS is back: re-open the gate, alert once, and fill whatever bars were missed."""
        if not self._rest_fallback:
            return
        self._rest_fallback = False
        self._ws_disconnect_since = None
        # The outage left a hole in `bus.klines`; refetch history so the indicators do not
        # straddle a multi-hour gap.
        self._gap_fill_requested = True
        await notifier.emit(
            event_key="WS_RECOVERED",
            level="P1",
            title="WS 已恢复",
            message="行情恢复 WS 推送，开仓限制解除（已补拉断线期间 K 线）",
            dedupe_key="ws-recovered",
        )

    async def _tradeable_symbols(self, session) -> set[str]:
        """Symbols a NEW entry could happen on: whatever the RUNNING strategies trade.

        Only these are allowed to close the global open gate. A tracked symbol nobody trades can
        tick once every ~15s (SOL_USDT on Gate testnet) and, against a 3s freshness window, that
        used to shut the gate for BTC/ETH while the WS was perfectly healthy — and the dashboard
        then blamed the socket ("WS 无数据"), sending the operator after the wrong thing.

        Deliberately uncached: `_run` already queries the settings each iteration, the set is what
        "may open" means (a stale cache would briefly fail *open* right after a strategy starts),
        and SQLite answers this in microseconds.
        """
        rows = await session.scalars(
            select(Strategy.symbol).where(Strategy.status == "RUNNING", Strategy.archived.is_(False))
        )
        return {str(s) for s in rows.all() if s}

    def _refresh_market_state(
        self, max_age_ms: int, symbols: list[str], tradeable: Optional[set[str]] = None
    ) -> None:
        """Classify the feed and decide whether NEW opens are allowed.

        Two separate questions, deliberately answered conservatively:
        * is the price real and fresh?  -> `market_source`, and what stops/dashboard see
        * may we open?                  -> also requires a live WS. Fresh REST prices keep stops
          and the UI honest, but they do not re-open the gate (fail-closed).

        `tradeable` narrows the freshness requirement to the symbols we could actually open on
        (`_tradeable_symbols`). `None` keeps the old behaviour of requiring every tracked symbol,
        which is what the unit tests and any direct caller get.

        Symbols tracked only for the dashboard are still allowed to be sparse: blocking every
        entry because one illiquid contract quotes every 15s is not fail-closed, it is just broken.
        """
        now = int(time.time() * 1000)
        feed_ok = bool(self._last_price_ok_ms) and now - self._last_price_ok_ms <= max_age_ms
        required = symbols if tradeable is None else [s for s in symbols if s in tradeable]
        stale = [
            sym
            for sym in required
            if (ts := bus.price_ts_ms.get(sym)) is None or now - ts > max_age_ms
        ]
        price_fresh = feed_ok and not stale
        bus.stale_symbols = [] if price_fresh else stale
        if price_fresh:
            bus.market_source = "gate-rest" if self._rest_fallback else "gate-ws"
        elif self._rest_fallback:
            bus.market_source = "gate-rest-stale"
        else:
            bus.market_source = "gate-ws-error" if self._ws_error else "gate-ws-stale"
        # Stale/degraded market only blocks NEW opens; stops keep working.
        bus.open_blocked_stale_market = (not price_fresh) or self._rest_fallback
        self._stale_alerted = not price_fresh

    # ---- history backfill ----------------------------------------------------------------

    async def _backfill_loop(self) -> None:
        """Seed bar history over REST at boot, then again after a WS outage leaves a gap.

        Without this a restart leaves `bus.klines` empty and no strategy fires until 40 live
        bars accumulate: 10h at 15m, 40h at 1h, and 4h never (the WS only subscribes 5m/15m/1h).
        """
        attempt = 0
        while self._running:
            if self._backfill_done and not self._gap_fill_requested:
                await asyncio.sleep(5.0)
                continue
            if attempt:
                delay = BACKFILL_RETRY_DELAYS[min(attempt - 1, len(BACKFILL_RETRY_DELAYS) - 1)]
                await asyncio.sleep(delay)
            attempt += 1
            try:
                async with SessionLocal() as session:
                    settings = await get_system_settings(session)
                    done = await self._backfill_attempt(settings)
            except Exception as exc:  # noqa: BLE001 - a failed backfill degrades to warming up live
                logger.warning("kline backfill attempt %d crashed: %s", attempt, exc)
                continue
            attempt = 0 if done else attempt

    async def _backfill_attempt(self, settings: Any) -> bool:
        """One backfill pass; True when history is in place (or intentionally skipped)."""
        if settings.mock_market:
            self._backfill_done = True
            self._gap_fill_requested = False
            self._backfill_alerted = False
            bus.kline_backfill = {"done": True, "filled": {}, "failed": [], "skipped": "mock_market"}
            return True
        report = await self.backfill_once(settings, self._symbols_from(settings))
        short = [key for key in report["filled"] if len(bus.klines.get(key) or []) < NEEDED_BARS]
        bus.kline_backfill = {
            "done": not report["failed"] and not short,
            "filled": dict(report["filled"]),
            "failed": list(report["failed"]),
            "short": short,
        }
        if short:
            logger.info("kline backfill still short after merge: %s", ", ".join(short))
        if report["failed"]:
            if not self._backfill_alerted:
                self._backfill_alerted = True
                await notifier.emit(
                    event_key="KLINE_BACKFILL_FAILED",
                    level="P1",
                    title="K 线回填失败",
                    message=(
                        "以下周期取不到历史（策略在该周期上要等 40 根实时 K 线才触发）："
                        + "; ".join(report["failed"][:6])
                    ),
                    dedupe_key="kline-backfill",
                )
            return False
        self._backfill_done = not short
        self._gap_fill_requested = False
        self._backfill_alerted = False
        return not short

    async def backfill_once(self, settings: Any, symbols: list[str]) -> dict[str, Any]:
        """One REST history pass over `symbols` x `BACKFILL_TFS`. Never raises per pair."""
        filled: dict[str, int] = {}
        failed: list[str] = []
        for symbol in symbols:
            for tf in BACKFILL_TFS:
                key = f"{symbol}:{tf}"
                try:
                    bars = await gate_client.get_candlesticks(
                        settings, symbol, tf, limit=BACKFILL_BARS
                    )
                except Exception as exc:  # noqa: BLE001 - one dead pair must not stop the rest
                    failed.append(f"{key}: {exc}")
                    continue
                if not bars:
                    failed.append(f"{key}: empty")
                    continue
                buf = bus.klines.get(key)
                if buf and len(buf) < NEEDED_BARS:
                    # The live feed opened the current bucket before this history arrived, and the
                    # monotonic merge would drop every older bar. With fewer than NEEDED_BARS bars no
                    # strategy is consuming them yet, so rebuilding here is safe (and necessary:
                    # otherwise "backfill succeeded" while 4h stays at 1/40 forever).
                    buf.clear()
                filled[key] = bus.merge_klines(key, bars)
        if filled:
            logger.info(
                "kline backfill: %s",
                ", ".join(f"{k}={n}" for k, n in filled.items()),
            )
        return {"filled": filled, "failed": failed}

    # ---- REST fallback -------------------------------------------------------------------

    async def _tick_rest(self, settings, symbols: list[str]) -> None:
        """REST poll while WS is down — publishes the REAL price, never synthesises candles.

        The previous version re-published the cached price (`bus.set_price(last, last)`), which
        (a) froze the market while pretending it was fresh, and (b) fed flat bars into
        `bus.klines` every 0.5s, collapsing ATR and shrinking every ATR-derived stop.
        """
        got = 0
        now_mono = time.monotonic()
        if now_mono - self._last_rest_tick < REST_TICK_MIN_INTERVAL:
            return
        self._last_rest_tick = now_mono
        for symbol in symbols:
            try:
                meta = await gate_client.get_market_meta(symbol, settings=settings)
            except Exception as exc:  # noqa: BLE001
                logger.debug("rest tick %s: %s", symbol, exc)
                continue
            raw = meta.get("raw") or {}
            last = _positive_decimal(raw.get("last_price") or raw.get("mark_price"))
            mark = _positive_decimal(raw.get("mark_price")) or last
            if last is None:
                # DRY_RUN / stubbed meta carries no price: leave the last one in place and let
                # staleness do its job instead of inventing a tick.
                continue
            bus.set_price(symbol, last, mark)
            self._prices[symbol] = float(last)
            self._last_price_ok_ms = int(time.time() * 1000)
            got += 1
        if not got:
            logger.debug("rest fallback: no price for %s", symbols)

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
            self._ws_error = f"gate_ws import failed: {exc}"
            self._ws_mode_active = False
            await notifier.emit(
                event_key="WS_UNAVAILABLE",
                level="P0",
                title="行情 WS 不可用",
                message=(
                    f"{self._ws_error}；已降为 REST 轮询且禁止开仓，"
                    f"每 {int(WS_RETRY_SECONDS)}s 重试一次"
                ),
                dedupe_key="ws-unavailable",
            )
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
                            self._last_price_ok_ms = self._last_ws_msg_ms
                            if bus.market_source.startswith("gate-ws"):
                                bus.market_source = "gate-ws"
                            now = time.time()
                            for tf, sec in TF_SECONDS.items():
                                self._update_candle(symbol, tf, sec, float(last), now)
                    except Exception as cb_exc:  # noqa: BLE001
                        logger.debug("ticker callback error: %s", cb_exc)

                def on_candle(_channel: Any, response: Any) -> None:
                    try:
                        err = getattr(response, "error", None)
                        if err is not None:
                            # The subscribe acknowledgement carries the server's complaint; without
                            # this branch a malformed payload looks exactly like a quiet market.
                            if not self._candle_error_logged:
                                self._candle_error_logged = True
                                logger.error("candlestick subscription rejected: %s", err)
                            return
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
                                "ts": ts,
                                "open": float(row.get("o") or 0),
                                "high": float(row.get("h") or 0),
                                "low": float(row.get("l") or 0),
                                "close": float(row.get("c") or 0),
                                "volume": float(row.get("v") or 0),
                            }
                            if candle["close"] <= 0:
                                continue
                            key = f"{symbol}:{tf}"
                            if not bus.append_kline(key, candle):
                                continue
                            # The ticker path also maintains this bar; hand it the real volume so the
                            # next tick does not publish a bar without one.
                            self._apply_candle_volume(key, candle["ts"], candle["volume"])
                            self._candle_error_logged = False
                            bus.set_price(
                                symbol,
                                Decimal(str(candle["close"])),
                                bus.latest_marks.get(symbol),
                            )
                            self._last_ws_msg_ms = int(time.time() * 1000)
                            self._last_price_ok_ms = self._last_ws_msg_ms
                    except Exception as cb_exc:  # noqa: BLE001
                        logger.debug("candle callback error: %s", cb_exc)

                ticker_ch = FuturesTickerChannel(conn, on_ticker)
                ticker_ch.subscribe(symbols)

                candle_ch = FuturesCandlesticksChannel(conn, on_candle)
                # `subscribe()` only enqueues a frame — it never raises, and the server's rejection
                # arrives as a normal message. Sending the wrong shape therefore failed silently for
                # the whole life of the process: every bar created after boot had volume 0 because
                # no candlestick ever reached `_apply_candle_volume`.
                for payload in _candle_subscriptions(symbols):
                    candle_ch.subscribe(payload)

                bus.market_source = "gate-ws"
                self._ws_error = None
                await conn.run()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("gate-ws disconnected: %s; reconnecting", exc)
                self._ws_error = f"gate-ws disconnected: {exc}"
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
                # Mock only: there is no exchange to ask, so the simulator supplies its own volume.
                self._update_candle(
                    symbol, tf, sec, px, now, volume_delta=abs(self._rng.gauss(1, 0.3))
                )
        await self._evaluate_strategies(session)

    async def _evaluate_strategies(self, session) -> None:
        now = time.time()
        strategies = (
            await session.scalars(
                select(Strategy).where(Strategy.status == "RUNNING", Strategy.archived.is_(False))
            )
        ).all()
        progress: dict[str, dict] = {}
        for st in strategies:
            candles = bus.get_klines(st.symbol, st.timeframe)
            bars = len(candles)
            sec = TF_SECONDS.get(st.timeframe, 900)
            key = f"{st.symbol}:{st.timeframe}"
            # Warm-up visibility: without this the only symptom of an empty buffer is
            # "the strategy just never fires" (read by `status_snapshot()["kline_progress"]`).
            entry = progress.get(key)
            if entry is None or bars < entry["bars"]:
                progress[key] = {
                    "bars": bars,
                    "needed": NEEDED_BARS,
                    "eta_min": 0 if bars >= NEEDED_BARS else int((NEEDED_BARS - bars) * sec / 60),
                }
            if bars < NEEDED_BARS:
                continue
            last_ts = candles[-1]["ts"]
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
                        snapshot={**result, "bar_ts": last_ts},
                        source="STRATEGY_SIGNAL",
                    ),
                    dedupe_key=dedupe,
                )
        bus.kline_progress = progress

    def _update_candle(
        self, symbol: str, tf: str, sec: int, price: float, now: float, *, volume_delta: float = 0.0
    ) -> None:
        """Extend the live bar from a tick.

        Volume is NEVER invented here: a tick only carries a price, and a random number would end up
        in the chart and in the indicator snapshot handed to the AI (docs/Gate-v1.0.10 §2.7). Real
        volume comes from the WS candlestick channel via `_apply_candle_volume`; a ticker-only bar
        (4h, or before the first candle arrives) keeps 0, which reads as "unknown" instead of noise.
        `volume_delta` exists for the mock feed, which has no exchange to ask.
        """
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
                "volume": self._carried_volume(key, bucket) + volume_delta,
            }
        else:
            cur["high"] = max(cur["high"], price)
            cur["low"] = min(cur["low"], price)
            cur["close"] = price
            cur["volume"] += volume_delta
            bus.append_kline(key, dict(cur))

    def _carried_volume(self, key: str, bucket: int) -> float:
        """Volume already known for this bar (e.g. the REST-backfilled partial bar), else 0."""
        buf = bus.klines.get(key)
        if not buf:
            return 0.0
        last = buf[-1]
        if last.get("ts") != bucket:
            return 0.0
        try:
            return float(last.get("volume") or 0)
        except (TypeError, ValueError):
            return 0.0

    def _apply_candle_volume(self, key: str, ts: int, volume: Any) -> None:
        """Adopt the exchange's volume for the bar the ticker path is also maintaining."""
        try:
            value = float(volume or 0)
        except (TypeError, ValueError):
            return
        if value <= 0:
            return
        cur = self._candle_buckets.get(key)
        if cur is not None and cur["ts"] == ts:
            cur["volume"] = value
            bus.append_kline(key, dict(cur))


market_feed = MarketFeed()
