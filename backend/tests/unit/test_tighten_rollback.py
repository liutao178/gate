"""Fault injection for NewsIntel tighten_stops (Gate-v1.0.8 §5.5 / P0-5).

Invariants under test:
  * the local StopMonitor (bus.hard_stops) always holds a stop at least as tight as the
    old one — before, during and after the cancel -> place gap (never unprotected locally);
  * new protection not confirmed within 3s -> rollback to the old stop + P0 + metric;
  * old stop that could not be cancelled is never duplicated by the rollback re-place;
  * rollback that also fails -> RECONCILIATION_REQUIRED, local hard stop kept.

Runs under pytest or as a plain script (`python -m tests.unit.test_tighten_rollback`).
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.news_intel import position_actions as pa
from app.core.shared_bus import HardStop, bus
from app.models import Base, Position, PositionStop, SystemSetting

OLD_STOP = Decimal("95")
NEW_STOP = Decimal("99")  # entry 100 - 1.0 * atr(1)
OLD_ID = "old-prot-1"


class FakeGate:
    """Programmable Gate stand-in that records calls and the local-protection state at each call."""

    def __init__(self, pos_id: int) -> None:
        self.pos_id = pos_id
        self.calls: list[tuple[str, Any]] = []
        self.local_stop_during: list[Decimal] = []
        self.cancel_result: dict[str, Any] = {"ok": True}
        self.cancel_raises = False
        # sequence of behaviours for successive place calls: "ok" | "fail" | "timeout" | "raise"
        self.place_plan: list[str] = ["ok"]
        self._n = 0

    def _snap(self) -> None:
        hs = bus.hard_stops.get(self.pos_id)
        self.local_stop_during.append(hs.stop_price if hs else Decimal("-1"))

    async def cancel_price_order(self, settings: Any, order_id: str) -> dict[str, Any]:
        self.calls.append(("cancel", order_id))
        self._snap()
        if self.cancel_raises:
            raise RuntimeError("boom-cancel")
        return dict(self.cancel_result)

    async def place_price_order(self, settings: Any, **kw: Any) -> dict[str, Any]:
        self._snap()
        step = self.place_plan[min(self._n, len(self.place_plan) - 1)]
        self._n += 1
        self.calls.append(("place", kw["trigger_price"]))
        if step == "ok":
            return {"ok": True, "id": f"new-prot-{self._n}"}
        if step == "fail":
            return {"ok": False, "message": "gate-rejected"}
        if step == "raise":
            raise RuntimeError("boom-place")
        if step == "timeout":
            await asyncio.sleep(10)  # > 3s -> wait_for cancels us
        return {"ok": True, "id": "never"}


@contextlib.asynccontextmanager
async def _env(mode: str = "LIVE"):
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with Session() as session:
        settings = SystemSetting(execution_mode=mode)
        session.add(settings)
        pos = Position(
            symbol="BTC_USDT",
            side="LONG",
            quantity=Decimal("2"),
            entry_price=Decimal("100"),
            stop_loss_price=OLD_STOP,
            stop_trigger_price_type="MARK",
            protection_expiration=604800,
            protection_order_id=OLD_ID,
            stop_version=1,
            status="OPEN",
            execution_mode=mode,
        )
        session.add(pos)
        await session.commit()

        gate = FakeGate(pos.id)
        emitted: list[dict[str, Any]] = []

        async def fake_emit(**kw: Any) -> None:
            emitted.append(kw)

        from app.core import notifier as notifier_mod

        saved = (
            pa.gate_client.cancel_price_order,
            pa.gate_client.place_price_order,
            notifier_mod.notifier.emit,
            pa._latest_atr,
            dict(bus.hard_stops),
            bus.latest_marks.get("BTC_USDT"),
            dict(bus.news_intel.get("metrics") or {}),
        )
        pa.gate_client.cancel_price_order = gate.cancel_price_order  # type: ignore[method-assign]
        pa.gate_client.place_price_order = gate.place_price_order  # type: ignore[method-assign]
        notifier_mod.notifier.emit = fake_emit  # type: ignore[method-assign]
        pa._latest_atr = lambda *a, **k: Decimal("1")  # type: ignore[assignment]
        bus.latest_marks["BTC_USDT"] = Decimal("105")
        bus.hard_stops.clear()
        bus.hard_stops[pos.id] = HardStop(
            position_id=pos.id, symbol="BTC_USDT", side="LONG",
            stop_price=OLD_STOP, quantity=Decimal("2"), version=1,
        )
        bus.news_intel.setdefault("metrics", {})["tighten_rollback_total"] = 0
        try:
            yield session, settings, pos, gate, emitted
        finally:
            (
                pa.gate_client.cancel_price_order,
                pa.gate_client.place_price_order,
                notifier_mod.notifier.emit,
                pa._latest_atr,
                hs,
                mark,
                metrics,
            ) = saved
            bus.hard_stops.clear()
            bus.hard_stops.update(hs)
            if mark is None:
                bus.latest_marks.pop("BTC_USDT", None)
            else:
                bus.latest_marks["BTC_USDT"] = mark
            bus.news_intel["metrics"] = metrics
            await engine.dispose()


async def _run(session: AsyncSession, settings: SystemSetting) -> dict[str, Any]:
    return await pa.tighten_stops(
        session, settings, symbols=["BTC_USDT"], window_id="win-test-123456", atr_timeframe="5m"
    )


def _assert_rolled_back(pos: Position, gate: FakeGate, emitted: list[dict[str, Any]]) -> None:
    assert pos.stop_loss_price == OLD_STOP, pos.stop_loss_price
    assert pos.stop_version == 1
    assert bus.hard_stops[pos.id].stop_price == OLD_STOP
    assert bus.hard_stops[pos.id].version == 1
    assert any(e.get("level") == "P0" and e.get("event_key") == "UNPROTECTED_ORDERS" for e in emitted)
    assert bus.news_intel["metrics"]["tighten_rollback_total"] == 1
    # local protection never looser than the old stop at any exchange-call moment
    assert all(s >= OLD_STOP for s in gate.local_stop_during), gate.local_stop_during


# --------------------------------------------------------------------------------------
async def _happy() -> None:
    async with _env() as (s, st, pos, gate, emitted):
        out = await _run(s, st)
        assert out["tightened"] == 1 and out["skipped"] == 0, out
        assert pos.stop_loss_price == NEW_STOP and pos.stop_version == 2
        assert pos.protection_order_id == "new-prot-1"
        assert bus.hard_stops[pos.id].stop_price == NEW_STOP
        assert gate.calls[0] == ("cancel", OLD_ID)
        assert not emitted
        # local stop already tighter while the exchange was in the cancel->place gap
        assert gate.local_stop_during and all(x == NEW_STOP for x in gate.local_stop_during)
        active = (await s.scalars(select(PositionStop).where(PositionStop.status == "ACTIVE"))).all()
        assert len(active) == 1 and active[0].stop_price == NEW_STOP


async def _place_rejected_rolls_back() -> None:
    async with _env() as (s, st, pos, gate, emitted):
        gate.place_plan = ["fail", "ok"]  # new rejected, rollback re-place ok
        out = await _run(s, st)
        assert out["tightened"] == 0 and out["skipped"] == 1, out
        _assert_rolled_back(pos, gate, emitted)
        # sequence: cancel old -> place new (NEW_STOP) -> re-place old (OLD_STOP)
        assert gate.calls == [("cancel", OLD_ID), ("place", NEW_STOP), ("place", OLD_STOP)], gate.calls
        assert pos.protection_order_id == "new-prot-2"  # the rollback order
        assert pos.status == "OPEN"


async def _place_timeout_3s_rolls_back() -> None:
    async with _env() as (s, st, pos, gate, emitted):
        gate.place_plan = ["timeout", "ok"]
        t0 = time.monotonic()
        out = await _run(s, st)
        dt = time.monotonic() - t0
        assert 2.8 <= dt < 5.0, f"timeout not enforced at ~3s: {dt:.2f}s"
        assert out["skipped"] == 1 and out["tightened"] == 0
        _assert_rolled_back(pos, gate, emitted)
        assert any("place_timeout_3s" in e.get("message", "") for e in emitted)
        assert gate.calls[-1] == ("place", OLD_STOP)
        assert pos.status == "OPEN" and pos.protection_order_id


async def _place_exception_rolls_back() -> None:
    async with _env() as (s, st, pos, gate, emitted):
        gate.place_plan = ["raise", "ok"]
        out = await _run(s, st)
        assert out["skipped"] == 1
        _assert_rolled_back(pos, gate, emitted)
        assert pos.protection_order_id and pos.status == "OPEN"


async def _rollback_also_fails() -> None:
    async with _env() as (s, st, pos, gate, emitted):
        gate.place_plan = ["fail", "fail"]
        out = await _run(s, st)
        assert out["skipped"] == 1
        # exchange has no stop, but the local StopMonitor keeps the OLD stop + flagged for reconcile
        assert pos.stop_loss_price == OLD_STOP and pos.stop_version == 1
        assert bus.hard_stops[pos.id].stop_price == OLD_STOP
        assert pos.protection_order_id in (None, "")
        assert pos.status == "RECONCILIATION_REQUIRED", pos.status
        assert any(e.get("level") == "P0" for e in emitted)
        assert any("rollback_place_failed" in x for x in out["errors"]), out["errors"]


async def _cancel_old_fails_no_duplicate() -> None:
    async with _env() as (s, st, pos, gate, emitted):
        gate.cancel_result = {"ok": False, "message": "gate-cancel-error"}
        out = await _run(s, st)
        assert out["skipped"] == 1 and out["tightened"] == 0
        # old stop is still live: nothing was placed (no new, no duplicate re-place)
        assert [c[0] for c in gate.calls] == ["cancel"], gate.calls
        assert pos.protection_order_id == OLD_ID
        assert pos.status == "OPEN"
        _assert_rolled_back(pos, gate, emitted)


async def _cancel_old_raises() -> None:
    async with _env() as (s, st, pos, gate, emitted):
        gate.cancel_raises = True
        out = await _run(s, st)
        assert out["skipped"] == 1
        assert [c[0] for c in gate.calls] == ["cancel"]
        assert pos.protection_order_id == OLD_ID
        _assert_rolled_back(pos, gate, emitted)


async def _dry_run_simulated() -> None:
    async with _env("DRY_RUN") as (s, st, pos, gate, emitted):
        out = await _run(s, st)
        assert out["tightened"] == 1, out
        assert gate.calls == []  # Dry-Run never touches the exchange
        assert pos.stop_loss_price == NEW_STOP
        assert str(pos.protection_order_id).startswith("dry-nt-")


async def _never_loosens() -> None:
    async with _env() as (s, st, pos, gate, emitted):
        pos.stop_loss_price = Decimal("99.5")  # already tighter than ATR candidate (99)
        bus.hard_stops[pos.id].stop_price = Decimal("99.5")
        await s.commit()
        out = await _run(s, st)
        assert out["tightened"] == 0 and gate.calls == [], (out, gate.calls)
        assert pos.stop_loss_price == Decimal("99.5")


# pytest entry points ------------------------------------------------------------------
def test_happy_path_tightens_with_local_protection():
    asyncio.run(_happy())


def test_place_rejected_rolls_back():
    asyncio.run(_place_rejected_rolls_back())


def test_place_timeout_3s_rolls_back():
    asyncio.run(_place_timeout_3s_rolls_back())


def test_place_exception_rolls_back():
    asyncio.run(_place_exception_rolls_back())


def test_rollback_also_fails_flags_reconciliation():
    asyncio.run(_rollback_also_fails())


def test_cancel_old_fails_no_duplicate_stop():
    asyncio.run(_cancel_old_fails_no_duplicate())


def test_cancel_old_raises():
    asyncio.run(_cancel_old_raises())


def test_dry_run_simulated():
    asyncio.run(_dry_run_simulated())


def test_never_loosens():
    asyncio.run(_never_loosens())


if __name__ == "__main__":
    import sys

    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                import traceback

                print("FAIL", name, repr(exc))
                traceback.print_exc()
    sys.exit(1 if failed else 0)
