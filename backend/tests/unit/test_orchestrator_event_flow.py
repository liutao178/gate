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
import json
import time
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.settings import put_settings
from app.core import fill_ingest, power_guard
from app.core import notifier as notifier_module
from app.core import reconciler as recon_mod
from app.core import trading_orchestrator as orch
from app.core.clock import utcnow
from app.core.gate_client import gate_client
from app.core.openai_agent import AgentResult, OpenAIAgent
from app.core.position_closer import _confirmed_net, close_position_market
from app.core.shared_bus import MarketEvent, bus
from app.core.stop_monitor import StopMonitor
from app.models import (
    Alert,
    AuditLog,
    Base,
    OrderIntent,
    Position,
    PositionStop,
    Strategy,
    SystemSetting,
    TradeFill,
    TradeOrder,
)
from app.schemas import AgentDecisionSchema, SettingsUpdate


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
@pytest.mark.parametrize("current,target", [("LIVE", None), ("LIVE", "DRY_RUN"), ("DRY_RUN", "LIVE")])
async def test_live_risk_cannot_change_with_mode(current, target):
    async with orch_env(execution_mode=current) as (session, settings, _):
        mode = {"execution_mode": target} if target else {}
        with pytest.raises(HTTPException) as error:
            await put_settings(SettingsUpdate(**mode, margin_auto_reduce=False, confirm_live="CONFIRM LIVE"), session)
        assert error.value.status_code == 409
        assert settings.execution_mode == current and settings.margin_auto_reduce


@pytest.mark.asyncio
async def test_live_requires_liquidation_checks_before_health_probe():
    async with orch_env() as (session, settings, _):
        settings.min_liq_distance_pct = Decimal(0)
        await session.commit()
        with patch.object(gate_client, "health_check") as check, pytest.raises(HTTPException) as error:
            await put_settings(SettingsUpdate(execution_mode="LIVE", confirm_live="CONFIRM LIVE"), session)
        assert error.value.status_code == 400
        check.assert_not_awaited()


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
@pytest.mark.parametrize("symbol, expected", [("BTC_USDT", "POSITION_CAP"), ("ETH_USDT", "POSITION_CAP")])
async def test_minimum_order_too_large_skips_ai(symbol, expected):
    async with orch_env() as (session, settings, Session):
        settings.account_equity_usdt = Decimal("47.86")
        strategy = await _add_strategy(session, enable_ai_filter=True, symbol=symbol)
        event = _signal_event(strategy.id)
        event.symbol = symbol
        event.snapshot["indicators"]["close"] = 45612 if symbol == "BTC_USDT" else 1411
        if symbol == "BTC_USDT":
            session.add(Position(
                strategy_id=strategy.id, symbol=symbol, side="LONG", quantity=Decimal("2"),
                entry_price=Decimal("45612"), contract_multiplier=Decimal("0.0001"), status="OPEN",
                market_type="futures", execution_mode="DRY_RUN", stop_loss_price=Decimal("43940"),
            ))
            await session.commit()
        meta = {"contract_multiplier": "0.0001" if symbol == "BTC_USDT" else "0.01", "min_qty": "1"}
        with patch.object(gate_client, "get_market_meta", return_value=meta), patch.object(orch.openai_agent, "judge") as judge:
            await orch.trading_orchestrator._handle_event(event)
            judge.assert_not_awaited()
        async with Session() as check:
            audit = (await check.scalars(select(AuditLog))).one()
            assert audit.ai_status == "SKIPPED_PRECHECK" and audit.ai_approved is None
            assert audit.indicators_snapshot["capacity_check"]["limit"] == expected
            assert (await check.get(SystemSetting, settings.id)).ai_calls_used_today == 0
            assert not (await _snapshot(check)).orders


@pytest.mark.asyncio
async def test_ai_timeout_is_identifiable_without_error_body():
    async with orch_env() as (session, settings, Session):
        settings.openai_api_key_enc = "test-only"
        settings.ai_failure_policy = "REJECT"
        strategy = await _add_strategy(session, enable_ai_filter=True)
        with patch.object(orch, "openai_agent", OpenAIAgent()), patch("openai.AsyncOpenAI") as client:
            client.return_value.chat.completions.create = AsyncMock(side_effect=TimeoutError("private-body"))
            await orch.trading_orchestrator._handle_event(_signal_event(strategy.id))
        async with Session() as check:
            audit = (await check.scalars(select(AuditLog))).one()
            assert audit.final_action == "AI_REJECTED"
            assert audit.indicators_snapshot["ai_failure"]["code"] == "AI_TIMEOUT"
            assert "private-body" not in str(audit.indicators_snapshot)
            assert not (await _snapshot(check)).orders


