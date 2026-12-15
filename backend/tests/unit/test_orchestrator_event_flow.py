"""Characterization tests for `TradingOrchestrator._handle_event`.

`_handle_event` is the single entry point from market signal to exchange order. It is a
long, branch-heavy routine, so these tests pin the *observable outcome* of every early
return path plus the happy path, before any refactor touches it.

Each test asserts on persisted state only (AuditLog / OrderIntent / TradeOrder / Position /
PositionStop + `bus.hard_stops`) — never on internal locals — so the assertions stay valid
across a pure code-motion refactor.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core import fill_ingest
from app.core import reconciler as recon_mod
from app.core import trading_orchestrator as orch
from app.core.clock import utcnow
from app.core.gate_client import gate_client
from app.core.openai_agent import AgentResult
from app.core.shared_bus import MarketEvent, bus
from app.models import (
    AuditLog,
    Base,
    OrderIntent,
    Position,
    PositionStop,
    Strategy,
    SystemSetting,
    TradeOrder,
)
from app.schemas import AgentDecisionSchema


async def _fake_meta(symbol: str, settings: Any = None) -> dict[str, Any]:
    return {"symbol": symbol, "contract_multiplier": "1", "position_mode": "single"}


async def _fake_meta_dual_plus(symbol: str, settings: Any = None) -> dict[str, Any]:
    return {"symbol": symbol, "contract_multiplier": "1", "position_mode": "dual_plus"}


@dataclass
class Snapshot:
    """Everything observable about one `_handle_event` run."""

    actions: list[tuple[str, str | None, str | None]] = field(default_factory=list)
    orders: list[tuple[str, str, str]] = field(default_factory=list)
    positions: list[tuple[str, str, str]] = field(default_factory=list)
    intents: list[str] = field(default_factory=list)
    stops: list[tuple[str, str, str]] = field(default_factory=list)
    # (position_id, side, stop_price, take_profit) — captured before the fixture resets `bus`
    hard_stop_details: list[tuple[int, str, str, str | None]] = field(default_factory=list)


async def _snapshot(session: AsyncSession) -> Snapshot:
    return Snapshot(
        actions=[
            (a.final_action, a.risk_reason, a.ai_status)
            for a in (await session.scalars(select(AuditLog).order_by(AuditLog.id))).all()
        ],
        orders=[
            (o.status, str(o.quantity), str(o.average_fill_price))
            for o in (await session.scalars(select(TradeOrder).order_by(TradeOrder.id))).all()
        ],
        positions=[
            (p.side, str(p.quantity), p.status)
            for p in (await session.scalars(select(Position).order_by(Position.id))).all()
        ],
        intents=[i.status for i in (await session.scalars(select(OrderIntent).order_by(OrderIntent.id))).all()],
        stops=[
            (s.symbol, str(s.stop_price), s.status)
            for s in (await session.scalars(select(PositionStop).order_by(PositionStop.id))).all()
        ],
        hard_stop_details=[
            (pid, hs.side, str(hs.stop_price), str(hs.take_profit) if hs.take_profit is not None else None)
            for pid, hs in sorted(bus.hard_stops.items())
        ],
    )


@contextlib.asynccontextmanager
async def orch_env(
    *,
    execution_mode: str = "DRY_RUN",
    mock_market: bool = True,
    kill_switch: bool = False,
):
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    # The orchestrator is a module-level singleton; its AI throttle state would otherwise
    # leak across tests and make results order-dependent.
    orch.trading_orchestrator._ai_last_by_symbol.clear()
    orch.trading_orchestrator._ai_inflight = 0
    bus.reset()
    bus.reconcile_ok = True

    async with Session() as session:
        settings = SystemSetting(
            execution_mode=execution_mode, mock_market=mock_market, kill_switch=kill_switch
        )
        session.add(settings)
        await session.commit()
        try:
            with patch.object(orch, "SessionLocal", Session), patch.object(
                recon_mod, "SessionLocal", Session
            ), patch.object(fill_ingest, "SessionLocal", Session), patch.object(
                gate_client, "get_market_meta", _fake_meta
            ):
                yield session, settings, Session
        finally:
            # The orchestrator is a singleton and `gate_client` owns a long-lived write worker
            # bound to this loop. Leave either behind and the next test in the same process
            # waits forever on a future nobody resolves.
            await gate_client.stop_worker()
            pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            await engine.dispose()
            orch.trading_orchestrator._ai_last_by_symbol.clear()
            orch.trading_orchestrator._ai_inflight = 0
            bus.reset()


async def _add_strategy(session: AsyncSession, **kw: Any) -> Strategy:
    base: dict[str, Any] = dict(
        name="t",
        strategy_type="EMA_PULLBACK",
        symbol="BTC_USDT",
        status="RUNNING",
        enable_ai_filter=False,
        risk_per_trade_pct=Decimal("0.001"),
        target_leverage=Decimal("1"),
        params_json={"sl_atr_mult": 1.5, "tp_atr_mult": 2.5},
    )
    base.update(kw)
    st = Strategy(**base)
    session.add(st)
    await session.commit()
    return st


def _signal_event(strategy_id: int, *, signal: str = "LONG", source: str = "FAST_SIGNAL") -> MarketEvent:
    return MarketEvent(
        event_id="e1",
        event_type="FAST_SIGNAL",
        symbol="BTC_USDT",
        market_type="futures",
        timeframe="15m",
        strategy_id=strategy_id,
        strategy_version=1,
        exchange_event_time=time.time(),
        received_at=time.time(),
        snapshot={"signal": signal, "indicators": {"close": 100, "atr": 2}},
        source=source,
    )


# ---------------------------------------------------------------- early-return paths


@pytest.mark.asyncio
async def test_unknown_strategy_returns_without_side_effects():
    async with orch_env() as (session, _settings, Session):
        await orch.trading_orchestrator._handle_event(_signal_event(strategy_id=9999))
        async with Session() as chk:
            snap = await _snapshot(chk)
    assert snap.actions == []
    assert snap.orders == []
    assert snap.positions == []


@pytest.mark.asyncio
async def test_no_signal_records_audit_and_stops():
    async with orch_env() as (session, _settings, Session):
        st = await _add_strategy(session)
        await orch.trading_orchestrator._handle_event(_signal_event(st.id, signal="NONE"))
        async with Session() as chk:
            snap = await _snapshot(chk)
    assert [(a, r) for a, r, _ in snap.actions] == [("NO_SIGNAL", None)]
    assert snap.orders == []
    assert snap.positions == []


@pytest.mark.asyncio
async def test_ai_budget_exhausted_rejects_before_order():
    async with orch_env() as (session, settings, Session):
        st = await _add_strategy(session, enable_ai_filter=True)
        settings.ai_budget_day = utcnow().strftime("%Y-%m-%d")
        settings.ai_calls_used_today = settings.ai_daily_call_limit
        await session.commit()
        await orch.trading_orchestrator._handle_event(_signal_event(st.id))
        async with Session() as chk:
            snap = await _snapshot(chk)
    assert snap.actions == [("AI_REJECTED", None, "AI_BUDGET_EXHAUSTED")]
    assert snap.orders == []
    assert snap.positions == []


@pytest.mark.asyncio
async def test_ai_rejection_blocks_entry():
    async with orch_env() as (session, _settings, Session):
        st = await _add_strategy(session, enable_ai_filter=True)
        rejected = AgentResult(
            decision=AgentDecisionSchema(
                approve=False, confidence=0.2, adjusted_sl_atr=1.5, adjusted_tp_atr=2.5, reasoning="no"
            ),
            ai_source="live",
            ai_provider="openai",
            ai_model="gpt-4o-mini",
            ai_status="OK",
            latency_ms=1.0,
        )
        with patch.object(orch.openai_agent, "judge", return_value=rejected):
            await orch.trading_orchestrator._handle_event(_signal_event(st.id))
        async with Session() as chk:
            snap = await _snapshot(chk)
    assert [a for a, _, _ in snap.actions] == ["AI_REJECTED"]
    assert snap.orders == []
    assert snap.positions == []


@pytest.mark.asyncio
async def test_live_mode_with_mock_market_is_rejected():
    async with orch_env(execution_mode="TESTNET", mock_market=True) as (session, _settings, Session):
        st = await _add_strategy(session)
        await orch.trading_orchestrator._handle_event(_signal_event(st.id))
        async with Session() as chk:
            snap = await _snapshot(chk)
    assert [(a, r) for a, r, _ in snap.actions] == [("RISK_REJECTED", "TRADE_REJECTED_MOCK_MARKET")]
    assert snap.orders == []


@pytest.mark.asyncio
async def test_risk_guard_rejection_blocks_entry():
    async with orch_env() as (session, settings, Session):
        # Oversized risk is now clamped to the per-position cap (see _position_cap_clamps_...).
        # A cap so small that even one min-size contract does not fit still rejects.
        settings.max_position_notional_pct = Decimal("0.000001")
        await session.commit()
        st = await _add_strategy(session, risk_per_trade_pct=Decimal("0.5"))
        await orch.trading_orchestrator._handle_event(_signal_event(st.id))
        async with Session() as chk:
            snap = await _snapshot(chk)
    assert [(a, r) for a, r, _ in snap.actions] == [("RISK_REJECTED", "EXPOSURE_EXCEEDED")]
    assert snap.orders == []
    assert snap.positions == []


@pytest.mark.asyncio
async def test_kill_switch_is_rejected_before_reaching_place_orders():
    """Kill switch is enforced inside RiskGuard, so `_handle_event` never reaches the
    `not place_orders` branch — that branch is only reachable for MANUAL_TEST events."""
    async with orch_env(kill_switch=True) as (session, _settings, Session):
        st = await _add_strategy(session)
        await orch.trading_orchestrator._handle_event(_signal_event(st.id))
        async with Session() as chk:
            snap = await _snapshot(chk)
    assert [(a, r) for a, r, _ in snap.actions] == [("RISK_REJECTED", "KILL_SWITCH")]
    assert snap.orders == []
    assert snap.positions == []


@pytest.mark.asyncio
async def test_dual_plus_position_mode_is_rejected():
    async with orch_env() as (session, _settings, Session):
        st = await _add_strategy(session)
        with patch.object(gate_client, "get_market_meta", _fake_meta_dual_plus):
            await orch.trading_orchestrator._handle_event(_signal_event(st.id))
        async with Session() as chk:
            snap = await _snapshot(chk)
    assert [(a, r) for a, r, _ in snap.actions] == [("RISK_REJECTED", "POSITION_MODE_UNSUPPORTED")]
    assert snap.orders == []


# ---------------------------------------------------------------- happy path


@pytest.mark.asyncio
async def test_happy_path_places_order_position_and_local_stop():
    async with orch_env() as (session, _settings, Session):
        st = await _add_strategy(session)
        await orch.trading_orchestrator._handle_event(_signal_event(st.id))
        async with Session() as chk:
            snap = await _snapshot(chk)

    assert [(a, r) for a, r, _ in snap.actions] == [("ORDER_PLACED", "OK")]

    # Intent-first: an intent row must exist and end up FILLED in DRY_RUN
    assert snap.intents == ["FILLED"]

    assert len(snap.orders) == 1
    status, qty, fill_px = snap.orders[0]
    assert status == "FILLED"
    assert Decimal(qty) == Decimal("3.333")
    assert Decimal(fill_px) == Decimal("100")

    assert len(snap.positions) == 1
    side, pos_qty, pos_status = snap.positions[0]
    assert (side, pos_status) == ("LONG", "OPEN")
    assert Decimal(pos_qty) == Decimal("3.333")

    # Local hard stop registered under the real position id and persisted as PositionStop
    assert len(snap.hard_stop_details) == 1
    assert snap.stops == [("BTC_USDT", "97.000000000000", "ACTIVE")]

    _pid, hs_side, hs_stop, hs_tp = snap.hard_stop_details[0]
    assert hs_side == "LONG"
    assert Decimal(hs_stop) == Decimal("97")
    assert Decimal(hs_tp) == Decimal("105")


@pytest.mark.asyncio
async def test_manual_test_event_never_places_real_order():
    async with orch_env() as (session, _settings, Session):
        st = await _add_strategy(session)
        ev = _signal_event(st.id, source="MANUAL_TEST")
        ev.event_type = "MANUAL_TEST"
        await orch.trading_orchestrator._handle_event(ev)
        async with Session() as chk:
            snap = await _snapshot(chk)
    # MANUAL_TEST is analysis-only: the `not place_orders` branch
    assert [(a, r) for a, r, _ in snap.actions] == [("NO_SIGNAL", "OK_ANALYSIS_ONLY")]
    assert snap.orders == []
    assert snap.positions == []
