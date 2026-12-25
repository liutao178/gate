"""P0 gap fixes (Functional-Spec G-01 .. G-08).

  G-01 realised PnL is booked (TradeOrder/Position/Strategy/equity) -> daily-loss & loss-streak guards work
  G-02 exchange-side SL/TP/liquidation is recognised by the Reconciler (no drift, no strategy pause)
  G-03 local take-profit in StopMonitor; reverse-signal exit is opt-in (live == backtest)
  G-04 residual conditional orders are cancelled when a position closes
  G-05 filled-late / ack-only entry orders are adopted as Positions
  G-06 private-WS order/trade ingestion
  G-07 kill switch cancels entry orders on the exchange
  G-08 total-notional / open-orders / drawdown / unrealised-loss / loss-streak / margin / funding-cost rules

Runs under pytest or as a script: `python -m tests.unit.test_p0_fixes`.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core import fill_ingest
from app.core import kill_switch as ks
from app.core import reconciler as recon_mod
from app.core.clock import utcnow
from app.core.gate_client import gate_client
from app.core.pnl import compute_pnl, trading_day_start_utc
from app.core.position_closer import close_position_market, finalize_close
from app.core.risk_guard import risk_guard
from app.core.shared_bus import HardStop, bus
from app.core.stop_monitor import StopMonitor
from app.models import (
    Base,
    OrderIntent,
    Position,
    PositionStop,
    Strategy,
    SystemSetting,
    TradeFill,
    TradeOrder,
)


# ------------------------------------------------------------------ harness
@contextlib.contextmanager
def capture_notifier():
    from app.core.notifier import notifier

    emitted: list[dict[str, Any]] = []
    orig = notifier.emit

    async def fake(**kw: Any) -> None:
        emitted.append(kw)

    notifier.emit = fake  # type: ignore[method-assign]
    try:
        yield emitted
    finally:
        notifier.emit = orig  # type: ignore[method-assign]


@contextlib.asynccontextmanager
async def env(**setting_kw: Any):
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    bus.hard_stops.clear()
    bus.latest_marks.clear()
    bus.latest_prices.clear()
    bus.margin_state = "OK"
    bus.liq_level, bus.liq_min_room = "NORMAL", None
    bus.reconcile_ok = True
    bus.open_blocked_stale_market = False
    bus.ai_circuit_open = False
    bus.ai_budget_exhausted = False
    kw = {"execution_mode": "DRY_RUN", "mock_market": True}
    kw.update(setting_kw)
    async with Session() as s:
        settings = SystemSetting(**kw)
        s.add(settings)
        await s.commit()
        try:
            with patch.object(recon_mod, "SessionLocal", Session), patch.object(
                fill_ingest, "SessionLocal", Session
            ), patch.object(
                gate_client, "get_market_meta", _fake_meta
            ):
                yield s, settings, Session
        finally:
            bus.hard_stops.clear()
            bus.latest_marks.clear()
            bus.latest_prices.clear()
            bus.margin_state = "OK"
            while not bus.event_queue.empty():
                bus.event_queue.get_nowait()
            await engine.dispose()


async def _fake_meta(symbol: str, settings: Any = None) -> dict[str, Any]:
    return {"symbol": symbol, "contract_multiplier": "1", "position_mode": "single"}


def _strategy() -> Strategy:
    return Strategy(name="t", strategy_type="EMA_PULLBACK", symbol="BTC_USDT", status="RUNNING")


def _long(strategy_id: int | None = None, **kw: Any) -> Position:
    base = dict(
        strategy_id=strategy_id,
        symbol="BTC_USDT",
        side="LONG",
        quantity=Decimal("2"),
        entry_price=Decimal("100"),
        stop_loss_price=Decimal("95"),
        take_profit_price=Decimal("110"),
        stop_trigger_price_type="MARK",
        status="OPEN",
        execution_mode="DRY_RUN",
    )
    base.update(kw)
    return Position(**base)


_OPEN_KW = dict(
    symbol="ETH_USDT",
    side="LONG",
    entry_price=Decimal("100"),
    stop_loss=Decimal("98"),
    market_type="futures",
    position_mode="single",
    target_leverage=Decimal("2"),
    risk_per_trade_pct=Decimal("0.001"),
    contract_multiplier=Decimal("1"),
    qty_step=Decimal("1"),
    min_qty=Decimal("1"),
    mark_price=Decimal("100"),
)


async def _evaluate(s: Any, settings: Any, cid: str = "t-new-1", **over: Any):
    kw = dict(_OPEN_KW)
    kw.update(over)
    return await risk_guard.evaluate_open(s, settings, client_order_id=cid, **kw)


# ------------------------------------------------------------------ pure helpers
async def _pnl_math() -> None:
    assert compute_pnl("LONG", Decimal("100"), Decimal("110"), Decimal("2")) == Decimal("20")
    assert compute_pnl("SHORT", Decimal("100"), Decimal("110"), Decimal("2")) == Decimal("-20")
    assert compute_pnl("LONG", Decimal("100"), Decimal("110"), Decimal("2"), Decimal("0.01")) == Decimal("0.2")
    assert compute_pnl("LONG", Decimal("100"), Decimal("110"), Decimal("2"), fee=Decimal("1")) == Decimal("19")


async def _trading_day_boundary_uses_timezone() -> None:
    # 2026-12-06 20:00 UTC == 2026-12-07 04:00 Asia/Shanghai -> that local day started 2026-12-06 16:00 UTC
    start = trading_day_start_utc("Asia/Shanghai", datetime(2026, 12, 6, 20, 0, 0))
    assert start == datetime(2026, 12, 6, 16, 0, 0), start
    assert trading_day_start_utc("UTC", datetime(2026, 12, 6, 20, 0, 0)) == datetime(2026, 12, 6, 0, 0, 0)


# ------------------------------------------------------------------ G-01 / G-04
async def _finalize_books_pnl_equity_strategy() -> None:
    async with env(account_equity_usdt=Decimal("10000")) as (s, settings, _):
        st = _strategy()
        s.add(st)
        await s.flush()
        pos = _long(st.id)
        s.add(pos)
        await s.flush()
        s.add(PositionStop(position_id=pos.id, symbol="BTC_USDT", side="LONG", stop_price=Decimal("95"),
                           qty=Decimal("2"), version=1, status="ACTIVE"))
        bus.hard_stops[pos.id] = HardStop(position_id=pos.id, symbol="BTC_USDT", side="LONG",
                                          stop_price=Decimal("95"))
        pnl = await finalize_close(s, settings, pos, exit_price=Decimal("110"), reason="TEST", channel="LOCAL_TP")
        await s.commit()

        assert pnl == Decimal("20")
        assert pos.status == "CLOSED" and pos.exit_price == Decimal("110") and pos.close_reason == "TEST"
        assert Decimal(pos.realized_pnl) == Decimal("20")
        assert Decimal(st.realized_pnl) == Decimal("20") and st.win_trades == 1
        assert Decimal(settings.account_equity_usdt) == Decimal("10020")
        assert Decimal(settings.equity_peak_usdt) == Decimal("10020")
        assert pos.id not in bus.hard_stops
        order = await s.scalar(select(TradeOrder))
        assert Decimal(order.realized_pnl) == Decimal("20") and order.status == "FILLED"
        stop = await s.scalar(select(PositionStop))
        assert stop.status == "CLOSED"


async def _finalize_cancels_residual_conditional_orders() -> None:
    cancelled: list[str] = []

    async def fake_cancel(_settings: Any, oid: str) -> dict[str, Any]:
        cancelled.append(oid)
        return {"ok": True}

    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, _):
        pos = _long(protection_order_id="111", take_profit_order_id="222")
        s.add(pos)
        await s.flush()
        with patch.object(gate_client, "cancel_price_order", fake_cancel):
            await finalize_close(s, settings, pos, exit_price=Decimal("96"), reason="T", channel="LOCAL_STOP")
        assert sorted(cancelled) == ["111", "222"], cancelled

        cancelled.clear()
        pos2 = _long(protection_order_id="333", take_profit_order_id="444")
        s.add(pos2)
        await s.flush()
        with patch.object(gate_client, "cancel_price_order", fake_cancel):
            await finalize_close(s, settings, pos2, exit_price=Decimal("110"), reason="T",
                                 channel="EXCHANGE_PROTECTION", skip_cancel_ids=["444"])
        assert cancelled == ["333"], cancelled  # the leg that already fired is not cancelled


async def _close_market_failure_and_success() -> None:
    async with env() as (s, settings, _):
        pos = _long()
        s.add(pos)
        await s.flush()

        async def fail(*a: Any, **k: Any) -> dict[str, Any]:
            return {"ok": False, "message": "boom", "error_code": "X"}

        with patch.object(gate_client, "close_position", fail):
            res = await close_position_market(s, settings, pos, reason="T", channel="MANUAL_CLOSE")
        assert not res["ok"] and pos.status == "RECONCILIATION_REQUIRED"
        intent = await s.scalar(select(OrderIntent))
        assert intent.status == "FAILED"

        pos.status = "OPEN"

        async def ok(*a: Any, **k: Any) -> dict[str, Any]:
            return {"ok": True, "status": "FILLED", "exchange_order_id": "e1"}

        with patch.object(gate_client, "close_position", ok):
            res = await close_position_market(
                s, settings, pos, reason="T", channel="MANUAL_CLOSE", exit_hint=Decimal("90")
            )
        assert res["ok"] and pos.status == "CLOSED"
        assert res["pnl"] == Decimal("-20") and pos.exit_price == Decimal("90")


async def _daily_loss_limit_now_sees_realised_losses() -> None:
    async with env(account_equity_usdt=Decimal("10000")) as (s, settings, _):
        before = await _evaluate(s, settings, "t-a")
        assert before.approved, before
        pos = _long()  # BTC loss; ETH evaluated so symbol cooldown doesn't mask the check
        s.add(pos)
        await s.flush()
        await finalize_close(s, settings, pos, exit_price=Decimal("-100"), reason="T", channel="LOCAL_STOP")
        await s.commit()  # pnl = (-100-100)*2 = -400 <= legacy daily_max_loss_usdt(300)
        after = await _evaluate(s, settings, "t-b")
        assert not after.approved and after.reason == "DAILY_LOSS_LIMIT", after


async def _global_consecutive_losses_pause() -> None:
    async with env() as (s, settings, _):
        for i in range(5):
            s.add(TradeOrder(client_order_id=f"t-l{i}", symbol="BTC_USDT", side="SELL", status="FILLED",
                             realized_pnl=Decimal("-1"), finished_at=utcnow(),
                             created_at=utcnow() - timedelta(hours=1, minutes=i)))
        await s.commit()
        res = await _evaluate(s, settings)
        assert not res.approved and res.reason == "COOLDOWN", res
        assert res.details and res.details.get("global_consecutive_losses") == 5


# ------------------------------------------------------------------ G-08 rules
async def _drawdown_limit() -> None:
    async with env(account_equity_usdt=Decimal("8000"), equity_peak_usdt=Decimal("10000")) as (s, settings, _):
        res = await _evaluate(s, settings)
        assert not res.approved and res.reason == "DRAWDOWN_LIMIT", res
        settings.equity_peak_usdt = Decimal("8000")  # what POST /reset-drawdown does
        assert (await _evaluate(s, settings, "t-c")).approved


async def _unrealised_loss_limit() -> None:
    async with env(account_equity_usdt=Decimal("100000")) as (s, settings, _):
        s.add(_long(quantity=Decimal("100")))  # entry 100
        await s.commit()
        bus.latest_marks["BTC_USDT"] = Decimal("97")  # -300 <= -200
        res = await _evaluate(s, settings)
        assert not res.approved and res.reason == "UNREALIZED_LOSS_LIMIT", res


async def _total_notional_cap() -> None:
    async with env(account_equity_usdt=Decimal("10000")) as (s, settings, _):
        s.add(_long(quantity=Decimal("40")))  # 4000 open + 500 new <= 5000
        await s.commit()
        bus.latest_marks["BTC_USDT"] = Decimal("100")
        assert (await _evaluate(s, settings, "t-ok")).approved
        pos = (await s.scalars(select(Position))).first()
        pos.quantity = Decimal("46")  # 4600 + 500 > 5000
        await s.commit()
        res = await _evaluate(s, settings, "t-no")
        assert not res.approved and res.reason == "EXPOSURE_EXCEEDED", res
        assert res.details and "max_total_notional" in res.details


async def _position_cap_clamps_instead_of_rejecting() -> None:
    """Risk-sized notional above the per-position cap shrinks to the cap (does not reject).

    With equity 1000, risk 1% and a 2% stop the risk formula asks for 5 x 100 = 500 USDT, while
    max_position_notional_pct=0.25 allows 250. The old code returned EXPOSURE_EXCEEDED, making the
    cap a minimum-size requirement; on 2026-12-15 TESTNET that rejected every signal for an hour.
    """
    async with env(account_equity_usdt=Decimal("1000"), max_position_notional_pct=Decimal("0.25")) as (
        s,
        settings,
        _,
    ):
        res = await _evaluate(s, settings, "t-clamp", risk_per_trade_pct=Decimal("0.01"))

        assert res.approved, res
        assert res.quantity == Decimal("2"), res.quantity  # floor(250 / 100)
        assert res.details and res.details["notional"] == "200"


async def _position_cap_clamp_below_min_qty_still_rejects() -> None:
    async with env(account_equity_usdt=Decimal("1000"), max_position_notional_pct=Decimal("0.01")) as (
        s,
        settings,
        _,
    ):
        res = await _evaluate(s, settings, "t-clamp-too-small", risk_per_trade_pct=Decimal("0.01"))

        assert not res.approved and res.reason == "EXPOSURE_EXCEEDED", res
        assert res.details and res.details["clamped_qty"] == "0"


async def _position_cap_counts_existing_symbol_exposure() -> None:
    """The per-position cap must subtract what the symbol already holds.

    On 2026-12-15 two 56-contract entries (each inside the 250 USDT cap) became a 112-contract
    position = 49% of equity; the check only looked at the new order.
    """
    async with env(account_equity_usdt=Decimal("1000"), max_position_notional_pct=Decimal("0.25")) as (
        s,
        settings,
        _,
    ):
        s.add(_long(symbol="ETH_USDT", quantity=Decimal("1"), entry_price=Decimal("100")))
        await s.commit()

        res = await _evaluate(s, settings, "t-held", risk_per_trade_pct=Decimal("0.01"))

        assert res.approved, res
        assert res.quantity == Decimal("1"), res.quantity  # headroom 150 / 100
        assert res.details and res.details["notional"] == "100"


async def _position_cap_headroom_exhausted_rejects() -> None:
    async with env(account_equity_usdt=Decimal("1000"), max_position_notional_pct=Decimal("0.25")) as (
        s,
        settings,
        _,
    ):
        s.add(_long(symbol="ETH_USDT", quantity=Decimal("3"), entry_price=Decimal("100")))
        await s.commit()

        res = await _evaluate(s, settings, "t-held-full", risk_per_trade_pct=Decimal("0.01"))

        assert not res.approved and res.reason == "EXPOSURE_EXCEEDED", res
        assert res.details and Decimal(res.details["held_notional"]) == Decimal("300")


async def _fill_ingest_recovers_order_without_orders_channel() -> None:
    """Order #19 (2026-12-15): three partial fills, no final orders-channel update.

    `ingest_user_trades` now derives the order's filled quantity/status from TradeFill rows.
    """
    async with env() as (s, settings, Session):
        s.add(
            TradeOrder(
                client_order_id="t-gat-partials",
                symbol="BTC_USDT",
                side="SELL",
                status="UNKNOWN",
                quantity=Decimal("56"),
                exec_channel="GATE_API",
                exchange_order_id="4242",
            )
        )
        s.add(OrderIntent(client_order_id="t-gat-partials", symbol="BTC_USDT", side="SELL", status="ACKED"))
        await s.commit()

        for i, qty in enumerate(("13", "21", "22")):
            await fill_ingest.ingest_user_trades(
                [
                    {
                        "id": 7000 + i,
                        "order_id": 4242,
                        "contract": "BTC_USDT",
                        "size": qty,
                        "price": "44300.8",
                        "fee": "0.01",
                        "create_time_ms": int(time.time() * 1000),
                    }
                ]
            )

        async with Session() as chk:
            o = await chk.scalar(
                select(TradeOrder).where(TradeOrder.client_order_id == "t-gat-partials")
            )
            intent = await chk.scalar(
                select(OrderIntent).where(OrderIntent.client_order_id == "t-gat-partials")
            )
            assert o.filled_quantity == Decimal("56"), o.filled_quantity
            assert o.status == "FILLED", o.status
            # the column is Numeric(18, 12); compare the rounded value
            assert o.average_fill_price.quantize(Decimal("0.1")) == Decimal("44300.8")
            assert intent.status == "FILLED"


async def _fill_ingest_re_averages_position_entry_price() -> None:
    """Position #9 (2026-12-15): #18 @44259.8 then #19 @44300.8 -> weighted 44280.3."""
    async with env() as (s, settings, Session):
        s.add(
            _long(
                symbol="BTC_USDT",
                side="SHORT",
                quantity=Decimal("56"),
                entry_price=Decimal("44259.8"),
                opened_at=utcnow() - timedelta(minutes=30),
                execution_mode="DRY_RUN",
            )
        )
        s.add(
            TradeOrder(
                client_order_id="t-gat-first",
                symbol="BTC_USDT",
                side="SELL",
                status="FILLED",
                quantity=Decimal("56"),
                exec_channel="GATE_API",
                exchange_order_id="A1",
                execution_mode="DRY_RUN",
            )
        )
        await s.commit()
        await fill_ingest.ingest_user_trades(
            [
                {
                    "id": 9101,
                    "order_id": "A1",
                    "contract": "BTC_USDT",
                    "size": "56",
                    "price": "44259.8",
                    "fee": "0.01",
                    "create_time_ms": int(time.time() * 1000),
                }
            ]
        )
        s.add(
            TradeOrder(
                client_order_id="t-gat-second",
                symbol="BTC_USDT",
                side="SELL",
                status="UNKNOWN",
                quantity=Decimal("56"),
                exec_channel="GATE_API",
                exchange_order_id="B1",
                execution_mode="DRY_RUN",
            )
        )
        await s.commit()
        for i, qty in enumerate(("13", "21", "22")):
            await fill_ingest.ingest_user_trades(
                [
                    {
                        "id": 9200 + i,
                        "order_id": "B1",
                        "contract": "BTC_USDT",
                        "size": qty,
                        "price": "44300.8",
                        "fee": "0.01",
                        "create_time_ms": int(time.time() * 1000),
                    }
                ]
            )

        async with Session() as chk:
            pos = await chk.scalar(select(Position).where(Position.symbol == "BTC_USDT"))
            assert pos.entry_price.quantize(Decimal("0.1")) == Decimal("44280.3"), pos.entry_price