@pytest.mark.asyncio
async def test_resume_requires_auth_reconcile_and_market_then_rejects_stale_signal():
    async with orch_env(execution_mode="TESTNET", mock_market=False) as (session, settings, Session):
        strategy = await _add_strategy(session, enable_ai_filter=True)
        event = _signal_event(strategy.id)
        bus.loop_tick = time.time() - 3600
        bus.trading_ready = True
        assert not bus.status_snapshot()["trading_ready"]
        assert (await orch.risk_guard.evaluate_close(session, settings, symbol=event.symbol)).approved
        with (
            patch.object(power_guard, "SessionLocal", Session),
            patch.object(power_guard.market_feed, "resume") as reconnect,
            patch.object(power_guard.private_feed, "stop"),
            patch.object(power_guard.private_feed, "start"),
            patch.object(gate_client, "probe_mode_credentials", return_value={"ok": False}) as probe,
            patch.object(power_guard.reconciler, "run", return_value={"ok": False}) as reconcile,
            patch.object(orch.openai_agent, "judge") as judge,
        ):
            await power_guard._tick()
            assert bus.resume_stage == "CLOCK_AND_AUTH"
            reconcile.assert_not_awaited()
            probe.return_value = {"ok": True, "time_sync": {"ok": True, "severity": "OK", "offset_ms": 1}}
            await power_guard._tick()
            assert bus.resume_stage == "RECONCILE" and not bus.reconcile_ok
            reconcile.return_value = {"ok": True}
            bus.market_source = "gate-ws"
            bus.open_blocked_stale_market = False
            bus.kline_backfill = {"done": False}
            await power_guard._tick()
            assert bus.resume_stage == "MARKET_WARMUP"
            bus.kline_backfill = {"done": True}
            await power_guard._tick()
            assert not bus.resume_blocked() and bus.resume_blocked(event.received_at)
            reconnect.assert_awaited_once()
            await orch.trading_orchestrator._handle_event(event)
            judge.assert_not_awaited()
            async with Session() as check:
                assert (await _snapshot(check)).actions == [("RISK_REJECTED", "RESUME_REQUIRED", "SKIPPED_PRECHECK")]


@pytest.mark.asyncio
async def test_sleep_request_restores_previous_state_even_on_error():
    with patch.object(power_guard, "_execution_state", return_value=0x80000000) as setter:
        with pytest.raises(RuntimeError, match="shutdown"):
            async with power_guard.power_guard():
                assert bus.sleep_prevented
                raise RuntimeError("shutdown")
        assert [call.args[0] for call in setter.call_args_list] == [0x80000001, 0x80000000]
        assert not bus.sleep_prevented


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["gate_testnet_api_key", "gate_testnet_api_secret", "gate_testnet_base_url"])
async def test_account_change_cannot_reuse_position_or_probe_new_account(field):
    async with orch_env(execution_mode="TESTNET", mock_market=False) as (session, settings, _):
        settings.gate_testnet_api_key_enc = "test-only-original"
        position = Position(symbol="BTC_USDT", side="SHORT", quantity=Decimal(2), execution_mode="TESTNET")
        session.add(position)
        await session.commit()
        with patch.object(gate_client, "health_check") as probe:
            with pytest.raises(HTTPException) as error:
                await put_settings(SettingsUpdate(execution_mode="TESTNET", **{field: "test-only-change"}), session)
            assert error.value.status_code == 409
            probe.assert_not_awaited()
        assert settings.gate_testnet_api_key_enc == "test-only-original"
        assert position.quantity == 2
        with pytest.raises(HTTPException) as error:
            await put_settings(SettingsUpdate(execution_mode="DRY_RUN"), session)
        assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_account_change_cannot_bypass_history_in_dry_run():
    async with orch_env() as (session, settings, _):
        session.add(TradeOrder(client_order_id="previous", symbol="BTC_USDT", side="SELL",
                               execution_mode="TESTNET", status="FILLED"))
        await session.commit()
        with pytest.raises(HTTPException) as error:
            await put_settings(SettingsUpdate(gate_testnet_api_key="other-test-only"), session)
        assert error.value.status_code == 409
        assert settings.gate_testnet_api_key_enc is None


