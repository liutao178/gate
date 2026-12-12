"""`SharedStateBus.reset()` contract.

The whole test suite depends on this: if `reset()` stops clearing a field, tests start
leaking state into each other again and failures become order-dependent (see
`backend/tests/conftest.py`).
"""

from __future__ import annotations

from collections import deque
from decimal import Decimal

from app.core.shared_bus import MarketEvent, SharedStateBus, bus


def _event(event_id: str = "e1") -> MarketEvent:
    return MarketEvent(
        event_id=event_id,
        event_type="SIGNAL",
        symbol="BTC_USDT",
        market_type="futures",
        timeframe="15m",
        strategy_id=None,
        strategy_version=None,
        exchange_event_time=0.0,
        received_at=0.0,
    )


def _dirty(b: SharedStateBus) -> None:
    b.set_price("BTC_USDT", Decimal("100"))
    b.hard_stops[1] = "stop"  # type: ignore[assignment]
    b.append_kline("BTC_USDT:15m", {"ts": 1, "close": 1})
    b.recent_events.appendleft({"event_id": "e1"})
    b.push_event(_event(), dedupe_key="k")
    b.symbol_locks["BTC_USDT"]
    b.boot_stage = "READY"
    b.trading_ready = True
    b.reconcile_ok = True
    b.gate_status = "VERIFIED"
    b.margin_state = "REDUCE"
    b.margin_ratio = 1.2
    b.liq_level = "WARN"
    b.liq_min_room = 0.01
    b.liq_positions["BTC_USDT:LONG"] = {"level": "WARN"}
    b.ai_circuit_open = True
    b.ai_budget_exhausted = True
    b.open_blocked_stale_market = True
    b.kline_progress["BTC_USDT:15m"] = {"bars": 1, "needed": 40, "eta_min": 585}
    b.kline_backfill = {"done": True, "failed": ["x: y"]}
    b.time_offset_ms = 123.0
    b.rate_limit_hits_minute = 9
    b.feed_heartbeat_ms = 1
    b.news_intel["constraints"]["block_new_entries"] = True
    b.news_intel["phase"] = "ACTIVE"
    b.news_intel["data_trust"] = "STALE"
    b.news_intel["lease_expired"] = True
    b.news_intel["metrics"]["blocks_total"] = 42
    b._dedupe["k"] = 1.0


def test_reset_clears_every_field():
    b = SharedStateBus()
    _dirty(b)

    b.reset()

    assert b.latest_prices == {}
    assert b.latest_marks == {}
    assert b.price_ts_ms == {}
    assert b.klines == {}
    assert b.hard_stops == {}
    assert b.symbol_locks == {}
    assert b.event_queue.qsize() == 0
    assert b.recent_events == deque()
    assert b._dedupe == {}

    assert b.boot_stage == "BOOTING"
    assert b.trading_ready is False
    assert b.reconcile_ok is False
    assert b.gate_status == "UNVERIFIED"
    assert b.margin_state == "OK"
    assert b.margin_ratio is None
    assert b.liq_level == "NORMAL"
    assert b.liq_min_room is None
    assert b.liq_positions == {}
    assert b.ai_circuit_open is False
    assert b.ai_budget_exhausted is False
    assert b.open_blocked_stale_market is False
    assert b.kline_progress == {}
    assert b.kline_backfill == {}
    assert b.time_offset_ms == 0.0
    assert b.rate_limit_hits_minute == 0
    assert b.feed_heartbeat_ms == 0

    assert b.news_intel["constraints"]["block_new_entries"] is False
    assert b.news_intel["phase"] == "IDLE"
    assert b.news_intel["data_trust"] == "OK"
    assert b.news_intel["lease_expired"] is False
    assert b.news_intel["metrics"]["blocks_total"] == 0


def test_reset_keeps_queue_maxsize():
    b = SharedStateBus(queue_maxsize=7)
    b.reset()
    assert b.event_queue.maxsize == 7


def test_reset_returns_fresh_nested_objects():
    """A second reset must not hand back the same nested dicts (aliasing would re-leak state)."""
    b = SharedStateBus()
    b.reset()
    first_news = b.news_intel
    first_constraints = b.news_intel["constraints"]

    b.reset()

    assert b.news_intel is not first_news
    assert b.news_intel["constraints"] is not first_constraints


def test_module_singleton_has_reset():
    """The fixture resets the module-level `bus`, not a private copy."""
    bus.news_intel["constraints"]["block_new_entries"] = True
    bus.reset()
    assert bus.news_intel["constraints"]["block_new_entries"] is False