async def _max_open_orders() -> None:
    async with env(max_open_orders=2) as (s, settings, _):
        for i in range(2):
            s.add(TradeOrder(client_order_id=f"t-o{i}", symbol="BTC_USDT", side="BUY", status="ACKNOWLEDGED",
                             created_at=utcnow() - timedelta(hours=2)))
        await s.commit()
        res = await _evaluate(s, settings)
        assert not res.approved and res.reason == "EXPOSURE_EXCEEDED" and res.details["max_open_orders"] == 2


async def _margin_state_blocks_opens() -> None:
    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, _):
        bus.margin_state = "REDUCE"
        res = await _evaluate(s, settings)
        assert not res.approved and res.reason == "MARGIN_LIMIT", res
        bus.margin_state = "OK"
        assert (await _evaluate(s, settings, "t-m2")).approved


async def _liq_level_blocks_opens() -> None:
    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, _):
        for level in ("WARN", "CRITICAL", "FLATTEN"):
            bus.liq_level = level
            res = await _evaluate(s, settings, f"t-lq-{level}")
            assert not res.approved and res.reason == "LIQ_LIMIT", (level, res)
        for level in ("NORMAL", "WATCH"):
            bus.liq_level = level
            assert (await _evaluate(s, settings, f"t-lq-{level}")).approved
        bus.liq_level = "NORMAL"


