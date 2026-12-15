"""Trigger prices must land on the contract's price tick.

Gate answers an off-tick `trigger.price` with `AUTO_INVALID_PARAM_TRIGGER_PRICE`
("price is not an integer multiple of a price unit"). On 2026-12-14 that rejected the take-profit
order of a TESTNET entry: ETH_USDT prices step by 0.05, the computed trigger was 1471.38.

`align_trigger_price` rounds *away* from the market (rule 1 `>=` up, rule 2 `<=` down) so the
trigger never lands on the wrong side and fires immediately.
"""
from __future__ import annotations

from decimal import Decimal

from app.core.gate_client import align_trigger_price

TICK = Decimal("0.05")


def test_trigger_is_rounded_onto_the_tick() -> None:
    for raw in ("1471.38", "1428.66", "1499.99", "1500.01"):
        price = Decimal(raw)
        for up in (True, False):
            out = align_trigger_price(price, TICK, up=up)
            assert (out / TICK) == (out / TICK).to_integral_value(), f"{raw} up={up} -> {out} is off-tick"


def test_rounding_goes_away_from_the_market() -> None:
    # LONG stop (rule 2, <=) floors; LONG take-profit (rule 1, >=) ceils.
    assert align_trigger_price(Decimal("1428.66"), TICK, up=False) == Decimal("1428.65")
    assert align_trigger_price(Decimal("1517.04"), TICK, up=True) == Decimal("1517.05")

    # Exact multiples are untouched (no drift from repeated alignment).
    assert align_trigger_price(Decimal("1466.15"), TICK, up=False) == Decimal("1466.15")
    assert align_trigger_price(Decimal("1466.15"), TICK, up=True) == Decimal("1466.15")


def test_missing_tick_leaves_the_price_alone() -> None:
    assert align_trigger_price(Decimal("1471.38"), Decimal("0"), up=True) == Decimal("1471.38")
    assert align_trigger_price(Decimal("0"), TICK, up=True) == Decimal("0")
