"""Tier-1 safety tests (Gate-v1.0.8 §5.4 / §5.7 / §6.1 / §9.1).

  1. UNKNOWN order -> local stop takeover (never cancel), TTL registry
  2. trading watchdog restarts a dead/stalled NewsIntel runtime; 10-min unhealthy -> P0
  3. released window cannot re-enter within 30s (suppressed), can after
  4. reduce REDUCE_STUCK emits P0 news_intel.reduce_stuck

Runs under pytest or as a script: `python -m tests.unit.test_tier1_safety`.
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

from app.core.clock import utcnow
from app.core.gate_client import gate_client
from app.core.news_intel import position_actions as pa
from app.core.news_intel.defaults import DEFAULTS
from app.core.news_intel.event_window import TAKEOVER_TTL_SEC, EventWindowManager
from app.core.news_intel.runtime import RUNTIME_MANUAL_SEC, RUNTIME_STALL_SEC, NewsIntelRuntime
from app.core.shared_bus import HardStop, bus
from app.models import Base, NiReduceProgress, NiWindowState, Position, SystemSetting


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
async def db_session():
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    bus.hard_stops.clear()
    bus.news_intel.pop("takeover", None)
    async with Session() as session:
        try:
            yield session
        finally:
            bus.hard_stops.clear()
            bus.news_intel.pop("takeover", None)
            await engine.dispose()


def _pos(symbol: str = "BTC_USDT", stop: Decimal | None = None, side: str = "LONG") -> Position:
    return Position(
        symbol=symbol,
        side=side,
        quantity=Decimal("2"),
        entry_price=Decimal("100"),
        stop_loss_price=stop,
        stop_trigger_price_type="MARK",
        stop_version=1,
        status="OPEN",
        execution_mode="LIVE",
    )


# ------------------------------------------------------------------ 1. UNKNOWN takeover
async def _takeover_arms_missing_stop_without_cancel() -> None:
    async with db_session() as s:
        pos = _pos(stop=None)
        s.add(pos)
        await s.commit()

        cancelled: list[Any] = []

        async def no_cancel(*a: Any, **k: Any) -> None:
            cancelled.append(a)

        with capture_notifier() as emitted, patch.object(pa, "_latest_atr", lambda *a, **k: Decimal("2")), \
                patch.object(gate_client, "cancel_order", no_cancel):
            out = await pa.local_stop_takeover(s, symbol="BTC_USDT", source_order_id="unk-1")

        assert out == {"armed": 1, "no_stop": []}, out
        assert bus.hard_stops[pos.id].stop_price == Decimal("98")  # entry 100 - 1.0 * ATR 2
        assert pos.stop_loss_price == Decimal("98")
        assert not cancelled, "UNKNOWN must never be cancelled"
        assert any(e["event_key"] == "UNPROTECTED_ORDERS" for e in emitted)


async def _takeover_keeps_existing_stop_silently() -> None:
    async with db_session() as s:
        pos = _pos(stop=Decimal("97"))
        s.add(pos)
        await s.commit()
        # a live, tighter local hard stop already exists -> takeover must not overwrite it
        bus.hard_stops[pos.id] = HardStop(
            position_id=pos.id, symbol="BTC_USDT", side="LONG",
            stop_price=Decimal("96"), quantity=Decimal("2"), version=1,
        )
        with capture_notifier() as emitted:
            out = await pa.local_stop_takeover(s, symbol="BTC_USDT", source_order_id="unk-2")
        assert out["armed"] == 0
        assert bus.hard_stops[pos.id].stop_price == Decimal("96"), "existing hard stop must be kept"
        assert not emitted, "existing stop: no unprotected alert"


async def _takeover_no_atr_is_p0_and_not_guessed() -> None:
    async with db_session() as s:
        pos = _pos(stop=None)
        s.add(pos)
        await s.commit()
        with capture_notifier() as emitted, patch.object(pa, "_latest_atr", lambda *a, **k: None):
            out = await pa.local_stop_takeover(s, symbol="BTC_USDT", source_order_id="unk-3")
        assert out["no_stop"] == [pos.id] and out["armed"] == 0
        assert pos.id not in bus.hard_stops, "must not invent a stop without ATR"
        assert pos.stop_loss_price is None
        assert any(e["event_key"] == "news_intel.takeover_no_stop" and e["level"] == "P0" for e in emitted)


async def _takeover_registry_applies_then_expires() -> None:
    async with db_session() as s:
        pos = _pos(stop=Decimal("97"))
        s.add(pos)
        await s.commit()
        mgr = EventWindowManager()
        # fresh registration -> applied on the next tick
        bus.news_intel["takeover"] = {"BTC_USDT": {"order": "unk-4", "at": time.time()}}
        await mgr._apply_pending_takeovers(s)
        assert pos.id in bus.hard_stops
        # past TTL -> dropped, no further action
        bus.hard_stops.clear()
        bus.news_intel["takeover"] = {"BTC_USDT": {"order": "unk-4", "at": time.time() - TAKEOVER_TTL_SEC - 1}}
        await mgr._apply_pending_takeovers(s)
        assert pos.id not in bus.hard_stops
        assert "BTC_USDT" not in bus.news_intel["takeover"]


# ------------------------------------------------------------------ 2. watchdog restart
async def _watchdog_restarts_dead_and_stalled() -> None:
    rt = NewsIntelRuntime()
    rt._running = True
    boots: list[str] = []

    async def fake_boot() -> None:
        boots.append("boot")

    async def fake_loop() -> None:
        while True:
            await asyncio.sleep(0.05)

    rt._boot = fake_boot  # type: ignore[method-assign]
    rt._loop = fake_loop  # type: ignore[method-assign]

    with capture_notifier() as emitted:
        # dead task -> restart (boot re-runs, lease written before loop resumes)
        rt._task = None
        await rt.watchdog_check()
        await rt._restart_task
        assert boots == ["boot"] and rt._task is not None and not rt._task.done()

        # alive but stalled (no completed tick for > RUNTIME_STALL_SEC) -> restart
        rt._last_done = time.monotonic() - RUNTIME_STALL_SEC - 5
        await rt.watchdog_check()
        await rt._restart_task
        assert boots == ["boot", "boot"]
        assert bus.news_intel["metrics"]["runtime_restart_total"] >= 2
        assert any(e["event_key"] == "news_intel.runtime_restarted" for e in emitted)

        # healthy -> no restart
        rt._last_done = time.monotonic()
        rt._unhealthy_since = None
        await rt.watchdog_check()
        assert rt._restart_task is None or rt._restart_task.done()
        assert boots == ["boot", "boot"]
        rt._task.cancel()


async def _watchdog_escalates_p0_after_10min_and_clears_on_tick() -> None:
    rt = NewsIntelRuntime()
    rt._running = True

    async def fake_loop() -> None:
        while True:
            await asyncio.sleep(0.05)

    rt._loop = fake_loop  # type: ignore[method-assign]
    rt._task = asyncio.create_task(fake_loop())
    with capture_notifier() as emitted:
        rt._last_done = time.monotonic()  # alive and ticking, but unhealthy since 11 min ago
        rt._unhealthy_since = time.monotonic() - RUNTIME_MANUAL_SEC - 60
        await rt.watchdog_check()
        await rt.watchdog_check()  # second call must not re-alert
        manual = [e for e in emitted if e["event_key"] == "news_intel.runtime_manual"]
        assert len(manual) == 1 and manual[0]["level"] == "P0", emitted

        # a completed tick clears the unhealthy state
        async def ok_body() -> None:
            return None

        rt._tick_body = ok_body  # type: ignore[method-assign]
        await rt._tick_once()
        assert rt._unhealthy_since is None and rt._manual_alerted is False
    rt._task.cancel()


async def _watchdog_ignores_boot_in_progress() -> None:
    """Regression: startup boot runs with _task still None; watchdog must not call that a dead task."""
    rt = NewsIntelRuntime()
    rt._running = True
    rt._task = None
    rt._booting = True
    with capture_notifier() as emitted:
        await rt.watchdog_check()
    assert rt._restart_task is None and not emitted, "must not restart/alert during boot"


async def _watchdog_noop_when_stopped() -> None:
    rt = NewsIntelRuntime()
    rt._running = False
    rt._task = None
    await rt.watchdog_check()
    assert rt._restart_task is None


# ------------------------------------------------------------------ 3. release re-entry guard
async def _release_blocks_reentry_for_30s() -> None:
    async with db_session() as s:
        now = utcnow()
        cfg = dict(DEFAULTS)
        settings = SystemSetting(execution_mode="DRY_RUN")
        s.add(settings)
        row = NiWindowState(
            window_id="cal-test-release",
            state="IN_WINDOW",
            kind="WINDOW",
            scope="ALL",
            severity="A",
            symbols_json=["BTC_USDT"],
            start_at=now - timedelta(minutes=10),
            end_at=now + timedelta(minutes=50),
        )
        s.add(row)
        await s.commit()

        mgr = EventWindowManager()
        with capture_notifier():
            await mgr.release_window(s, "cal-test-release", "unit test", cfg, now)
        assert row.state == "CLOSED"

        # simulate a reactivation attempt right after release -> suppressed
        row.state = "SCHEDULED"
        with capture_notifier():
            await mgr._enter(s, settings, cfg, row, ["BTC_USDT"], now)
        assert row.state == "SCHEDULED", row.state
        assert "cal-test-release" not in mgr._entered

        # after 31s the guard no longer applies -> enters normally
        mgr._released["cal-test-release"] = time.time() - 31
        with capture_notifier():
            await mgr._enter(s, settings, cfg, row, ["BTC_USDT"], now)
        assert row.state == "IN_WINDOW", row.state
        assert "cal-test-release" in mgr._entered


# ------------------------------------------------------------------ 4. reduce stuck P0
async def _reduce_stuck_emits_p0() -> None:
    async with db_session() as s:
        settings = SystemSetting(execution_mode="LIVE")
        s.add(settings)
        pos = _pos(stop=Decimal("95"))
        s.add(pos)
        await s.commit()

        async def boom(*a: Any, **k: Any) -> None:
            raise RuntimeError("gate unavailable")

        with capture_notifier() as emitted, patch.object(gate_client, "close_position", boom):
            await pa.reduce_open_positions(
                s, settings, symbols=["BTC_USDT"], reduce_ratio=0.5,
                window_id="win-stuck-0001", reduce_retry_max=1,
            )
        prog = await s.scalar(select(NiReduceProgress).where(NiReduceProgress.window_id == "win-stuck-0001"))
        assert prog is not None and prog.status == "REDUCE_STUCK", getattr(prog, "status", None)
        stuck = [e for e in emitted if e["event_key"] == "news_intel.reduce_stuck"]
        assert len(stuck) == 1 and stuck[0]["level"] == "P0", emitted


async def _reduce_books_partial_fill_and_resumes() -> None:
    """IOC close fills only part of the cut: book the filled part, keep the rest PENDING, finish on the next tick."""
    async with db_session() as s:
        settings = SystemSetting(execution_mode="DRY_RUN")
        s.add(settings)
        pos = _pos(stop=Decimal("95"))
        pos.quantity = Decimal("10")
        s.add(pos)
        await s.commit()
        calls: list[Decimal] = []

        async def close(_s: Any, **k: Any) -> dict[str, Any]:
            calls.append(Decimal(str(k["quantity"])))
            if len(calls) == 1:
                return {"ok": False, "status": "PARTIAL", "error_code": "CLOSE_PARTIAL", "message": "partial",
                        "filled_quantity": "2", "left_quantity": str(calls[0] - 2)}
            return {"ok": True, "status": "FILLED", "filled_quantity": str(calls[-1]), "average_fill_price": "100"}

        with capture_notifier(), patch.object(gate_client, "close_position", close):
            r1 = await pa.reduce_open_positions(
                s, settings, symbols=["BTC_USDT"], reduce_ratio=0.5, window_id="win-partial-001")
            assert calls == [Decimal("5")], calls
            assert pos.quantity == Decimal("8"), pos.quantity  # 10 - 2 actually filled, not 10 - 5
            prog = await s.scalar(select(NiReduceProgress).where(NiReduceProgress.window_id == "win-partial-001"))
            assert prog.status == "PENDING" and Decimal(str(prog.filled_qty)) == Decimal("2"), (prog.status, prog.filled_qty)
            assert r1["errors"], r1
            await pa.reduce_open_positions(
                s, settings, symbols=["BTC_USDT"], reduce_ratio=0.5, window_id="win-partial-001")
        assert calls == [Decimal("5"), Decimal("3")], calls  # resumes with the remaining 8 - 5 = 3
        assert pos.quantity == Decimal("5"), pos.quantity
        assert prog.status == "DONE", prog.status


TESTS = [
    _takeover_arms_missing_stop_without_cancel,
    _takeover_keeps_existing_stop_silently,
    _takeover_no_atr_is_p0_and_not_guessed,
    _takeover_registry_applies_then_expires,
    _watchdog_restarts_dead_and_stalled,
    _watchdog_escalates_p0_after_10min_and_clears_on_tick,
    _watchdog_noop_when_stopped,
    _watchdog_ignores_boot_in_progress,
    _release_blocks_reentry_for_30s,
    _reduce_stuck_emits_p0,
    _reduce_books_partial_fill_and_resumes,
]


def test_all_tier1() -> None:  # pytest entry: one case per coroutine
    for fn in TESTS:
        asyncio.run(fn())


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
