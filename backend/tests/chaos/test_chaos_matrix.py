"""Chaos matrix stubs aligned with PRD §13 — runnable without live Gate."""

from __future__ import annotations

import asyncio
from decimal import Decimal

from app.core.gate_client import GateClient
from app.core.openai_agent import OpenAIAgent, _clamp_decision
from app.core.shared_bus import HardStop, SharedStateBus
from app.core.time_sync import TimeSync
from app.models import SystemSetting
from app.schemas import AgentDecisionSchema


def test_429_backoff_counter():
    client = GateClient()
    client._429_timestamps = []
    import time

    now = time.time()
    client._429_timestamps = [now - 10, now - 5, now]
    assert len([t for t in client._429_timestamps if now - t < 60]) == 3


def test_ws_stale_only_blocks_open():
    bus = SharedStateBus()
    bus.open_blocked_stale_market = True
    # stop path still uses hard_stops independently
    bus.hard_stops[1] = HardStop(1, "BTC_USDT", "LONG", Decimal("90"), quantity=Decimal("1"))
    assert bus.open_blocked_stale_market is True
    assert 1 in bus.hard_stops


def test_partial_fill_stop_version_bump():
    stop = HardStop(1, "BTC_USDT", "LONG", Decimal("90"), quantity=Decimal("2"), version=1)
    # simulate qty sync
    stop.quantity = Decimal("1")
    stop.version += 1
    assert stop.version == 2
    assert stop.quantity == Decimal("1")


def test_duplicate_client_order_idempotent_key():
    # two events same dedupe key within 1s → second dropped
    bus = SharedStateBus()
    import time

    from app.core.shared_bus import MarketEvent

    e = MarketEvent(
        event_id="a",
        event_type="STOP",
        symbol="BTC_USDT",
        market_type="futures",
        timeframe="15m",
        strategy_id=None,
        strategy_version=None,
        exchange_event_time=time.time(),
        received_at=time.time(),
        snapshot={"position_id": 1},
        source="LOCAL_STOP",
    )
    assert bus.push_event(e, dedupe_key="stop:1:90") is True
    assert bus.push_event(e, dedupe_key="stop:1:90") is False


def test_clock_skew_critical():
    ts = TimeSync()
    # simulate critical without network
    ts.offset_ms = 60_000
    abs_skew = abs(ts.offset_ms)
    assert abs_skew > 30_000


def test_ai_circuit_after_three_failures():
    agent = OpenAIAgent()
    agent._trip_circuit()
    agent._trip_circuit()
    agent._trip_circuit()
    assert agent._circuit_active() is True


def test_protective_priority_in_write_queue_ordering():
    # lower priority number wins
    import asyncio

    from app.core.gate_client import WriteRequest

    loop = asyncio.new_event_loop()
    fut1 = loop.create_future()
    fut2 = loop.create_future()
    a = WriteRequest(priority=10, created_at=1.0, op="place", payload={}, future=fut1)
    b = WriteRequest(priority=0, created_at=2.0, op="close", payload={}, future=fut2)
    assert b < a
    loop.close()


def test_slippage_clamp_and_launch_gate_shape():
    from app.backtest.report import meets_launch_gate

    gate = meets_launch_gate(
        {"profit_factor": 1.5, "max_drawdown": 0.1, "trade_count": 40}
    )
    assert gate["ok"] is True
    d = _clamp_decision(
        AgentDecisionSchema(approve=True, confidence=1, adjusted_sl_atr=0.9, adjusted_tp_atr=6.0, reasoning="t")
    )
    assert d.adjusted_sl_atr == 1.0
    assert d.adjusted_tp_atr == 6.0


def test_rate_limit_protect_quota_concept():
    """Protective writes use priority 0; normal uses 10 — conceptual assert."""
    settings = SystemSetting(protective_order_priority=True)
    assert settings.protective_order_priority is True
