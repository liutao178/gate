"""A close must cancel every conditional order the position spawned, not only the two recorded ids.

On 2026-12-14, after closing position #8 the exchange still held three `auto_size=close_long`
conditionals: the pair from the entry itself and a re-arm stop (`t-rsl-7`). Those ids are never
written back to `Position`, so the old id-only cancellation missed them — and the next long entry
would have been flattened by a stale stop at the old price.

The scan is prefix-based on the exchange's own `initial.text`:
  t-sl-<entry client id [:12]>, t-tp-<entry client id [:12]>, t-rsl-<position id>.
"""
from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from app.core import position_closer as pc
from app.core.gate_client import gate_client


def _entry_order(**kw: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "symbol": "ETH_USDT",
        "client_order_id": "t-gat-entry12345",
        "filled_quantity": Decimal("0"),
        "protection_json": {"stop_order_id": "901", "tp_order_id": "902"},
    }
    base.update(kw)
    return SimpleNamespace(**base)


async def test_cancel_entry_protection_cancels_the_pair(monkeypatch):
    cancelled: list[str] = []

    async def fake_open(_settings: Any, _symbol: str):
        return [
            ("901", "t-sl-t-gat-entry1"),
            ("902", "t-tp-t-gat-entry1"),
            ("903", "t-rsl-9"),  # belongs to a position, not this entry
        ]

    async def fake_cancel(_settings: Any, oid: str):
        cancelled.append(oid)
        return {"ok": True}

    monkeypatch.setattr(pc, "_open_conditional_orders", fake_open)
    monkeypatch.setattr(gate_client, "cancel_price_order", fake_cancel)

    failed = await pc.cancel_entry_protection(SimpleNamespace(execution_mode="TESTNET"), _entry_order())

    assert failed == []
    assert set(cancelled) == {"901", "902"}


async def test_cancel_entry_protection_keeps_them_when_partially_filled(monkeypatch):
    async def fail(*_a: Any, **_kw: Any):
        raise AssertionError("a partially filled entry protects a real position")

    monkeypatch.setattr(pc, "_open_conditional_orders", fail)

    out = await pc.cancel_entry_protection(
        SimpleNamespace(execution_mode="TESTNET"), _entry_order(filled_quantity=Decimal("13"))
    )

    assert out == []


async def test_cancel_entry_protection_dry_run_does_nothing(monkeypatch):
    async def fail(*_a: Any, **_kw: Any):
        raise AssertionError("DRY_RUN must not touch the exchange")

    monkeypatch.setattr(pc, "_open_conditional_orders", fail)

    assert (
        await pc.cancel_entry_protection(SimpleNamespace(execution_mode="DRY_RUN"), _entry_order())
        == []
    )


def _pos(**kw: Any) -> SimpleNamespace:
    base = {
        "id": 8,
        "symbol": "ETH_USDT",
        "protection_order_id": "111",
        "take_profit_order_id": "222",
        "entry_order_id": "t-gat-abcdef1234",
    }
    base.update(kw)
    return SimpleNamespace(**base)


async def test_prefix_scan_cancels_the_pair_and_a_rearm_stop(monkeypatch):
    cancelled: list[str] = []

    async def fake_open(_settings: Any, _symbol: str):
        if cancelled:
            return [("666", "t-rsl-80")]
        return [
            ("666", "t-rsl-80"),
            ("111", "t-sl-t-gat-abcdef"),   # recorded stop
            ("222", "t-tp-t-gat-abcdef"),   # recorded tp
            ("333", "t-rsl-8"),             # re-arm, never recorded
            ("444", "t-sl-t-gat-999999"),   # another position's order
            ("555", "something-foreign"),
        ]

    async def fake_cancel(_settings: Any, oid: str):
        cancelled.append(oid)
        return {"ok": True}

    monkeypatch.setattr(pc, "_open_conditional_orders", fake_open)
    monkeypatch.setattr(gate_client, "cancel_price_order", fake_cancel)

    failed = await pc.cancel_residual_protection(SimpleNamespace(execution_mode="TESTNET"), _pos())

    assert failed == []
    assert set(cancelled) == {"111", "222", "333"}, cancelled


async def test_skip_ids_are_never_cancelled(monkeypatch):
    cancelled: list[str] = []

    async def fake_open(_settings: Any, _symbol: str):
        return [("333", "t-rsl-8")]

    async def fake_cancel(_settings: Any, oid: str):
        cancelled.append(oid)
        return {"ok": True}

    monkeypatch.setattr(pc, "_open_conditional_orders", fake_open)
    monkeypatch.setattr(gate_client, "cancel_price_order", fake_cancel)

    await pc.cancel_residual_protection(
        SimpleNamespace(execution_mode="TESTNET"), _pos(), skip_ids={"111", "222", "333"}
    )

    assert cancelled == [], "a triggered order (or anything skipped) must not be cancelled"


async def test_dry_run_does_nothing(monkeypatch):
    async def fail(*_a: Any, **_kw: Any):
        raise AssertionError("DRY_RUN must not touch the exchange")

    monkeypatch.setattr(pc, "_open_conditional_orders", fail)

    assert await pc.cancel_residual_protection(SimpleNamespace(execution_mode="DRY_RUN"), _pos()) == []
