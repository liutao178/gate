from __future__ import annotations

import asyncio
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Deque, Dict, Optional


@dataclass
class MarketEvent:
    event_id: str
    event_type: str
    symbol: str
    market_type: str
    timeframe: str
    strategy_id: Optional[int]
    strategy_version: Optional[int]
    exchange_event_time: float
    received_at: float
    snapshot: Dict[str, Any] = field(default_factory=dict)
    source: str = "FAST_SIGNAL"
    run_id: Optional[str] = None


@dataclass
class HardStop:
    position_id: int
    symbol: str
    side: str
    stop_price: Decimal
    price_type: str = "MARK"
    quantity: Decimal = Decimal("0")
    version: int = 1
    one_shot: bool = False
    take_profit: Optional[Decimal] = None


def _default_news_intel() -> Dict[str, Any]:
    """Fresh NewsIntel runtime state.

    Must build a new nested dict on every call — `bus.reset()` relies on this to drop
    state left behind by earlier tests.
    """
    return {
        "enabled": True,
        "phase": "IDLE",
        "data_trust": "OK",
        "window_id": None,
        "scope": None,
        "symbols": [],
        "active_events": [],
        "constraints": {
            "block_new_entries": False,
            "cancel_open_orders": False,
            "max_leverage": None,
            "max_notional_multiple": None,
            "slippage_guard": False,
            "position_action": "none",
        },
        "lease_expires_at": None,
        "lease_expired": False,
        "recovery_fail_closed": False,
        "updated_at": None,
        "metrics": {
            "blocks_total": 0,
            "cancels_total": 0,
            "cancel_latency_ms": 0.0,
            "source_failures": 0,
            "lease_expired_total": 0,
            "recovery_fail_total": 0,
        },
    }