@pytest.mark.asyncio
async def test_new_account_is_probed_before_commit_and_needs_reconcile():
    async with orch_env() as (session, settings, _):
        async def probe(candidate):
            assert candidate.execution_mode == "TESTNET"
            assert candidate.gate_testnet_api_key_enc == "test-only-key"
            assert candidate.gate_testnet_api_secret_enc == "test-only-secret"
            return {"ok": True, "status": "VERIFIED"}

        with patch.object(gate_client, "health_check", probe):
            await put_settings(SettingsUpdate(execution_mode="TESTNET", gate_testnet_api_key="test-only-key",
                                              gate_testnet_api_secret="test-only-secret"), session)
        assert not bus.reconcile_ok and not bus.trading_ready
        assert settings.equity_peak_usdt is None
        await put_settings(SettingsUpdate(gate_testnet_api_key="test-only-key"), session)
        with pytest.raises(HTTPException) as error:
            await put_settings(SettingsUpdate(gate_testnet_api_key="other-test-only"), session)
        assert error.value.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["LONG", "SHORT"])
async def test_single_mode_other_owner_blocks_entry_before_ai(side):
    async with orch_env(execution_mode="TESTNET", mock_market=False) as (session, settings, Session):
        original = await _add_strategy(session)
        candidate = await _add_strategy(session, enable_ai_filter=True)
        session.add(Position(strategy_id=original.id, symbol="BTC_USDT", execution_mode="TESTNET",
                             quantity=112, side=side, status="OPEN"))
        await session.commit()
        with patch.object(orch.openai_agent, "judge") as judge, patch.object(gate_client, "set_leverage") as leverage:
            await orch.trading_orchestrator._handle_event(_signal_event(candidate.id))
            judge.assert_not_awaited()
            leverage.assert_not_awaited()
        async with Session() as check:
            assert await check.scalar(select(AuditLog.risk_reason)) == "SYMBOL_OCCUPIED"
            assert not (await _snapshot(check)).orders


@pytest.mark.asyncio
async def test_occupied_signal_groups_only_same_bar_direction_strategy_and_position():
    async with orch_env(execution_mode="TESTNET", mock_market=False) as (session, settings, Session):
        owner = await _add_strategy(session)
        other = await _add_strategy(session)
        position = Position(strategy_id=owner.id, symbol="BTC_USDT", execution_mode="TESTNET",
                            quantity=112, side="LONG", status="OPEN")
        session.add(position)
        await session.commit()

        async def send(strategy, bar_ts=900, direction="LONG", close=100):
            event = _signal_event(strategy.id, signal=direction, source="STRATEGY_SIGNAL")
            event.event_type = "SIGNAL"
            event.snapshot["bar_ts"] = bar_ts
            event.snapshot["indicators"]["close"] = close
            await orch.trading_orchestrator._handle_event(event)
            return event.received_at

        with patch.object(orch.trading_orchestrator, "_apply_ai_filter", return_value=(False, False, None)) as ai:
            await send(owner)
            await send(other)
            await send(owner, direction="SHORT")
            last = await send(owner, close=101)
            await send(owner, bar_ts=1800)
            ai.assert_not_awaited()
            position.status = "CLOSED"
            await session.commit()
            await send(owner, bar_ts=1800)
            ai.assert_awaited_once()
            session.add(Position(strategy_id=other.id, symbol="BTC_USDT", execution_mode="TESTNET",
                                 quantity=35, side="SHORT", status="OPEN"))
            await session.commit()
            await send(owner, bar_ts=1800)
            ai.assert_awaited_once()

        async with Session() as check:
            logs = (await check.scalars(select(AuditLog).order_by(AuditLog.id))).all()
            assert all(log.risk_reason == "SYMBOL_OCCUPIED" and log.ai_status == "SKIPPED_PRECHECK" for log in logs)
            assert [log.indicators_snapshot["repeat_count"] for log in logs] == [1, 0, 0, 0, 0]
            assert logs[0].indicators_snapshot["close"] == 100
            assert logs[0].indicators_snapshot["last_received_ms"] == int(last * 1000)
            assert not (await _snapshot(check)).orders


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["SYMBOL_OCCUPIED", "RESIDUAL_PROTECTION_ORDER", "OWNERSHIP_UNVERIFIED"])
async def test_single_mode_remote_conflict_prevents_exchange_writes(monkeypatch, reason):
    async with orch_env(execution_mode="TESTNET", mock_market=False) as (session, settings, Session):
        strategy = await _add_strategy(session)
        monkeypatch.setattr(gate_client, "get_funding", AsyncMock(return_value={}))
        monkeypatch.setattr(gate_client, "list_open_orders", AsyncMock(return_value=[]))
        monkeypatch.setattr(gate_client, "get_positions", AsyncMock(return_value=[{"symbol": strategy.symbol}]))
        conditionals = AsyncMock(return_value=[{"id": "old"}] if reason == "RESIDUAL_PROTECTION_ORDER" else [])
        if reason == "OWNERSHIP_UNVERIFIED":
            conditionals.side_effect = TimeoutError()
        monkeypatch.setattr(gate_client, "list_open_conditionals", conditionals)
        with patch.object(gate_client, "place_order") as submit, patch.object(gate_client, "set_leverage") as leverage:
            await orch.trading_orchestrator._handle_event(_signal_event(strategy.id))
            submit.assert_not_awaited()
            leverage.assert_not_awaited()
        async with Session() as check:
            assert await check.scalar(select(OrderIntent.status)) == "FAILED"
            assert await check.scalar(select(TradeOrder.last_error_code)) == reason