async def _open_checks_projected_liq_distance() -> None:
    # entry 100, stop 2% (default settings: min_liq 8%, stop/liq ratio 0.5, assumed r 0.5%)
    async with env(max_leverage=Decimal("50"), liq_auto_lower_leverage=False) as (s, settings, _):
        # 5x long: liq = 100*0.8/0.995 = 80.40 -> room 19.6% -> fine
        assert (await _evaluate(s, settings, "t-ol-1", target_leverage=Decimal("5"))).approved
        # 20x long: room ~4.5% < 8% -> too close
        res = await _evaluate(s, settings, "t-ol-2", target_leverage=Decimal("20"))
        assert not res.approved and res.reason == "LIQ_TOO_CLOSE", res
        assert Decimal(res.details["projected_room"]) < Decimal("0.08")
        # short side is checked with its own formula
        res = await _evaluate(s, settings, "t-ol-3", side="SHORT", stop_loss=Decimal("102"),
                              target_leverage=Decimal("20"))
        assert not res.approved and res.reason == "LIQ_TOO_CLOSE", res
        assert (await _evaluate(s, settings, "t-ol-4", side="SHORT", stop_loss=Decimal("102"),
                                target_leverage=Decimal("5"))).approved
        # 10x: room 9.55% passes rule 19; a 5% stop is beyond 0.5 * room -> rule 20
        res = await _evaluate(s, settings, "t-ol-5", target_leverage=Decimal("10"), stop_loss=Decimal("95"))
        assert not res.approved and res.reason == "STOP_BEYOND_LIQ", res
        assert (await _evaluate(s, settings, "t-ol-6", target_leverage=Decimal("10"),
                                stop_loss=Decimal("96"))).approved
        # 1x long cannot be liquidated
        assert (await _evaluate(s, settings, "t-ol-7", target_leverage=Decimal("1"))).approved
        # auto-lower leverage (default on): 20x long, 2% stop -> need 8% -> cap 11.8x -> 11x
        settings.liq_auto_lower_leverage = True
        res = await _evaluate(s, settings, "t-ol-9", target_leverage=Decimal("20"))
        assert res.approved and res.leverage == Decimal("11"), res
        assert res.details["leverage_lowered_to"] == "11" and res.details["leverage_requested"] == "20"
        # 10x with a 5% stop: need = 0.05 / 0.5 = 10% -> cap 9.57x -> 9x ; and the lowered room really meets `need`
        res = await _evaluate(s, settings, "t-ol-10", target_leverage=Decimal("10"), stop_loss=Decimal("95"))
        assert res.approved and res.leverage == Decimal("9"), res
        # short side
        res = await _evaluate(s, settings, "t-ol-11", side="SHORT", stop_loss=Decimal("102"),
                              target_leverage=Decimal("20"))
        assert res.approved and res.leverage == Decimal("11"), res
        # nothing to lower: an acceptable request keeps its leverage (leverage stays None)
        res = await _evaluate(s, settings, "t-ol-12", target_leverage=Decimal("5"))
        assert res.approved and res.leverage is None, res
        # min_liq_distance_pct = 0 switches both rules off
        settings.min_liq_distance_pct = Decimal("0")
        assert (await _evaluate(s, settings, "t-ol-8", target_leverage=Decimal("20"))).approved


async def _liq_monitor_failure_is_loud_and_fails_safe() -> None:
    from app.core import liq_guard
    from app.core import trading_orchestrator as orch

    boom_calls = {"n": 0}

    async def boom(_s: Any, _settings: Any, acct: Any = None) -> dict:
        boom_calls["n"] += 1
        raise RuntimeError("gate 500")

    async def fine(_s: Any, _settings: Any, acct: Any = None) -> dict:
        bus.liq_level, bus.liq_min_room = "NORMAL", None
        return {"level": "NORMAL", "min_room": None, "action": None}

    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, Session):
        o = orch.TradingOrchestrator()
        with patch.object(orch, "SessionLocal", Session), patch.object(gate_client, "status", "VERIFIED"), \
                capture_notifier() as emitted:
            with patch.object(liq_guard, "evaluate", boom):
                for _ in range(2):
                    await o._liq_tick()
                assert not [e for e in emitted if e["event_key"] == "MARGIN_MONITOR_ERROR"]  # 2 < 3 failures
                assert bus.liq_level == "NORMAL"
                await o._liq_tick()
            alerts = [e for e in emitted if e["event_key"] == "MARGIN_MONITOR_ERROR"]
            assert len(alerts) == 1 and alerts[0]["level"] == "P0", emitted
            assert bus.liq_level == "WARN"  # blind monitor => no new opens
            res = await _evaluate(s, settings, "t-mon-1")
            assert not res.approved and res.reason == "LIQ_LIMIT", res
            with patch.object(liq_guard, "evaluate", fine):
                await o._liq_tick()
            assert o._liq_fail == 0 and bus.liq_level == "NORMAL"
    bus.liq_level, bus.liq_min_room = "NORMAL", None


async def _profile_budget_and_locks() -> None:
    from fastapi import HTTPException

    from app.api.settings import put_settings
    from app.core.risk_profiles import entry_budget
    from app.schemas import SettingsUpdate

    async with env() as (session, settings, _):
        assert settings.risk_profile == "CUSTOM"
        response = await put_settings(SettingsUpdate(risk_profile="BALANCED"), session)
        assert response.data["risk_profile"] == "BALANCED"
        assert settings.daily_loss_limit_pct == Decimal("0.02") and settings.max_leverage == 3
        sized = await _evaluate(session, settings, risk_per_trade_pct=Decimal("0.01"))
        assert sized.approved and sized.quantity == 12
        smaller = await _evaluate(session, settings)
        assert smaller.approved and smaller.quantity == 5
        position = _long(quantity=Decimal("9"))
        session.add(position)
        await session.commit()
        limited = await _evaluate(session, settings)
        assert limited.approved and limited.quantity == 2
        position.stop_loss_price = None
        await session.commit()
        assert not (await _evaluate(session, settings)).approved
        position.stop_loss_price = Decimal("95")
        session.add(OrderIntent(client_order_id="own", symbol="ETH_USDT", side="LONG"))
        await session.commit()
        assert await entry_budget(session, settings, Decimal("20")) == 0
        assert await entry_budget(session, settings, Decimal("20"), "own") == 5
        for changes in (dict(max_leverage=5), dict(margin_auto_reduce=False), dict(min_liq_distance_pct=0),
                        dict(liq_auto_lower_leverage=False), dict(protective_order_priority=False)):
            try:
                await put_settings(SettingsUpdate(**changes), session)
            except HTTPException as error:
                assert error.status_code == 400
            else:
                raise AssertionError(changes)


async def _liq_settings_validate_ordering() -> None:
    from fastapi import HTTPException

    from app.api.settings import put_settings
    from app.schemas import SettingsUpdate

    async with env() as (s, settings, _Session):
        async def put(**kw: Any) -> str | None:
            try:
                await put_settings(SettingsUpdate(**kw), s)
            except HTTPException as exc:
                return str(exc.detail)
            return None

        assert await put(liq_warn_distance_pct=Decimal("0.2")) is not None  # warn > watch
        assert await put(liq_flatten_distance_pct=Decimal("0.04")) is not None  # flatten > critical
        assert await put(liq_target_distance_pct=Decimal("0.05")) is not None  # target == warn
        assert await put(liq_target_distance_pct=Decimal("0.07")) is None
        await s.refresh(settings)
        assert settings.liq_target_distance_pct == Decimal("0.07")
        assert await put(
            liq_watch_distance_pct=Decimal("0.12"), liq_warn_distance_pct=Decimal("0.06")
        ) is None


def _liq_rows(mark: str, liq: str | None, *, contracts: str = "5150") -> list[dict[str, Any]]:
    """One cross BTC long as returned by gate_client.get_positions (numbers from the 2026-12-07 Testnet run)."""
    raw: dict[str, Any] = {
        "mark_price": mark, "maintenance_margin": "117.099052", "unrealised_pnl": "-5.65344",
    }
    if liq is not None:
        raw["liq_price"] = liq
    return [{"symbol": "BTC_USDT", "side": "LONG", "quantity": contracts, "entry_price": "47879.777553398058",
             "pos_margin_mode": "cross", "raw": raw}]


