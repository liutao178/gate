"""Adoption / re-arm must never leave a position unprotected.

On 2026-12-14 a TESTNET entry filled, the exchange protection order was rejected, and the resulting
position ended up:
  * `RECONCILIATION_REQUIRED` (so the old `if pos.status == "OPEN"` guard skipped the local stop),
  * with no `PositionStop` row,
  * absent from `bus.hard_stops` (which is what `stop_monitor` scans every 200ms),
  * with no P0 alert.

Net effect: a real position with zero protection and no signal to the operator. These tests pin the
two guarantees that fix it:
  1. re-arm failure is loud (P0), keeps the position locally protected, and reports drift;
  2. registering a local stop never depends on `status`.
"""
from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from app.core import reconciler as rec_mod
from app.core.gate_client import gate_client
from app.core.notifier import notifier
from app.core.shared_bus import bus


def _pos(**kw: Any) -> SimpleNamespace:
    base = {
        "id": 42,
        "symbol": "ETH_USDT",
        "side": "LONG",
        "quantity": Decimal("1"),
        "stop_loss_price": Decimal("1470.25"),
        "take_profit_price": None,
        "stop_trigger_price_type": "MARK",
        "stop_version": 1,
        "protection_order_id": None,
        "protection_expiration": 604800,
        "status": "OPEN",
    }
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture()
def captured():
    emitted: list[dict[str, Any]] = []
    original = notifier.emit

    async def fake(**kw: Any) -> None:
        emitted.append(kw)

    notifier.emit = fake  # type: ignore[method-assign]
    try:
        yield emitted
    finally:
        notifier.emit = original  # type: ignore[method-assign]


async def test_rearm_failure_raises_a_p0_and_keeps_a_local_stop(captured):
    pos = _pos()

    async def boom(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise RuntimeError("Gate HTTP 400 POST /futures/usdt/price_orders: INCREASE_POSITION")

    original = gate_client.place_price_order
    gate_client.place_price_order = boom  # type: ignore[method-assign]
    try:
        drift = await rec_mod.reconciler._rearm_stop_if_missing(None, SimpleNamespace(), pos, [])
    finally:
        gate_client.place_price_order = original  # type: ignore[method-assign]

    assert drift is True, "protection missing → reconcile must not report clean"
    assert pos.status == "RECONCILIATION_REQUIRED"
    # The important part: local protection exists even though the exchange refused.
    assert pos.id in bus.hard_stops
    assert bus.hard_stops[pos.id].stop_price == Decimal("1470.25")

    keys = [e["event_key"] for e in captured]
    assert keys == ["MISSING_STOP"]
    assert captured[0]["level"] == "P0"
    assert "INCREASE_POSITION" in captured[0]["message"]


async def test_rearm_failure_returns_instead_of_aborting_the_run(captured):
    """A raise here used to escape `_reconcile_loop` and silently stop all reconciliation."""
    pos = _pos()

    async def boom(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise ConnectionError("network down")

    original = gate_client.place_price_order
    gate_client.place_price_order = boom  # type: ignore[method-assign]
    try:
        drift = await rec_mod.reconciler._rearm_stop_if_missing(None, SimpleNamespace(), pos, [])
    finally:
        gate_client.place_price_order = original  # type: ignore[method-assign]

    assert drift is True
    assert "ConnectionError" in str(captured[0]["message"])


def test_local_stop_is_registered_regardless_of_status():
    for status in ("OPEN", "RECONCILIATION_REQUIRED", "CLOSING"):
        bus.hard_stops.clear()
        rec_mod.reconciler._register_local_stop(_pos(status=status))
        assert 42 in bus.hard_stops, f"status={status} skipped the local stop"


def test_local_stop_skips_positions_without_a_stop_price_or_id():
    bus.hard_stops.clear()
    rec_mod.reconciler._register_local_stop(_pos(stop_loss_price=None))
    rec_mod.reconciler._register_local_stop(_pos(id=None))
    assert bus.hard_stops == {}