@pytest.mark.asyncio
async def test_missing_position_cannot_rebind_to_next_long(monkeypatch):
    async with orch_env(execution_mode="TESTNET", mock_market=False) as (session, settings, Session):
        pos = Position(symbol="BTC_USDT", side="LONG", quantity=2, status="OPEN", execution_mode="TESTNET")
        session.add(pos)
        await session.commit()
        remote = AsyncMock(return_value=[])
        monkeypatch.setattr(gate_client, "get_positions", remote)
        monkeypatch.setattr(gate_client, "get_position_close", AsyncMock(return_value=[]))
        monkeypatch.setattr(gate_client, "list_open_orders", AsyncMock(return_value=[]))
        monkeypatch.setattr(orch.notifier, "emit", AsyncMock())
        for rows in ([], [], [{"symbol": pos.symbol, "side": "LONG", "quantity": "112"}]):
            remote.return_value = rows
            assert not (await recon_mod.reconciler.run())["ok"]
        async with Session() as check:
            stored = await check.get(Position, pos.id)
            assert stored.quantity == 2 and stored.status == "RECONCILIATION_REQUIRED"
            assert pos.id not in bus.hard_stops


@pytest.mark.asyncio
async def test_gate_net_requires_same_order_and_position(monkeypatch):
    pos = Position(symbol="BTC_USDT", side="LONG", quantity=112, exchange_position_id="gate-open:100")
    history = dict(contract=pos.symbol, text="t-fst-test", order_id=42, side="long", max_size=112,
                   first_open_time=100, pnl="-0.47183545")
    monkeypatch.setattr(gate_client, "get_position_close", AsyncMock(return_value=[history]))
    settings = SystemSetting(execution_mode="TESTNET")
    assert await _confirmed_net(settings, pos, "t-fst-test", "42") == Decimal("-0.47183545")
    assert await _confirmed_net(settings, pos, "t-fst-test", "43") is None
    history["first_open_time"] = 101
    assert await _confirmed_net(settings, pos, "t-fst-test", "42") is None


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
@pytest.mark.parametrize("reason", ["KILL_SWITCH", "EXECUTION_MODE_CHANGED", "RISK_PROFILE_CHANGED"])
async def test_entry_rechecks_settings_after_intent_commit(monkeypatch, reason):
    async with orch_env() as (session, _settings, Session):
        strategy = await _add_strategy(session)
        execute = orch.trading_orchestrator._execute_entry

        async def change_settings(draft):
            async with Session() as other:
                settings = await other.scalar(select(SystemSetting))
                if reason == "KILL_SWITCH":
                    settings.kill_switch = True
                elif reason == "RISK_PROFILE_CHANGED":
                    settings.risk_profile = "BALANCED"
                else:
                    settings.execution_mode = "TESTNET"
                await other.commit()
            await execute(draft)

        monkeypatch.setattr(orch.trading_orchestrator, "_execute_entry", change_settings)
        with patch.object(gate_client, "place_order") as submit:
            await orch.trading_orchestrator._handle_event(_signal_event(strategy.id))
            submit.assert_not_awaited()
        async with Session() as check:
            assert await check.scalar(select(OrderIntent.status)) == "FAILED"
            assert await check.scalar(select(TradeOrder.last_error_code)) == reason