async def _liq_guard_levels_and_actions() -> None:
    from app.core import liq_guard

    closes: list[dict] = []
    state: dict[str, Any] = {"rows": []}

    async def get_positions(_s: Any) -> list[dict[str, Any]]:
        return state["rows"]

    async def get_account(_s: Any) -> dict[str, Decimal]:
        return {"total": Decimal("841.086119720101"), "equity": Decimal("835.4326")}

    async def meta(symbol: str, settings: Any = None) -> dict[str, Any]:
        return {"contract_multiplier": "0.0001", "qty_step": "1", "min_qty": "1"}

    async def fake_close(_s: Any, **kw: Any) -> dict[str, Any]:
        closes.append(kw)
        return {"ok": True, "status": "FILLED", "exchange_order_id": "lq1", "average_fill_price": "47800"}

    async def cancel(_s: Any, oid: str) -> dict[str, Any]:
        return {"ok": True}

    def patches():
        return (
            patch.object(gate_client, "get_positions", get_positions),
            patch.object(gate_client, "get_account", get_account),
            patch.object(gate_client, "get_market_meta", meta),
            patch.object(gate_client, "close_position", fake_close),
            patch.object(gate_client, "cancel_price_order", cancel),
        )

    async def run(settings: Any, s: Any, *, reset_cooldown: bool = True) -> dict[str, Any]:
        if reset_cooldown:
            liq_guard._last_action_ts = 0.0
        p1, p2, p3, p4, p5 = patches()
        with p1, p2, p3, p4, p5:
            return await liq_guard.evaluate(s, settings)

    # --- DRY_RUN never touches the exchange ---
    async with env() as (s, settings, _):
        assert (await liq_guard.evaluate(s, settings))["level"] == "NORMAL" and bus.liq_level == "NORMAL"

    # --- liq_price == 0 is FAR (not unknown); missing liq_price is UNKNOWN => WARN + alert, never an action ---
    async with env(execution_mode="TESTNET", mock_market=False, margin_auto_reduce=True) as (s, settings, _):
        state["rows"] = _liq_rows("47868.8", "0")
        with capture_notifier() as emitted:
            res = await run(settings, s)
        assert res["level"] == "NORMAL" and res["min_room"] is None and not emitted
        state["rows"] = _liq_rows("47868.8", None)
        with capture_notifier() as emitted:
            res = await run(settings, s)
        assert res["level"] == "WARN" and res["action"] is None and not closes
        assert [e for e in emitted if e["event_key"] == "LIQ_PRICE_UNKNOWN"]

    # --- WATCH / WARN levels: no action, WARN blocks opens ---
    async with env(execution_mode="TESTNET", mock_market=False, margin_auto_reduce=True) as (s, settings, _):
        state["rows"] = _liq_rows("47868.8", str(Decimal("47868.8") * Decimal("0.92")))  # room 8%
        assert (await run(settings, s))["level"] == "WATCH" and bus.liq_level == "WATCH"
        state["rows"] = _liq_rows("47868.8", str(Decimal("47868.8") * Decimal("0.955")))  # room 4.5%
        res = await run(settings, s)
        assert res["level"] == "WARN" and res["action"] is None and not closes and bus.liq_level == "WARN"

    # --- CRITICAL, auto-reduce OFF: alert with a plan, no order ---
    async with env(execution_mode="TESTNET", mock_market=False, margin_auto_reduce=False,
                   liq_target_distance_pct=Decimal("0.05")) as (s, settings, _):
        s.add(_long(quantity=Decimal("5150"), symbol="BTC_USDT", contract_multiplier=Decimal("0.0001")))
        await s.commit()
        state["rows"] = _liq_rows("47868.8", "46467.33")  # room 2.928%
        with capture_notifier() as emitted:
            res = await run(settings, s)
        assert res["level"] == "CRITICAL" and res["action"] is None and not closes
        pend = [e for e in emitted if e["event_key"] == "LIQ_ACTION_PENDING"]
        assert pend and pend[0]["payload"]["cut"] == "1949" and pend[0]["payload"]["full"] is False

    # --- CRITICAL, auto-reduce ON: cross position cut to Q_max(5%) = 3201 contracts (Testnet: reduce 1949) ---
    async with env(execution_mode="TESTNET", mock_market=False, margin_auto_reduce=True,
                   liq_target_distance_pct=Decimal("0.05")) as (s, settings, _):
        pos = _long(quantity=Decimal("5150"), symbol="BTC_USDT", contract_multiplier=Decimal("0.0001"))
        s.add(pos)
        await s.commit()
        state["rows"] = _liq_rows("47868.8", "46467.33")
        with capture_notifier() as emitted:
            res = await run(settings, s)
            again = await run(settings, s, reset_cooldown=False)  # inside the cooldown
        assert res["action"] == "LIQ_CRITICAL" and res["ok"], res
        snap = bus.liq_positions["BTC_USDT:LONG"]
        assert snap["level"] == "CRITICAL" and snap["mode"] == "cross" and 2.8 < snap["room_pct"] < 3.0, snap
        assert closes[-1]["quantity"] == Decimal("1949") and closes[-1]["symbol"] == "BTC_USDT"
        assert pos.quantity == Decimal("3201") and pos.status == "OPEN"
        assert again["action"] == "COOLDOWN"
        assert [e for e in emitted if e["event_key"] == "MARGIN_AUTO_REDUCE" and e["level"] == "P0"]

    # --- FLATTEN: full close ---
    async with env(execution_mode="TESTNET", mock_market=False, margin_auto_reduce=True) as (s, settings, _):
        pos = _long(quantity=Decimal("5150"), symbol="BTC_USDT", contract_multiplier=Decimal("0.0001"))
        s.add(pos)
        await s.commit()
        state["rows"] = _liq_rows("47868.8", str(Decimal("47868.8") * Decimal("0.99")))  # room 1%
        n = len(closes)
        res = await run(settings, s)
        assert res["level"] == "FLATTEN" and res["action"] == "LIQ_FLATTEN" and res["ok"], res
        assert closes[n]["quantity"] == Decimal("5150") and pos.status == "CLOSED"

    # --- no local OPEN position: alert, no order ---
    async with env(execution_mode="TESTNET", mock_market=False, margin_auto_reduce=True) as (s, settings, _):
        state["rows"] = _liq_rows("47868.8", "46467.33")
        n = len(closes)
        with capture_notifier() as emitted:
            res = await run(settings, s)
        # nothing on the books but the exchange position is in danger: cut it directly on the exchange
        assert res["action"] == "EXCHANGE_DIRECT" and res["ok"] and len(closes) == n + 1, res
        assert closes[n]["quantity"] == Decimal(res["plan"]["cut"]) and closes[n]["symbol"] == "BTC_USDT"
        assert closes[n]["client_order_id"].startswith("t-lqx-")
        direct = [e for e in emitted if e["event_key"] == "MARGIN_AUTO_REDUCE"]
        assert direct and "直接在交易所" in direct[0]["title"], emitted

    # --- local record smaller than the exchange position: alert the drift, never over-book the reduce ---
    async with env(execution_mode="TESTNET", mock_market=False, margin_auto_reduce=True,
                   liq_target_distance_pct=Decimal("0.05")) as (s, settings, _):
        pos = _long(quantity=Decimal("1500"), symbol="BTC_USDT", contract_multiplier=Decimal("0.0001"))
        s.add(pos)
        await s.commit()
        state["rows"] = _liq_rows("47868.8", "46467.33")  # exchange holds 5150, plan cut 1949 > local 1500
        n = len(closes)
        with capture_notifier() as emitted:
            res = await run(settings, s)
        assert [e for e in emitted if e["event_key"] == "LIQ_LOCAL_DRIFT"], emitted
        assert res["action"] == "LIQ_FLATTEN" and res["plan"]["full"] is True, res
        assert closes[n]["quantity"] == Decimal("1500") and pos.status == "CLOSED"
        # the 1949 - 1500 = 449 contracts the local record does not cover are cut on the exchange directly
        assert len(closes) == n + 2 and closes[n + 1]["quantity"] == Decimal("449"), closes[n:]
        assert res["ok"]
    bus.liq_level, bus.liq_min_room = "NORMAL", None


async def _funding_cost_budget_and_stale_data() -> None:
    now = time.time()
    async with env(max_expected_funding_cost_pct_of_risk_budget=Decimal("0.01")) as (s, settings, _):
        near = await _evaluate(s, settings, "t-f1", funding_rate=Decimal("0.0008"),
                               funding_next_apply=now + 300, funding_fetched_at=now)
        assert not near.approved and near.reason == "FUNDING_TOO_HIGH" and "expected_funding_cost" in near.details
        far = await _evaluate(s, settings, "t-f2", funding_rate=Decimal("0.0008"),
                              funding_next_apply=now + 3 * 3600, funding_fetched_at=now)
        assert far.approved, far
        favourable = await _evaluate(s, settings, "t-f3", funding_rate=Decimal("-0.0008"),
                                     funding_next_apply=now + 300, funding_fetched_at=now)
        assert favourable.approved, favourable  # LONG receives negative funding
        stale = await _evaluate(s, settings, "t-f4", funding_rate=Decimal("0.0001"),
                                funding_next_apply=now + 300, funding_fetched_at=now - 100000)
        assert not stale.approved and stale.details["funding_data"] == "STALE"


# ------------------------------------------------------------------ G-03
async def _stop_monitor_local_take_profit() -> None:
    async with env() as (s, settings, _):
        mon = StopMonitor()
        bus.hard_stops[1] = HardStop(position_id=1, symbol="BTC_USDT", side="LONG",
                                     stop_price=Decimal("95"), take_profit=Decimal("110"))
        bus.set_price("BTC_USDT", Decimal("105"))
        assert mon.scan_once() == 0  # between SL and TP
        bus.set_price("BTC_USDT", Decimal("111"))
        assert mon.scan_once() == 1
        ev = bus.event_queue.get_nowait()
        assert ev.snapshot["reason"] == "TAKE_PROFIT" and ev.source == "LOCAL_TP"
        assert mon.scan_once() == 0  # one-shot

        bus.hard_stops[2] = HardStop(position_id=2, symbol="ETH_USDT", side="SHORT",
                                     stop_price=Decimal("105"), take_profit=Decimal("90"))
        bus.set_price("ETH_USDT", Decimal("89"))
        assert mon.scan_once() == 1
        assert bus.event_queue.get_nowait().snapshot["reason"] == "TAKE_PROFIT"

        bus.hard_stops[3] = HardStop(position_id=3, symbol="SOL_USDT", side="LONG", stop_price=Decimal("95"),
                                     take_profit=Decimal("110"))
        bus.set_price("SOL_USDT", Decimal("94"))
        assert mon.scan_once() == 1
        assert bus.event_queue.get_nowait().snapshot["reason"] == "STOP_LOSS"


async def _backtest_reverse_exit_is_opt_in() -> None:
    from app.backtest import engine as bt

    candles = [{"ts": 1000 + i, "open": 100, "high": 100, "low": 100, "close": 100, "volume": 1} for i in range(48)]

    def fake_eval(_type: str, _params: dict, cs: list, _mt: str) -> dict[str, Any]:
        n = len(cs) - 1
        sig = "LONG" if n == 40 else ("SHORT" if n == 41 else "NONE")
        return {"signal": sig, "indicators": {"atr": 1.0, "close": 100.0}}

    with patch.object(bt, "evaluate_strategy", fake_eval):
        default = bt._replay("X", {}, candles, "futures", 10000, 0.01, 0, 0)
        opt_in = bt._replay("X", {"exit_on_reverse_signal": True}, candles, "futures", 10000, 0.01, 0, 0)
    assert default["trade_count"] == 0, default["trade_count"]
    assert opt_in["trade_count"] == 1, opt_in["trade_count"]


# ------------------------------------------------------------------ G-02 / G-05 reconciler
def _patch_exchange(*, positions: list, price_orders: dict[str, dict], history: list | None = None,
                    cancelled: list | None = None, rearm: list | None = None):
    async def get_positions(_s: Any) -> list:
        return positions

    async def open_orders(_s: Any, symbol: Any = None) -> list:
        return []

    async def get_price_order(_s: Any, oid: str) -> Any:
        return price_orders.get(oid)

    async def get_position_close(_s: Any, symbol: str, limit: int = 20) -> list:
        return history or []

    async def cancel_price_order(_s: Any, oid: str) -> dict[str, Any]:
        if cancelled is not None:
            cancelled.append(oid)
        return {"ok": True}

    async def place_price_order(_s: Any, **kw: Any) -> dict[str, Any]:
        if rearm is not None:
            rearm.append(kw)
        return {"ok": True, "id": "rearmed-1"}

    stack = contextlib.ExitStack()
    for name, fn in (
        ("get_positions", get_positions),
        ("list_open_orders", open_orders),
        ("get_price_order", get_price_order),
        ("get_position_close", get_position_close),
        ("cancel_price_order", cancel_price_order),
        ("place_price_order", place_price_order),
    ):
        stack.enter_context(patch.object(gate_client, name, fn))
    return stack


async def _reconciler_books_exchange_take_profit() -> None:
    cancelled: list[str] = []
    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, Session):
        st = _strategy()
        s.add(st)
        await s.flush()
        pos = _long(st.id, protection_order_id="p-sl", take_profit_order_id="p-tp")
        s.add(pos)
        await s.commit()
        pid, sid = pos.id, st.id
        with capture_notifier() as emitted, _patch_exchange(
            positions=[],
            price_orders={
                "p-tp": {"status": "finished", "finish_as": "succeeded"},
                "p-sl": {"status": "open"},
            },
            cancelled=cancelled,
        ):
            result = await recon_mod.reconciler.run(trigger="PERIODIC")
        assert result["ok"] and result["drift_count"] == 0, result
        assert any(a["action"] == "CLOSED_BY_EXCHANGE" for a in result["actions"])
        async with Session() as chk:
            p = await chk.get(Position, pid)
            strategy = await chk.get(Strategy, sid)
            assert p.status == "CLOSED" and p.close_reason == "TAKE_PROFIT_EXCHANGE"
            assert Decimal(p.realized_pnl) == Decimal("20") and Decimal(p.exit_price) == Decimal("110")
            assert strategy.status == "RUNNING", "exchange SL/TP must not pause the strategy"
            assert Decimal(strategy.realized_pnl) == Decimal("20") and strategy.win_trades == strategy.total_trades == 1
        assert cancelled == ["p-sl"], cancelled
        assert not [e for e in emitted if e["event_key"] == "RECONCILE_DRIFT"]