class SharedStateBus:
    """Process-wide mutable state shared by feed / strategy / risk / API layers.

    This is a module-level singleton (`bus`), so every field is effectively global.
    Tests must call `reset()` between cases — see `backend/tests/conftest.py`.
    """

    def __init__(self, queue_maxsize: int = 1000) -> None:
        self._queue_maxsize = queue_maxsize
        self._init_state()

    def _init_state(self) -> None:
        self.latest_prices: Dict[str, Decimal] = {}
        self.latest_marks: Dict[str, Decimal] = {}
        self.price_ts_ms: Dict[str, int] = {}
        self.klines: Dict[str, Deque[dict]] = defaultdict(lambda: deque(maxlen=500))
        self.hard_stops: Dict[int, HardStop] = {}
        self.symbol_locks: Dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.entry_reconcile_lock = asyncio.Lock()
        self.fill_ingest_lock = asyncio.Lock()
        # A fresh Queue is built on every reset: asyncio primitives bind to the loop that first
        # awaits them, and reusing one across pytest-asyncio's per-test loops raises RuntimeError.
        self.event_queue: asyncio.Queue[MarketEvent] = asyncio.Queue(maxsize=self._queue_maxsize)
        self.recent_events: Deque[dict] = deque(maxlen=50)
        self.feed_heartbeat_ms: int = 0
        self.orchestrator_heartbeat_ms: int = 0
        self.reconcile_heartbeat_ms: int = 0
        # Effective cadence of the periodic reconcile cycle. `reconcile_heartbeat_ms` is only
        # touched by a *successful* run, so liveness must be judged against this rather than a fixed
        # 30s: with the default 60s cycle the dashboard used to show "reconcile dead" half the time.
        self.reconcile_interval_sec: int = 60
        self.watchdog_heartbeat_ms: int = 0
        self.sleep_prevented = False
        self.loop_tick = 0.0
        self.resume_stage = ""
        self.resume_cutoff = 0.0
        self.market_source: str = "mock"
        # Tracked symbols whose quote is older than `max_market_data_age_ms`, but only among the
        # ones we could actually open on. Listed so the dashboard can name the culprit instead of
        # blaming the socket (see `market_feed._refresh_market_state`).
        self.stale_symbols: list[str] = []
        self.feed_latency_ms: float = 0.0
        self.private_ws_status: str = "DISABLED"
        self.boot_stage: str = "BOOTING"
        self.trading_ready: bool = False
        self.gate_status: str = "UNVERIFIED"
        self.ai_budget_exhausted: bool = False
        self.ai_circuit_open: bool = False
        self.ai_circuit_until: float = 0.0
        self.open_blocked_stale_market: bool = False
        self.reconcile_ok: bool = False
        # OK | WARN | REDUCE | LOW_AVAILABLE  (set by Reconciler from exchange account; RiskGuard blocks opens on REDUCE/LOW_AVAILABLE)
        self.margin_state: str = "OK"
        self.margin_ratio: Optional[float] = None
        # Liquidation-distance guard (core/liq_guard.py): NORMAL|WATCH|WARN|CRITICAL|FLATTEN;
        # RiskGuard blocks new opens from WARN upward. liq_min_room = smallest |mark-liq|/mark (None = far/unknown).
        self.liq_level: str = "NORMAL"
        self.liq_min_room: Optional[float] = None
        # latest per-position view from liq_guard: {"SYMBOL:SIDE": {"liq_price", "mark", "room", "mode", "level"}}
        self.liq_positions: dict[str, dict] = {}
        # Config sanity from liq_guard: exchange's effective maintenance rate vs the configured
        # assumption used for pre-open projected-room. observed > assumed means the open-side
        # estimate is optimistic (risk-limit tier crossing).
        self.liq_rate_assumed: Optional[float] = None
        self.liq_rate_observed: Optional[float] = None
        # True when liq_guard may act on CRITICAL/FLATTEN, not just alert (docs/Gate-v1.0.10 §2.5).
        self.margin_auto_reduce: bool = False
        # Bars per strategy timeframe, filled by MarketFeed so the UI can show warm-up progress
        # instead of "the strategy just is not firing".
        # {"BTC_USDT:15m": {"bars": 12, "needed": 40, "eta_min": 420}}
        self.kline_progress: Dict[str, dict] = {}
        # Last REST backfill attempt: {"done": bool, "filled": {key: n}, "failed": ["key: err"]}
        self.kline_backfill: Dict[str, Any] = {}
        self.time_offset_ms: float = 0.0
        self.rate_limit_hits_minute: int = 0
        self.close_intent_locks: Dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._dedupe: Dict[str, float] = {}
        # NewsIntel runtime state (RiskGuard reads this; no network in hot path)
        self.news_intel: Dict[str, Any] = _default_news_intel()

    def reset(self) -> None:
        """Restore every field to its boot default.

        **Tests only — never call this in the running app.** Background tasks
        (`trading_orchestrator`, `stop_monitor`, `reconciler`, …) read `bus` on every tick, so
        resetting mid-flight would silently drop live hard stops, in-flight events and the
        NewsIntel risk window. Tests get a clean slate between cases via the autouse fixture
        in `backend/tests/conftest.py`.
        """
        self._init_state()

    def touch_feed(self, latency_ms: float = 0.0) -> None:
        self.feed_heartbeat_ms = int(time.time() * 1000)
        self.feed_latency_ms = latency_ms

    def touch_orchestrator(self) -> None:
        self.orchestrator_heartbeat_ms = int(time.time() * 1000)

    def touch_reconcile(self) -> None:
        self.reconcile_heartbeat_ms = int(time.time() * 1000)

    def touch_watchdog(self) -> None:
        self.watchdog_heartbeat_ms = int(time.time() * 1000)

    def set_price(self, symbol: str, last: Decimal, mark: Optional[Decimal] = None) -> None:
        self.latest_prices[symbol] = last
        self.latest_marks[symbol] = mark if mark is not None else last
        self.price_ts_ms[symbol] = int(time.time() * 1000)

    def append_kline(self, key: str, candle: dict) -> None:
        buf = self.klines[key]
        if buf and buf[-1]["ts"] == candle["ts"]:
            buf[-1] = candle
        else:
            buf.append(candle)

    def merge_klines(self, key: str, candles: list[dict]) -> int:
        """Merge ascending historical bars into the buffer; returns how many were accepted.

        Bars older than the buffer's last bar are dropped: the live feed already owns that range,
        and rewriting older history mid-session would silently move every indicator.
        """
        buf = self.klines[key]
        accepted = 0
        for candle in candles:
            if buf and candle["ts"] < buf[-1]["ts"]:
                continue
            if buf and candle["ts"] == buf[-1]["ts"]:
                buf[-1] = candle
            else:
                buf.append(candle)
            accepted += 1
        return accepted

    def get_klines(self, symbol: str, timeframe: str) -> list[dict]:
        return list(self.klines[f"{symbol}:{timeframe}"])

    def push_event(self, event: MarketEvent, dedupe_key: Optional[str] = None) -> bool:
        if dedupe_key:
            now = time.time()
            last = self._dedupe.get(dedupe_key)
            if last and now - last < 1.0:
                return False
            self._dedupe[dedupe_key] = now
        try:
            self.event_queue.put_nowait(event)
        except asyncio.QueueFull:
            if event.event_type in {"STOP", "CLOSE", "KILL"}:
                # Drop oldest open-signal-ish item if possible by draining one and requeue
                try:
                    dropped = self.event_queue.get_nowait()
                    if dropped.event_type in {"STOP", "CLOSE", "KILL"}:
                        self.event_queue.put_nowait(dropped)
                        self.event_queue.put_nowait(event)
                    else:
                        self.event_queue.put_nowait(event)
                except Exception:
                    return False
            else:
                return False
        self.recent_events.appendleft(
            {
                "event_id": event.event_id,
                "event_type": event.event_type,
                "symbol": event.symbol,
                "source": event.source,
                "strategy_id": event.strategy_id,
                "ts": event.received_at,
                "snapshot": event.snapshot,
            }
        )
        return True

    def resume_blocked(self, received_at: float | None = None) -> bool:
        return bool(
            self.resume_stage
            or (self.loop_tick and not 0 <= time.time() - self.loop_tick <= 30)
            or (received_at is not None and self.resume_cutoff and received_at <= self.resume_cutoff)
        )

    def status_snapshot(self) -> dict:
        now = int(time.time() * 1000)
        return {
            "boot_stage": self.boot_stage,
            "trading_ready": self.trading_ready and not self.resume_blocked(),
            "sleep_prevented": self.sleep_prevented,
            "resume_stage": self.resume_stage,
            "market_source": self.market_source,
            "stale_symbols": list(self.stale_symbols),
            "kline_progress": {k: dict(v) for k, v in self.kline_progress.items()},
            "kline_backfill": dict(self.kline_backfill),
            "feed_latency_ms": self.feed_latency_ms,
            "feed_alive": now - self.feed_heartbeat_ms < 30000 if self.feed_heartbeat_ms else False,
            "orchestrator_alive": now - self.orchestrator_heartbeat_ms < 30000
            if self.orchestrator_heartbeat_ms
            else False,
            "reconcile_alive": now - self.reconcile_heartbeat_ms
            < max(90_000, int(self.reconcile_interval_sec or 60) * 2_500)
            if self.reconcile_heartbeat_ms
            else False,
            "gate_status": self.gate_status,
            "private_ws_status": self.private_ws_status,
            "ai_budget_exhausted": self.ai_budget_exhausted,
            "ai_circuit_open": self.ai_circuit_open,
            "open_blocked_stale_market": self.open_blocked_stale_market,
            "liq_rate_assumed": self.liq_rate_assumed,
            "liq_rate_observed": self.liq_rate_observed,
            "margin_auto_reduce": self.margin_auto_reduce,
            "reconcile_ok": self.reconcile_ok,
            "time_offset_ms": self.time_offset_ms,
            "watchdog_alive": now - self.watchdog_heartbeat_ms < 90000
            if self.watchdog_heartbeat_ms
            else False,
            "queue_depth": self.event_queue.qsize(),
            "recent_events": list(self.recent_events)[:20],
            "latest_prices": {k: str(v) for k, v in self.latest_prices.items()},
            "news_intel": {
                "phase": self.news_intel.get("phase"),
                "data_trust": self.news_intel.get("data_trust"),
                "lease_ok": not bool(self.news_intel.get("lease_expired")),
                "enabled": self.news_intel.get("enabled"),
            },
        }


bus = SharedStateBus()