@pytest.mark.asyncio
@pytest.mark.parametrize("arrival", ["WS_FIRST", "REST_FIRST", "LATE_ACK"])
async def test_entry_protection_and_fills_survive_concurrent_reconcile(monkeypatch, arrival):
    async with orch_env(execution_mode="TESTNET", mock_market=False) as (session, _settings, Session):
        strategy = await _add_strategy(session)
        remote = [{"symbol": "BTC_USDT", "side": "LONG", "quantity": "3.333", "entry_price": "100"}]
        snapshots = AsyncMock(return_value=[])
        monkeypatch.setattr(gate_client, "list_open_conditionals", AsyncMock(return_value=[]))
        rearm = AsyncMock(return_value={"ok": True, "id": "duplicate"})
        monkeypatch.setattr(gate_client, "get_positions", snapshots)
        monkeypatch.setattr(gate_client, "list_open_orders", AsyncMock(return_value=[]))
        monkeypatch.setattr(gate_client, "get_funding", AsyncMock(return_value={}))
        monkeypatch.setattr(gate_client, "set_leverage", AsyncMock(return_value={"ok": True}))
        monkeypatch.setattr(gate_client, "place_price_order", rearm)
        trade = dict(id=1234, order_id=42, contract="BTC_USDT", size="3.333", price="100", fee="0.01")
        pending = []

        async def place_order(settings, **params):
            snapshots.assert_awaited_once()
            snapshots.return_value = remote
            snapshots.reset_mock()
            trade["text"] = params["client_order_id"]
            if arrival != "REST_FIRST":
                assert await fill_ingest.ingest_user_trades([trade]) == 1
            for trigger in ("EVENT", "PERIODIC"):
                pending.append(asyncio.create_task(recon_mod.reconciler.run(trigger=trigger)))
            await asyncio.sleep(0)
            snapshots.assert_not_awaited()
            return {
                "ok": True, "status": "ACKNOWLEDGED" if arrival == "LATE_ACK" else "FILLED",
                "exchange_order_id": "42", "filled_quantity": "3.333", "average_fill_price": "100",
                "stop_order_id": "stop", "tp_order_id": "profit",
            }

        monkeypatch.setattr(gate_client, "place_order", place_order)
        await asyncio.wait_for(orch.trading_orchestrator._handle_event(_signal_event(strategy.id)), 5)
        assert len(pending) == 2
        results = await asyncio.wait_for(asyncio.gather(*pending), 5)
        assert all(result["ok"] for result in results)
        rearm.assert_not_awaited()
        inserted = await asyncio.gather(*(fill_ingest.ingest_user_trades([trade]) for _ in range(2)))
        assert sum(inserted) == int(arrival == "REST_FIRST")
        async with Session() as check:
            position = (await check.scalars(select(Position))).one()
            assert (position.protection_order_id, position.take_profit_order_id) == ("stop", "profit")
            fill = (await check.scalars(select(TradeFill))).one()
            assert fill.exchange_fill_id == "gt-1234"
            order = (await check.scalars(select(TradeOrder))).one()
            assert order.status == "FILLED" and order.filled_quantity == fill.quantity
            assert order.fee_amount == Decimal("0.01")