async def _reconciler_detects_liquidation_from_history() -> None:
    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, Session):
        pos = _long(protection_order_id="p-sl")
        s.add(pos)
        await s.commit()
        pid = pos.id
        hist = [{"time": time.time() + 10, "side": "long", "pnl": "-30", "text": "liq", "short_price": "90"}]
        with capture_notifier() as emitted, _patch_exchange(
            positions=[], price_orders={"p-sl": {"status": "open"}}, history=hist
        ):
            result = await recon_mod.reconciler.run(trigger="PERIODIC")
        assert result["ok"], result
        async with Session() as chk:
            p = await chk.get(Position, pid)
            assert p.status == "CLOSED" and p.close_reason == "LIQUIDATION"
            assert Decimal(p.realized_pnl) == Decimal("-30") and Decimal(p.exit_price) == Decimal("90")
        assert any(e["event_key"] == "POSITION_LIQUIDATED" and e["level"] == "P0" for e in emitted)


async def _reconciler_does_not_double_book_a_close_we_already_booked() -> None:
    """The exchange close row echoes OUR client order id; if we have it, the fill is booked.

    Regression: on 2026-12-14 a manual close was booked as `t-man-…` and four seconds later the
    reconciler booked the same close again as `t-xc-…`, doubling realized PnL and then tripping the
    4-consecutive-loss pause.
    """
    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, Session):
        st = _strategy()
        s.add(st)
        await s.flush()
        pos = _long(st.id, protection_order_id="p-sl")
        s.add(pos)
        s.add(
            TradeOrder(
                client_order_id="t-man-alreadybooked",
                strategy_id=st.id,
                symbol="BTC_USDT",
                side="SELL",
                quantity=Decimal("2"),
                realized_pnl=Decimal("-5"),
                execution_mode="TESTNET",
                status="FILLED",
            )
        )
        await s.commit()
        pid = pos.id
        hist = [
            {
                "time": time.time() + 10,
                "side": "long",
                "pnl": "-5",
                "text": "t-man-alreadybooked",
                "short_price": "98",
            }
        ]
        cancelled = []
        with _patch_exchange(
            positions=[], price_orders={"p-sl": {"status": "open"}}, history=hist, cancelled=cancelled
        ):
            result = await recon_mod.reconciler.run(trigger="PERIODIC")

        assert result["ok"], result
        assert [a["action"] for a in result["actions"]] == ["CLOSE_ALREADY_BOOKED"]
        assert cancelled == ["p-sl"]
        async with Session() as chk:
            p = await chk.get(Position, pid)
            assert p.status == "CLOSED" and p.close_reason
            # The PnL of this close lives on the local order only — nothing was added to the
            # position and no second `t-xc-…` order was created.
            assert Decimal(str(p.realized_pnl or 0)) == Decimal("0")
            rows = (
                await chk.scalars(
                    select(TradeOrder).where(TradeOrder.symbol == "BTC_USDT")
                )
            ).all()
            assert [o.client_order_id for o in rows] == ["t-man-alreadybooked"]


async def _reconciler_unexplained_missing_position_is_still_drift() -> None:
    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, Session):
        st = _strategy()
        s.add(st)
        await s.flush()
        s.add(_long(st.id, protection_order_id="p-sl"))
        await s.commit()
        sid = st.id
        with capture_notifier(), _patch_exchange(positions=[], price_orders={"p-sl": {"status": "open"}}):
            result = await recon_mod.reconciler.run(trigger="PERIODIC")
        assert not result["ok"] and result["drift_count"] == 1
        async with Session() as chk:
            assert (await chk.get(Strategy, sid)).status == "PAUSED"


REMOTE_LONG = {
    "symbol": "BTC_USDT", "side": "LONG", "quantity": "3", "entry_price": "100", "leverage": "2",
    "position_mode": "single", "pos_margin_mode": "cross",
}


async def _reconciler_syncs_quantity_after_direct_liq_reduce() -> None:
    """liq_guard cut the exchange position directly (docs §23.14.2 F): the reconciler must just sync the quantity,
    keep the position OPEN and not pause the strategy."""
    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, Session):
        st = _strategy()
        s.add(st)
        await s.flush()
        s.add(_long(st.id, quantity=Decimal("10"), protection_order_id="p-sl"))
        await s.commit()
        sid = st.id
        remote = {**REMOTE_LONG, "quantity": "6"}
        with capture_notifier() as emitted, _patch_exchange(positions=[remote], price_orders={"p-sl": {"status": "open"}}):
            result = await recon_mod.reconciler.run(trigger="PERIODIC")
        assert any(a["action"] == "QTY_SYNC" and a["qty"] == "6" for a in result["actions"]), result
        assert not any(e["event_key"] in {"RECONCILE_DRIFT", "ORPHAN_POSITION"} for e in emitted), emitted
        async with Session() as chk:
            p = await chk.scalar(select(Position))
            assert p.status == "OPEN" and p.quantity == Decimal("6"), (p.status, p.quantity)
            assert (await chk.get(Strategy, sid)).status != "PAUSED"


async def _reconciler_adopts_late_filled_entry() -> None:
    rearm: list[dict] = []
    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, Session):
        st = _strategy()
        s.add(st)
        await s.flush()
        old = utcnow() - timedelta(minutes=5)
        s.add(TradeOrder(
            client_order_id="t-gat-late1", strategy_id=st.id, symbol="BTC_USDT", side="BUY",
            execution_mode="TESTNET",
            exec_channel="GATE_API", quantity=Decimal("3"), price=Decimal("100"),
            stop_loss=Decimal("95"), take_profit=Decimal("110"), status="ACKNOWLEDGED",
            submitted_at=old, created_at=old,
            protection_json={"stop_order_id": "s1", "tp_order_id": "t1", "contract_multiplier": "1"},
        ))
        s.add(OrderIntent(client_order_id="t-gat-late1", symbol="BTC_USDT", side="BUY", status="ACKED"))
        await s.commit()
        bus.hard_stops[hash("t-gat-late1") & 0x7FFFFFFF] = HardStop(
            position_id=hash("t-gat-late1") & 0x7FFFFFFF, symbol="BTC_USDT", side="LONG", stop_price=Decimal("95")
        )
        with capture_notifier() as emitted, _patch_exchange(
            positions=[REMOTE_LONG],
            price_orders={"s1": {"status": "open"}, "t1": {"status": "open"}},
            rearm=rearm,
        ):
            result = await recon_mod.reconciler.run(trigger="EVENT", symbol="BTC_USDT")
        assert result["ok"] and result["drift_count"] == 0, result
        assert any(a["action"] == "ORPHAN_ADOPTED" for a in result["actions"])
        assert not rearm, "protection ids from the order must be reused, not re-armed"
        async with Session() as chk:
            pos = await chk.scalar(select(Position))
            order = await chk.scalar(select(TradeOrder))
            intent = await chk.scalar(select(OrderIntent))
            assert pos.status == "OPEN" and pos.strategy_id == st.id and pos.quantity == Decimal("3")
            assert pos.protection_order_id == "s1" and pos.take_profit_order_id == "t1"
            assert pos.stop_loss_price == Decimal("95") and pos.take_profit_price == Decimal("110")
            assert order.status == "FILLED" and intent.status == "FILLED"
            hs = bus.hard_stops[pos.id]
            assert hs.take_profit == Decimal("110") and hs.stop_price == Decimal("95")
            assert (hash("t-gat-late1") & 0x7FFFFFFF) not in bus.hard_stops
        assert [e for e in emitted if e["event_key"] == "ORPHAN_ADOPTED"]

        # second run: already linked -> no duplicate adoption
        with capture_notifier(), _patch_exchange(positions=[REMOTE_LONG], price_orders={"s1": {"status": "open"}}):
            again = await recon_mod.reconciler.run(trigger="EVENT", symbol="BTC_USDT")
        assert again["ok"]
        async with Session() as chk:
            assert len((await chk.scalars(select(Position))).all()) == 1


async def _reconciler_adoption_rearms_dead_stop() -> None:
    rearm: list[dict] = []
    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, Session):
        old = utcnow() - timedelta(minutes=5)
        s.add(TradeOrder(
            client_order_id="t-gat-late2", symbol="BTC_USDT", side="BUY", exec_channel="GATE_API",
            execution_mode="TESTNET",
            quantity=Decimal("3"), price=Decimal("100"), stop_loss=Decimal("95"), status="CANCELED",
            submitted_at=old, created_at=old, protection_json={"stop_order_id": "dead"},
        ))
        await s.commit()
        with capture_notifier(), _patch_exchange(
            positions=[REMOTE_LONG], price_orders={"dead": {"status": "finished"}}, rearm=rearm
        ):
            result = await recon_mod.reconciler.run(trigger="EVENT")
        assert result["ok"], result
        assert len(rearm) == 1 and rearm[0]["trigger_price"] == Decimal("95")
        async with Session() as chk:
            assert (await chk.scalar(select(Position))).protection_order_id == "rearmed-1"


async def _reconciler_unmatched_orphan_alerts_and_optionally_flattens() -> None:
    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, Session):
        s.add(TradeOrder(
            client_order_id="t-gat-other-mode", symbol="BTC_USDT", side="BUY", execution_mode="DRY_RUN",
            quantity=Decimal("3"), price=Decimal("100"), stop_loss=Decimal("95"), status="FILLED",
        ))
        await s.commit()
        with capture_notifier() as emitted, _patch_exchange(positions=[REMOTE_LONG], price_orders={}):
            result = await recon_mod.reconciler.run(trigger="PERIODIC")
        assert not result["ok"] and result["drift_count"] == 1
        assert [e for e in emitted if e["event_key"] == "ORPHAN_POSITION" and e["level"] == "P0"]
        assert not any("auto_flatten" in a for a in result["actions"])

    closed: list[dict] = []

    async def fake_close(_s: Any, **kw: Any) -> dict[str, Any]:
        closed.append(kw)
        return {"ok": True, "exchange_order_id": "x1"}

    async with env(execution_mode="TESTNET", mock_market=False, auto_flatten_on_drift=True) as (s, settings, Session):
        with capture_notifier(), _patch_exchange(positions=[REMOTE_LONG], price_orders={}), patch.object(
            gate_client, "close_position", fake_close
        ):
            result = await recon_mod.reconciler.run(trigger="PERIODIC")
        assert closed and closed[0]["symbol"] == "BTC_USDT" and closed[0]["quantity"] == Decimal("3")
        assert result["actions"][0]["auto_flatten"] == "OK"
        async with Session() as chk:
            o = await chk.scalar(select(TradeOrder).where(TradeOrder.exec_channel == "AUTO_FLATTEN"))
            assert o is not None and o.status == "FILLED"


# ------------------------------------------------------------------ G-06 ingestion
async def _ingest_orders_and_trades() -> None:
    async with env() as (s, settings, Session):
        s.add(TradeOrder(client_order_id="t-gat-abc123", symbol="BTC_USDT", side="BUY", status="ACKNOWLEDGED",
                         quantity=Decimal("5"), exec_channel="GATE_API"))
        s.add(OrderIntent(client_order_id="t-gat-abc123", symbol="BTC_USDT", side="BUY", status="ACKED"))
        s.add(TradeOrder(client_order_id="t-fst-close1", symbol="BTC_USDT", side="SELL", status="FILLED",
                         quantity=Decimal("5"), exec_channel="LOCAL_STOP", realized_pnl=Decimal("-10"),
                         exchange_order_id="888"))
        await s.commit()

        n = await fill_ingest.ingest_orders([
            {"id": 777, "text": "t-gat-abc123", "contract": "BTC_USDT", "size": 5, "left": 2,
             "fill_price": "101", "status": "open"}
        ])
        assert n == 1
        async with Session() as chk:
            o = await chk.scalar(select(TradeOrder).where(TradeOrder.client_order_id == "t-gat-abc123"))
            assert o.status == "PARTIALLY_FILLED" and o.filled_quantity == Decimal("3")
            assert o.exchange_order_id == "777"

        await fill_ingest.ingest_orders([
            {"id": 777, "text": "t-gat-abc123", "contract": "BTC_USDT", "size": 5, "left": 0,
             "fill_price": "101", "status": "finished", "finish_as": "filled"}
        ])
        trades = [{"id": 9001, "order_id": 777, "contract": "BTC_USDT", "size": 5, "price": "101", "fee": "0.05",
                   "create_time_ms": int(time.time() * 1000)}]
        assert await fill_ingest.ingest_user_trades(trades) == 1
        assert await fill_ingest.ingest_user_trades(trades) == 0  # replay is deduped
        async with Session() as chk:
            o = await chk.scalar(select(TradeOrder).where(TradeOrder.client_order_id == "t-gat-abc123"))
            intent = await chk.scalar(select(OrderIntent).where(OrderIntent.client_order_id == "t-gat-abc123"))
            fills = (await chk.scalars(select(TradeFill))).all()
            assert o.status == "FILLED" and o.average_fill_price == Decimal("101") and o.filled_quantity == 5
            assert intent.status == "FILLED"
            assert len(fills) == 1 and Decimal(o.fee_amount) == Decimal("0.05")

        # fee on a system close order is deducted from the already-booked PnL
        await fill_ingest.ingest_user_trades([
            {"id": 9002, "order_id": 888, "contract": "BTC_USDT", "size": -5, "price": "99", "fee": "0.05"}
        ])
        async with Session() as chk:
            c = await chk.scalar(select(TradeOrder).where(TradeOrder.client_order_id == "t-fst-close1"))
            assert Decimal(c.realized_pnl) == Decimal("-10.05")

        # cancelled-without-fill
        s.add(TradeOrder(client_order_id="t-gat-cxl1", symbol="BTC_USDT", side="BUY", status="ACKNOWLEDGED",
                         quantity=Decimal("1"), exec_channel="GATE_API"))
        await s.commit()
        await fill_ingest.ingest_orders([
            {"id": 55, "text": "t-gat-cxl1", "contract": "BTC_USDT", "size": 1, "left": 1, "status": "finished",
             "finish_as": "cancelled"}
        ])
        async with Session() as chk:
            c = await chk.scalar(select(TradeOrder).where(TradeOrder.client_order_id == "t-gat-cxl1"))
            assert c.status == "CANCELED" and c.cancel_reason == "cancelled"


# ------------------------------------------------------------------ G-07 kill switch
async def _kill_switch_cancels_on_exchange() -> None:
    calls: list[str] = []

    async def fake_cancel(_s: Any, coid: str, exchange_order_id: Any = None) -> dict[str, Any]:
        calls.append(str(exchange_order_id))
        return {"ok": str(exchange_order_id) == "100"}

    async def fake_open(_s: Any, symbol: Any = None) -> list:
        return [
            {"id": 100, "text": "t-gat-a"},
            {"id": 200, "text": "t-gat-b"},
            {"id": 300, "text": "web"},
            {"id": 400, "text": "t-sl-x", "is_reduce_only": True},
        ]

    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, Session):
        for coid, eid in (("t-gat-a", "100"), ("t-gat-b", "200")):
            s.add(TradeOrder(client_order_id=coid, symbol="BTC_USDT", side="BUY", status="ACKNOWLEDGED",
                             exchange_order_id=eid, exec_channel="GATE_API"))
        await s.commit()
        with capture_notifier() as emitted, patch.object(gate_client, "cancel_order", fake_cancel), patch.object(
            gate_client, "list_open_orders", fake_open
        ):
            summary = await ks.cancel_entry_orders(s, settings)
            await s.commit()
        assert sorted(calls) == ["100", "200"], calls  # never foreign (300) nor reduce-only (400)
        assert summary["remote_canceled"] == 1 and summary["remote_failed"] == 1 and summary["foreign_skipped"] == 1
        a = await s.scalar(select(TradeOrder).where(TradeOrder.client_order_id == "t-gat-a"))
        b = await s.scalar(select(TradeOrder).where(TradeOrder.client_order_id == "t-gat-b"))
        assert a.status == "CANCELED" and a.cancel_reason == "KILL_SWITCH"
        assert b.status == "UNKNOWN", "failed exchange cancel must not be recorded as cancelled"
        assert [e for e in emitted if e["event_key"] == "KILL_SWITCH_CANCEL_FAILED" and e["level"] == "P0"]


async def _kill_switch_dry_run_and_list_failure() -> None:
    async with env() as (s, settings, _):
        s.add(TradeOrder(client_order_id="t-gat-d", symbol="BTC_USDT", side="BUY", status="SUBMITTING",
                         exec_channel="GATE_API"))
        await s.commit()
        summary = await ks.cancel_entry_orders(s, settings)
        assert summary["local_canceled"] == 1

    async def boom(_s: Any, symbol: Any = None) -> list:
        raise RuntimeError("gate down")

    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, _):
        s.add(TradeOrder(client_order_id="t-gat-e", symbol="BTC_USDT", side="BUY", status="ACKNOWLEDGED",
                         exchange_order_id="1", exec_channel="GATE_API"))
        await s.commit()
        with capture_notifier() as emitted, patch.object(gate_client, "list_open_orders", boom):
            summary = await ks.cancel_entry_orders(s, settings)
        o = await s.scalar(select(TradeOrder))
        assert summary["error"] and o.status == "ACKNOWLEDGED", "local state untouched when exchange unreachable"
        assert emitted and emitted[0]["level"] == "P0"


# ------------------------------------------------------------------ orchestrator wiring
def _event(event_type: str, symbol: str, strategy_id: int | None, snapshot: dict, source: str):
    from app.core.shared_bus import MarketEvent

    return MarketEvent(
        event_id="e-" + str(time.time()), event_type=event_type, symbol=symbol, market_type="futures",
        timeframe="15m", strategy_id=strategy_id, strategy_version=1, exchange_event_time=time.time(),
        received_at=time.time(), snapshot=snapshot, source=source,
    )


async def _orchestrator_local_tp_and_reverse_exit() -> None:
    from app.core import trading_orchestrator as orch

    async with env() as (s, settings, Session):
        st = _strategy()
        st.params_json = {"exit_on_reverse_signal": True}
        st.enable_ai_filter = False
        s.add(st)
        await s.flush()
        tp_pos = _long(st.id, symbol="BTC_USDT")
        rv_pos = _long(st.id, symbol="ETH_USDT", entry_price=Decimal("100"))
        s.add_all([tp_pos, rv_pos])
        await s.commit()
        tp_id, rv_id, sid = tp_pos.id, rv_pos.id, st.id

        with patch.object(orch, "SessionLocal", Session), capture_notifier():
            # local TP -> channel LOCAL_TP, PnL booked at the observed mark
            await orch.trading_orchestrator._handle_event(
                _event("STOP", "BTC_USDT", None,
                       {"position_id": tp_id, "reason": "TAKE_PROFIT", "mark": "111"}, "LOCAL_TP")
            )
            # reverse signal on ETH strategy position (strategy symbol is BTC -> use ETH strategy row)
            st2 = await s.get(Strategy, sid)
            st2.symbol = "ETH_USDT"
            await s.commit()
            bus.set_price("ETH_USDT", Decimal("90"))
            await orch.trading_orchestrator._handle_event(
                _event("FAST_SIGNAL", "ETH_USDT", sid,
                       {"signal": "SHORT", "indicators": {"close": 90, "atr": 1}}, "FAST_SIGNAL")
            )
        async with Session() as chk:
            p1 = await chk.get(Position, tp_id)
            p2 = await chk.get(Position, rv_id)
            assert p1.status == "CLOSED" and p1.close_reason == "TAKE_PROFIT_LOCAL"
            assert Decimal(p1.realized_pnl) == Decimal("22")
            assert p2.status == "CLOSED" and p2.close_reason == "REVERSE_SIGNAL"
            assert Decimal(p2.realized_pnl) == Decimal("-20")
            chans = {o.exec_channel for o in (await chk.scalars(select(TradeOrder))).all()}
            assert {"LOCAL_TP", "SIGNAL_EXIT"} <= chans, chans
            assert Decimal((await chk.get(Strategy, sid)).realized_pnl) == Decimal("2")