@pytest.mark.asyncio
async def test_interrupted_close_reuses_order_and_does_not_charge_exchange_net_twice(monkeypatch):
    async with orch_env(execution_mode="TESTNET", mock_market=False) as (session, _settings, Session):
        position = Position(symbol="BTC_USDT", side="LONG", quantity=2, execution_mode="TESTNET",
                            entry_price=100, status="CLOSING")
        session.add(position)
        await session.flush()
        session.add(TradeOrder(client_order_id="t-man-interrupted", symbol="BTC_USDT", side="SELL",
                               quantity=2, exec_channel="MANUAL_CLOSE", status="SUBMITTING", execution_mode="TESTNET"))
        await session.commit()
        history = [dict(text="t-man-interrupted", time=time.time(), side="long", short_price="99", pnl="-2.02")]
        monkeypatch.setattr(gate_client, "get_positions", AsyncMock(return_value=[]))
        monkeypatch.setattr(gate_client, "list_open_orders", AsyncMock(return_value=[]))
        monkeypatch.setattr(gate_client, "get_position_close", AsyncMock(return_value=history))
        monkeypatch.setattr(gate_client, "_request", AsyncMock(return_value=[]))
        await recon_mod.reconciler.run(trigger="BOOT")
        trade = dict(id=999, text="t-man-interrupted", contract="BTC_USDT", size=-2, price=99, fee="0.02")
        assert await fill_ingest.ingest_user_trades([trade]) == 1
        async with Session() as check:
            closed = (await check.scalars(select(Position))).one()
            order = (await check.scalars(select(TradeOrder))).one()
            assert closed.status == "CLOSED" and order.status == "FILLED"
            assert closed.realized_pnl == order.realized_pnl == Decimal("-2.02")


@pytest.mark.asyncio
@pytest.mark.parametrize("early", [True, False])
async def test_close_does_not_lock_equity_updates_or_lose_fill_fee(tmp_path, monkeypatch, early):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'close.db').as_posix()}",
                                 connect_args={"timeout": 0.1})
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(fill_ingest, "SessionLocal", sessions)
        monkeypatch.setattr(recon_mod, "SessionLocal", sessions)
        monkeypatch.setattr(gate_client, "get_positions", AsyncMock(return_value=[]))
        monkeypatch.setattr(gate_client, "list_open_orders", AsyncMock(return_value=[]))
        monkeypatch.setattr(gate_client, "get_market_meta", AsyncMock(return_value={"contract_multiplier": "0.0001"}))
        monkeypatch.setattr(gate_client, "get_funding_paid", AsyncMock(return_value=Decimal(0)))
        monkeypatch.setattr(gate_client, "_request", AsyncMock(return_value=[]))
        trade = dict(id=1696290172, order_id=88, contract="BTC_USDT", size=-2, price="45402.9", fee="0.00454029")

        async def update_equity():
            async with sessions() as other:
                settings = await other.scalar(select(SystemSetting))
                settings.account_equity_usdt -= Decimal("0.01")
                await other.commit()

        async def send(settings, **params):
            await update_equity()
            trade["text"] = params["client_order_id"]
            if early:
                assert await fill_ingest.ingest_user_trades([trade]) == 1
            assert (await recon_mod.reconciler.run(trigger="EVENT"))["ok"]
            return dict(ok=True, exchange_order_id="88", average_fill_price="45402.9")

        async def cancel(settings, order_id):
            await update_equity()
            return {"ok": True}

        monkeypatch.setattr(gate_client, "close_position", send)
        monkeypatch.setattr(gate_client, "cancel_price_order", cancel)
        async with sessions() as session:
            settings = SystemSetting(execution_mode="TESTNET", mock_market=False)
            session.add(settings)
            strategy = await _add_strategy(session)
            position = Position(symbol="BTC_USDT", strategy_id=strategy.id, side="LONG", quantity=2,
                                execution_mode="TESTNET", entry_price=Decimal("45423.9"),
                                entry_order_id="t-gat-order", protection_order_id="123")
            session.add(position)
            session.add(TradeOrder(client_order_id="t-gat-order", symbol=position.symbol, side="BUY",
                                   quantity=2, filled_quantity=2, status="FILLED", fee_amount=Decimal("0.00454239")))
            await session.commit()
            async with bus.close_intent_locks[position.id]:
                result = await close_position_market(session, settings, position, reason="MANUAL_CLOSE",
                                                     channel="MANUAL_CLOSE", id_prefix="t-man")
                assert result["ok"]
                await session.commit()
        assert await fill_ingest.ingest_user_trades([trade]) == int(not early)
        assert await fill_ingest.ingest_user_trades([trade]) == 0
        async with sessions() as check:
            expected = Decimal("-0.01328268")
            closed = (await check.scalars(select(Position))).one()
            assert (closed.status, closed.close_reason, closed.realized_pnl) == ("CLOSED", "MANUAL_CLOSE", expected)
            assert await check.scalar(select(Strategy.realized_pnl)) == expected
            order = await check.scalar(select(TradeOrder).where(TradeOrder.exchange_order_id == "88"))
            assert order.realized_pnl == expected and order.fee_amount == Decimal(trade["fee"])
            assert (await check.scalars(select(TradeFill.exchange_fill_id))).one() == "gt-1696290172"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_late_partial_fill_does_not_replace_rest_totals():
    async with orch_env(execution_mode="TESTNET", mock_market=False) as (session, _settings, Session):
        session.add(TradeOrder(
            client_order_id="t-gat-late", exchange_order_id="42", symbol="BTC_USDT", side="BUY",
            execution_mode="TESTNET", status="FILLED", quantity=2, filled_quantity=2, average_fill_price=100,
        ))
        await session.commit()
        await fill_ingest.ingest_user_trades([dict(id=71, order_id=42, size=1, price=99, fee="0.01")])
        await fill_ingest.ingest_orders([dict(id=42, size=2, left=1, fill_price=99, status="open")])
        async with Session() as check:
            order = (await check.scalars(select(TradeOrder))).one()
            assert (order.status, order.filled_quantity, order.average_fill_price) == ("FILLED", 2, 100)
        await fill_ingest.ingest_user_trades([dict(id=72, order_id=42, size=1, price=101, fee="0.02")])
        async with Session() as check:
            order = (await check.scalars(select(TradeOrder))).one()
            assert (order.filled_quantity, order.average_fill_price, order.fee_amount) == (2, 100, Decimal("0.03"))