# ------------------------------------------------------------------ follow-ups: fees / funding / slippage / margin reduce
async def _pnl_includes_entry_fee_and_funding() -> None:
    async def funding(_s: Any, symbol: str, since: float) -> Decimal:
        return Decimal("-0.5")

    async def cancel(_s: Any, oid: str) -> dict[str, Any]:
        return {"ok": True}

    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, _):
        s.add(TradeOrder(client_order_id="t-gat-entry", symbol="BTC_USDT", side="BUY", status="FILLED",
                         quantity=Decimal("2"), filled_quantity=Decimal("2"), fee_amount=Decimal("0.3"),
                         exec_channel="GATE_API"))
        pos = _long(entry_order_id="t-gat-entry", opened_at=utcnow() - timedelta(hours=1))
        s.add(pos)
        await s.flush()
        with patch.object(gate_client, "get_funding_paid", funding), patch.object(
            gate_client, "cancel_price_order", cancel
        ):
            pnl = await finalize_close(s, settings, pos, exit_price=Decimal("110"), reason="T",
                                       channel="LOCAL_TP", fee=Decimal("0.2"))
        assert pnl == Decimal("20") - Decimal("0.2") - Decimal("0.3") - Decimal("0.5"), pnl

        # partial close: entry fee prorated, funding not charged until the final close
        pos2 = _long(entry_order_id="t-gat-entry", opened_at=utcnow())
        s.add(pos2)
        await s.flush()
        with patch.object(gate_client, "get_funding_paid", funding):
            pnl2 = await finalize_close(s, settings, pos2, exit_price=Decimal("110"), reason="T",
                                        channel="NEWS_INTEL", quantity=Decimal("1"), full=False)
        assert pnl2 == Decimal("10") - Decimal("0.15"), pnl2
        assert pos2.status == "OPEN"


async def _slippage_monitor_alerts_but_never_blocks() -> None:
    async def ok(*a: Any, **k: Any) -> dict[str, Any]:
        return {"ok": True, "status": "FILLED", "average_fill_price": "90"}

    async with env(max_slippage_pct=Decimal("0.01")) as (s, settings, _):
        pos = _long()
        s.add(pos)
        await s.flush()
        with capture_notifier() as emitted, patch.object(gate_client, "close_position", ok):
            res = await close_position_market(
                s, settings, pos, reason="T", channel="LOCAL_STOP", exit_hint=Decimal("95")
            )
        assert res["ok"] and pos.status == "CLOSED"  # 5.3% slip: closed anyway
        assert [e for e in emitted if e["event_key"] == "SLIPPAGE_EXCEEDED"]


async def _reduce_position_books_actual_fill() -> None:
    """reduce_position_market books what the exchange executed (E5), not what was requested."""
    from app.core.position_closer import reduce_position_market

    calls: list[dict] = []
    reply: dict[str, Any] = {}

    async def fake_close(_s: Any, **kw: Any) -> dict[str, Any]:
        calls.append(kw)
        return dict(reply)

    async def cancel(_s: Any, oid: str) -> dict[str, Any]:
        return {"ok": True}

    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, _):
        pos = _long(quantity=Decimal("10"), symbol="BTC_USDT")
        s.add(pos)
        await s.commit()
        bus.hard_stops[pos.id] = HardStop(position_id=pos.id, symbol="BTC_USDT", side="LONG",
                                          stop_price=Decimal("95"), quantity=Decimal("10"))
        with capture_notifier(), patch.object(gate_client, "close_position", fake_close), patch.object(
            gate_client, "cancel_price_order", cancel
        ):
            # 1) full fill (reply without filled_quantity => treated as the requested cut)
            reply.clear()
            reply.update({"ok": True, "status": "FILLED", "exchange_order_id": "m1"})
            r1 = await reduce_position_market(s, settings, pos, Decimal("4"), reason="T", channel="MARGIN_REDUCE")
            assert r1["ok"] and r1["filled"] == Decimal("4")
            assert pos.quantity == Decimal("6") and pos.status == "OPEN"
            assert bus.hard_stops[pos.id].quantity == Decimal("6")
            assert r1["order"].status == "FILLED" and r1["order"].filled_quantity == Decimal("4")
            assert r1["order"].realized_pnl is not None

            # 2) IOC partial fill: book only the filled part, keep the remainder OPEN, report failure
            reply.clear()
            reply.update({"ok": False, "status": "PARTIAL", "error_code": "CLOSE_PARTIAL",
                          "filled_quantity": "1", "exchange_order_id": "m2"})
            r2 = await reduce_position_market(s, settings, pos, Decimal("3"), reason="T", channel="MARGIN_REDUCE")
            assert not r2["ok"] and r2["filled"] == Decimal("1")
            assert pos.quantity == Decimal("5") and pos.status == "OPEN"
            assert r2["order"].status == "PARTIALLY_FILLED" and r2["order"].filled_quantity == Decimal("1")

            # 3) nothing filled: position untouched
            reply.clear()
            reply.update({"ok": False, "error_code": "GATE_WRITE_FAILED", "message": "boom"})
            r3 = await reduce_position_market(s, settings, pos, Decimal("2"), reason="T", channel="MARGIN_REDUCE")
            assert not r3["ok"] and r3["filled"] == Decimal("0")
            assert pos.quantity == Decimal("5") and r3["order"].status == "UNKNOWN"
        assert [c["quantity"] for c in calls] == [Decimal("4"), Decimal("3"), Decimal("2")]


async def _liq_rate_assumption_is_checked_against_the_exchange() -> None:
    """`liq_maintenance_rate_assumed` is static config; Gate charges a tiered rate.

    When the exchange's effective rate overtakes the assumption, the pre-open projected-room
    estimate is optimistic, so the monitor must say so (P2) instead of staying silent.
    """
    from app.core import liq_guard

    state: dict[str, Any] = {"rows": []}

    async def get_positions(_s: Any) -> list[dict[str, Any]]:
        return state["rows"]

    async def get_account(_s: Any) -> dict[str, Decimal]:
        return {"total": Decimal("1000"), "equity": Decimal("1000")}

    # qty 0.515 BTC, notional ~24652 USDT @ 47868.8 -> mm 141.75 gives r_eff = 0.575% (BTC tier 3)
    state["rows"] = [
        {
            "symbol": "BTC_USDT", "side": "LONG", "quantity": "5150", "entry_price": "47879",
            "pos_margin_mode": "cross",
            "raw": {
                "mark_price": "47868.8", "liq_price": "45000",
                "maintenance_margin": "141.75", "unrealised_pnl": "0",
            },
        }
    ]

    async def meta(symbol: str, settings: Any = None) -> dict[str, Any]:
        # BTC_USDT quanto_multiplier: 0.0001 BTC per contract (as on Testnet)
        return {"contract_multiplier": "0.0001", "qty_step": "1", "min_qty": "1"}

    def patches():
        return (
            patch.object(gate_client, "get_positions", get_positions),
            patch.object(gate_client, "get_account", get_account),
            patch.object(gate_client, "get_market_meta", meta),
        )

    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, _):
        p1, p2, p3 = patches()
        with p1, p2, p3, capture_notifier() as emitted:
            await liq_guard.evaluate(s, settings)
        rate_events = [e for e in emitted if e["event_key"] == "LIQ_RATE_ASSUMED_LOW"]
        assert len(rate_events) == 1, emitted
        assert rate_events[0]["level"] == "P2"
        assert abs(bus.liq_rate_observed - 0.00575) < 1e-6
        assert abs(bus.liq_rate_assumed - 0.005) < 1e-12

    # Raising the assumption above the real rate silences it.
    async with env(
        execution_mode="TESTNET", mock_market=False, liq_maintenance_rate_assumed=Decimal("0.006")
    ) as (s, settings, _):
        p1, p2, p3 = patches()
        with p1, p2, p3, capture_notifier() as emitted:
            await liq_guard.evaluate(s, settings)
        assert [e for e in emitted if e["event_key"] == "LIQ_RATE_ASSUMED_LOW"] == []

async def _liq_auto_reduce_ships_on_and_its_state_is_visible() -> None:
    """docs/Gate-v1.0.10 §2.5: automatic liquidation-distance reduction ships ON.

    The decision was "on before LIVE", so three things must hold:
    * a fresh settings row defaults to ON (model default, not just the UI),
    * `bus.margin_auto_reduce` mirrors it every pass (so the dashboard can say so),
    * turning it OFF is still possible — and announces itself exactly once.
    """
    from app.core import liq_guard

    state: dict[str, Any] = {"rows": []}
    closes: list[dict] = []

    async def get_positions(_s: Any) -> list[dict[str, Any]]:
        return state["rows"]

    async def get_account(_s: Any) -> dict[str, Decimal]:
        return {"total": Decimal("841.086"), "equity": Decimal("835.4326")}

    async def meta(symbol: str, settings: Any = None) -> dict[str, Any]:
        return {"contract_multiplier": "0.0001", "qty_step": "1", "min_qty": "1"}

    async def fake_close(_s: Any, **kw: Any) -> dict[str, Any]:
        closes.append(kw)
        return {"ok": True, "status": "FILLED", "exchange_order_id": "lq1", "average_fill_price": "47800"}

    async def cancel(_s: Any, oid: str) -> dict[str, Any]:
        return {"ok": True}

    def patches():
        return (
            patch.object(gate_client, "get_positions", get_positions),
            patch.object(gate_client, "get_account", get_account),
            patch.object(gate_client, "get_market_meta", meta),
            patch.object(gate_client, "close_position", fake_close),
            patch.object(gate_client, "cancel_price_order", cancel),
        )

    # 1) Fresh install: ON by default, and published on the bus (even in DRY_RUN).
    async with env() as (s, settings, _):
        assert settings.margin_auto_reduce is True
        with capture_notifier():
            await liq_guard.evaluate(s, settings)
        assert bus.margin_auto_reduce is True

    # 2) CRITICAL with the default ON -> it actually reduces, no "pending" alert.
    with_running = dict(execution_mode="TESTNET", mock_market=False,
                        liq_target_distance_pct=Decimal("0.05"))
    async with env(**with_running) as (s, settings, _):
        s.add(_long(quantity=Decimal("5150"), symbol="BTC_USDT", contract_multiplier=Decimal("0.0001")))
        await s.commit()
        state["rows"] = _liq_rows("47868.8", "46467.33")  # room 2.928%
        liq_guard._last_action_ts = 0.0
        p1, p2, p3, p4, p5 = patches()
        with p1, p2, p3, p4, p5, capture_notifier() as emitted:
            res = await liq_guard.evaluate(s, settings)
        assert res["level"] == "CRITICAL" and bus.margin_auto_reduce is True
        assert [e for e in emitted if e["event_key"] == "LIQ_ACTION_PENDING"] == []
        assert not [e for e in emitted if e["event_key"] == "LIQ_AUTO_REDUCE_OFF"]

    # 3) Opting out still works, and says so exactly once per process.
    async with env(execution_mode="TESTNET", mock_market=False, margin_auto_reduce=False) as (s, settings, _):
        liq_guard._auto_reduce_off_alerted = False
        p1, p2, p3, p4, p5 = patches()
        with p1, p2, p3, p4, p5, capture_notifier() as emitted:
            await liq_guard.evaluate(s, settings)
            assert bus.margin_auto_reduce is False
            await liq_guard.evaluate(s, settings)
        off = [e for e in emitted if e["event_key"] == "LIQ_AUTO_REDUCE_OFF"]
        assert len(off) == 1 and off[0]["level"] == "P1"
        liq_guard._auto_reduce_off_alerted = False


async def _unknown_intent_is_released_only_after_confirmation() -> None:
    """docs/Gate-v1.0.10 §2.6: an UNKNOWN intent must not block every open forever.

    `UNKNOWN` = "send attempted, but no *open* order matches". Three outcomes, in this order:
      1. too recent -> keep blocking (the fill may still arrive over the private WS),
      2. present in `/orders?status=finished` -> it DID reach Gate: FILLED/CANCELED,
      3. nothing anywhere AND local/remote positions agree -> the send never landed: FAILED.
    A position we cannot account for keeps the block (it could be our own fill).
    """

    def _intent(cid: str, *, age_sec: int) -> OrderIntent:
        return OrderIntent(
            client_order_id=cid, symbol="BTC_USDT", side="BUY", status="UNKNOWN", attempts=1,
            quantity=Decimal("5"),
            created_at=utcnow() - timedelta(seconds=age_sec),
        )

    async def no_finished(_s: Any, _symbol: str, **_kw: Any) -> list:
        return []

    def finished_with(_order: dict) -> Any:
        async def _fn(_s: Any, _symbol: str, **_kw: Any) -> list:
            return [_order]
        return _fn

    def patches(finished: Any, positions: list | None = None):
        return (
            _patch_exchange(positions=positions or [], price_orders={}),
            patch.object(gate_client, "list_finished_orders", finished),
        )

    # 1) Fresh UNKNOWN keeps the block.
    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, Session):
        s.add(_intent("t-gat-fresh-0001", age_sec=5))
        await s.commit()
        p1, p2 = patches(no_finished)
        with capture_notifier() as emitted, p1, p2:
            result = await recon_mod.reconciler.run(trigger="PERIODIC")
        assert result["ok"] is False and result["block_open"] is True
        assert not [e for e in emitted if e["event_key"] == "INTENT_RELEASED"]
        async with Session() as chk:
            row = await chk.scalar(
                select(OrderIntent).where(OrderIntent.client_order_id == "t-gat-fresh-0001")
            )
            assert row.status == "UNKNOWN"

    # 2) Old + nothing on the exchange + positions agree -> FAILED, opens unblocked.
    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, Session):
        s.add(_intent("t-gat-old-0002", age_sec=recon_mod.UNKNOWN_INTENT_RELEASE_SEC + 60))
        await s.commit()
        p1, p2 = patches(no_finished)
        with capture_notifier() as emitted, p1, p2:
            result = await recon_mod.reconciler.run(trigger="PERIODIC")
        assert result["ok"] is True and result["block_open"] is False and result["drift_count"] == 0
        assert [a["action"] for a in result["actions"]] == ["INTENT_RELEASED"]
        async with Session() as chk:
            row = await chk.scalar(
                select(OrderIntent).where(OrderIntent.client_order_id == "t-gat-old-0002")
            )
            assert row.status == "FAILED" and "released by reconciler" in (row.last_error or "")
        released = [e for e in emitted if e["event_key"] == "INTENT_RELEASED"]
        assert len(released) == 1 and released[0]["level"] == "P1"

    # 3) Old but the order finished on the exchange -> resolved from history, not released.
    fin = finished_with(
        {"id": 42, "text": "t-gat-old-0003", "size": 5, "left": 0, "status": "finished"}
    )
    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, Session):
        s.add(_intent("t-gat-old-0003", age_sec=recon_mod.UNKNOWN_INTENT_RELEASE_SEC + 60))
        await s.commit()
        p1, p2 = patches(fin)
        with capture_notifier() as emitted, p1, p2:
            result = await recon_mod.reconciler.run(trigger="PERIODIC")
        async with Session() as chk:
            row = await chk.scalar(
                select(OrderIntent).where(OrderIntent.client_order_id == "t-gat-old-0003")
            )
            assert row.status == "FILLED" and row.exchange_order_id == "42"
        assert [a["action"] for a in result["actions"]] == ["INTENT_RESOLVED_FROM_HISTORY"]
        assert [e for e in emitted if e["event_key"] == "INTENT_RESOLVED_FROM_HISTORY"]

    # 5) History lookup FAILS -> every intent of that symbol keeps blocking (never "no history").
    async def broken_lookup(_s: Any, _symbol: str, **_kw: Any) -> list:
        raise RuntimeError("Gate HTTP 503")

    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, Session):
        s.add(_intent("t-gat-broken-A1", age_sec=recon_mod.UNKNOWN_INTENT_RELEASE_SEC + 60))
        s.add(_intent("t-gat-broken-B2", age_sec=recon_mod.UNKNOWN_INTENT_RELEASE_SEC + 60))
        await s.commit()
        p1, p2 = patches(broken_lookup)
        with capture_notifier(), p1, p2:
            result = await recon_mod.reconciler.run(trigger="PERIODIC")
        assert result["ok"] is False and result["block_open"] is True, result
        async with Session() as chk:
            rows = (
                await chk.scalars(
                    select(OrderIntent).where(OrderIntent.client_order_id.like("t-gat-broken-%"))
                )
            ).all()
            statuses = {r.client_order_id: r.status for r in rows}
        assert statuses == {"t-gat-broken-A1": "UNKNOWN", "t-gat-broken-B2": "UNKNOWN"}, statuses

    # 4) Old, nothing on the exchange, but the exchange holds a position we do not -> keep blocking.
    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, Session):
        s.add(_intent("t-gat-old-0004", age_sec=recon_mod.UNKNOWN_INTENT_RELEASE_SEC + 60))
        await s.commit()
        p1, p2 = patches(no_finished, positions=[REMOTE_LONG])
        with capture_notifier(), p1, p2:
            result = await recon_mod.reconciler.run(trigger="PERIODIC")
        assert result["ok"] is False and result["block_open"] is True
        async with Session() as chk:
            row = await chk.scalar(
                select(OrderIntent).where(OrderIntent.client_order_id == "t-gat-old-0004")
            )
            assert row.status == "UNKNOWN"


async def _stop_rest_poll_makes_one_positions_call_per_pass() -> None:
    """`get_positions()` returns every contract at once; calling it per symbol cost N signed req/s."""
    from app.core import stop_monitor as stop_mod
    from app.core.stop_monitor import StopMonitor

    calls: list[int] = []

    async def get_positions(_s: Any) -> list[dict[str, Any]]:
        calls.append(1)
        return [
            {"symbol": "BTC_USDT", "side": "LONG", "raw": {"mark_price": "101"}},
            {"symbol": "ETH_USDT", "side": "LONG", "raw": {"mark_price": "202"}},
        ]

    async with env(execution_mode="TESTNET", mock_market=False) as (s, settings, Session):
        for pid, sym in ((1, "BTC_USDT"), (2, "ETH_USDT")):
            bus.hard_stops[pid] = HardStop(
                position_id=pid, symbol=sym, side="LONG", stop_price=Decimal("90"),
                price_type="MARK", quantity=Decimal("1"),
            )
        mon = StopMonitor()
        with patch.object(stop_mod, "SessionLocal", Session), patch.object(
            gate_client, "get_positions", get_positions
        ):
            await mon._poll_marks_once()

        assert len(calls) == 1, f"{len(calls)} positions calls for 2 symbols"
        assert mon._rest_marks["BTC_USDT"] == Decimal("101")
        assert mon._rest_marks["ETH_USDT"] == Decimal("202")


TESTS = [
    _pnl_includes_entry_fee_and_funding,
    _slippage_monitor_alerts_but_never_blocks,
    _reduce_position_books_actual_fill,
    _orchestrator_local_tp_and_reverse_exit,
    _pnl_math,
    _trading_day_boundary_uses_timezone,
    _finalize_books_pnl_equity_strategy,
    _finalize_cancels_residual_conditional_orders,
    _close_market_failure_and_success,
    _daily_loss_limit_now_sees_realised_losses,
    _global_consecutive_losses_pause,
    _drawdown_limit,
    _unrealised_loss_limit,
    _total_notional_cap,
    _position_cap_clamps_instead_of_rejecting,
    _position_cap_clamp_below_min_qty_still_rejects,
    _position_cap_counts_existing_symbol_exposure,
    _position_cap_headroom_exhausted_rejects,
    _fill_ingest_recovers_order_without_orders_channel,
    _fill_ingest_re_averages_position_entry_price,
    _max_open_orders,
    _margin_state_blocks_opens,
    _liq_level_blocks_opens,
    _liq_settings_validate_ordering,
    _profile_budget_and_locks,
    _liq_monitor_failure_is_loud_and_fails_safe,
    _open_checks_projected_liq_distance,
    _liq_guard_levels_and_actions,
    _liq_rate_assumption_is_checked_against_the_exchange,
    _liq_auto_reduce_ships_on_and_its_state_is_visible,
    _unknown_intent_is_released_only_after_confirmation,
    _stop_rest_poll_makes_one_positions_call_per_pass,
    _funding_cost_budget_and_stale_data,
    _stop_monitor_local_take_profit,
    _backtest_reverse_exit_is_opt_in,
    _reconciler_books_exchange_take_profit,
    _reconciler_does_not_double_book_a_close_we_already_booked,
    _reconciler_detects_liquidation_from_history,
    _reconciler_unexplained_missing_position_is_still_drift,
    _reconciler_syncs_quantity_after_direct_liq_reduce,
    _reconciler_adopts_late_filled_entry,
    _reconciler_adoption_rearms_dead_stop,
    _reconciler_unmatched_orphan_alerts_and_optionally_flattens,
    _ingest_orders_and_trades,
    _kill_switch_cancels_on_exchange,
    _kill_switch_dry_run_and_list_failure,
]


def test_all_p0() -> None:
    for fn in TESTS:
        try:
            asyncio.run(fn())
        except Exception as exc:  # noqa: BLE001
            raise AssertionError(f"{fn.__name__}: {exc!r}") from exc


if __name__ == "__main__":
    import sys
    import traceback

    failed = 0
    for fn in TESTS:
        try:
            asyncio.run(fn())
            print("PASS", fn.__name__)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print("FAIL", fn.__name__, repr(exc))
            traceback.print_exc()
    sys.exit(1 if failed else 0)