@pytest.mark.asyncio
async def test_rollback_discards_deferred_alerts_without_silencing_future_alerts(monkeypatch):
    alerts = notifier_module.Notifier()
    async with orch_env() as (_session, _settings, Session):
        monkeypatch.setattr(notifier_module, "SessionLocal", Session)
        monkeypatch.setattr(alerts, "_toast", AsyncMock())
        details = dict(event_key="MISSING_STOP", level="P0", title="test", message="test")
        with pytest.raises(RuntimeError, match="rollback"):
            async with alerts.defer_until_commit():
                await alerts.emit(**details)
                raise RuntimeError("rollback")
        async with Session() as check:
            assert await check.scalar(select(Alert)) is None
        await alerts.emit(**details)
        async with Session() as check:
            assert (await check.scalars(select(Alert.event_key))).one() == "MISSING_STOP"


@pytest.mark.asyncio
async def test_adoption_commits_before_alerts_use_another_sqlite_connection(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'alerts.db').as_posix()}",
                                 connect_args={"timeout": 0.1})
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        alerts = notifier_module.Notifier()
        monkeypatch.setattr(alerts, "_toast", AsyncMock())
        monkeypatch.setattr(notifier_module, "SessionLocal", sessions)
        monkeypatch.setattr(recon_mod, "SessionLocal", sessions)
        monkeypatch.setattr(recon_mod, "notifier", alerts)
        remote = [{"symbol": "BTC_USDT", "side": "LONG", "quantity": "2", "entry_price": "100"}]
        monkeypatch.setattr(gate_client, "get_positions", AsyncMock(return_value=remote))
        monkeypatch.setattr(gate_client, "list_open_orders", AsyncMock(return_value=[]))
        rearm = AsyncMock(return_value={"ok": True, "id": "rearmed"})
        monkeypatch.setattr(gate_client, "place_price_order", rearm)
        async with sessions() as session:
            session.add(SystemSetting(execution_mode="TESTNET", mock_market=False))
            session.add(TradeOrder(client_order_id="t-gat-test", symbol="BTC_USDT", side="BUY",
                                   quantity=2, stop_loss=98, status="FILLED", exec_channel="GATE_API",
                                   execution_mode="TESTNET"))
            await session.commit()
        await asyncio.gather(recon_mod.reconciler.run(trigger="EVENT"), recon_mod.reconciler.run())
        rearm.assert_awaited_once()
        async with sessions() as check:
            assert (await check.scalars(select(Position.protection_order_id))).one() == "rearmed"
            assert set(await check.scalars(select(Alert.event_key))) == {"MISSING_STOP", "ORPHAN_ADOPTED"}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_happy_path_places_order_position_and_local_stop():
    async with orch_env() as (session, _settings, Session):
        st = await _add_strategy(session)
        await orch.trading_orchestrator._handle_event(_signal_event(st.id))
        async with Session() as chk:
            snap = await _snapshot(chk)
            fill = (await chk.scalars(select(TradeFill))).one()
            assert fill.exchange_fill_id.startswith("fill-")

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
async def test_ai_receives_stop_limits_but_cannot_override_risk_guard():
    async with orch_env() as (session, settings, Session):
        settings.openai_api_key_enc = "test-only"
        strategy = await _add_strategy(session, enable_ai_filter=True)
        event = _signal_event(strategy.id, signal="SHORT")
        event.snapshot["indicators"]["atr"] = 4
        with patch("openai.AsyncOpenAI") as client:
            create = AsyncMock()
            client.return_value.chat.completions.create = create
            create.return_value.choices = [client.return_value]
            client.return_value.message.content = AgentDecisionSchema(
                approve=True, confidence=0.8, adjusted_sl_atr=2, adjusted_tp_atr=3, reasoning="test"
            ).model_dump_json()
            create.return_value.usage = None
            await orch.trading_orchestrator._handle_event(event)
            payload = json.loads(create.await_args.kwargs["messages"][1]["content"])
            assert payload["stop_constraints"]["adjusted_sl_atr_range"] == [1.0, 1.25]
        async with Session() as check:
            audit = (await check.scalars(select(AuditLog))).one()
            assert audit.ai_approved and audit.risk_reason == "STOP_INVALID"
            assert await check.scalar(select(OrderIntent)) is None


@pytest.mark.asyncio
async def test_stop_rejection_records_trigger_and_distance():
    async with orch_env() as (session, settings, Session):
        strategy = await _add_strategy(session)
        event = _signal_event(strategy.id, signal="SHORT")
        event.snapshot["indicators"]["atr"] = 4
        await orch.trading_orchestrator._handle_event(event)
        async with Session() as check:
            audit = (await check.scalars(select(AuditLog))).one()
            assert audit.risk_reason == "STOP_INVALID"
            details = audit.indicators_snapshot["stop_check"]
            assert Decimal(details["entry_price"]) == 100
            assert Decimal(details["stop_loss"]) == 106
            assert details["sl_atr_mult"] == 1.5
            assert Decimal(details["stop_distance_pct"]) == Decimal("0.06")
            assert Decimal(details["max_stop_distance_pct"]) == settings.max_stop_distance_pct
            assert await check.scalar(select(OrderIntent)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["LONG", "SHORT"])
@pytest.mark.parametrize("reason", ["STOP_LOSS_LOCAL", "TAKE_PROFIT_LOCAL"])
async def test_local_protection_closes_filled_entry_once(side, reason):
    async with orch_env() as (session, _settings, Session):
        strategy = await _add_strategy(session)
        await orch.trading_orchestrator._handle_event(_signal_event(strategy.id, signal=side))
        stop, = bus.hard_stops.values()
        trigger = stop.stop_price if reason == "STOP_LOSS_LOCAL" else stop.take_profit
        bus.set_price(strategy.symbol, trigger)
        monitor = StopMonitor()
        assert monitor.scan_once() == 1
        assert monitor.scan_once() == 0
        await orch.trading_orchestrator._handle_event(bus.event_queue.get_nowait())
        async with Session() as check:
            position = (await check.scalars(select(Position))).one()
            assert (position.status, position.close_reason) == ("CLOSED", reason)
            assert position.realized_pnl > 0 if reason == "TAKE_PROFIT_LOCAL" else position.realized_pnl < 0
            snapshot = await _snapshot(check)
            assert [order[0] for order in snapshot.orders] == ["FILLED", "FILLED"]
            assert not snapshot.hard_stop_details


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
