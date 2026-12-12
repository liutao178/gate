"""Order fill parsing regression (Testnet 2026-12-07).

Gate returns `size` SIGNED (negative for shorts) and a market IOC always ends `status=finished`;
`left` / `finish_as` tell whether it really filled.
"""
from __future__ import annotations

from decimal import Decimal

from app.core.gate_client import gate_client

parse = gate_client.parse_order_fill


def test_short_entry_filled_quantity_is_unsigned():
    # Real testnet payload (short entry): size -1500, left 0.
    r = parse({"status": "finished", "finish_as": "filled", "size": -1500, "left": 0}, Decimal("1500"))
    assert r["filled"] == Decimal("1500")
    assert r["fully_filled"] is True
    assert r["ioc_short_fill"] is False


def test_long_close_full_fill():
    r = parse({"status": "finished", "finish_as": "filled", "size": -3000, "left": 0}, Decimal("3000"))
    assert r["filled"] == Decimal("3000") and r["fully_filled"] is True


def test_ioc_partial_fill_is_flagged():
    r = parse({"status": "finished", "finish_as": "ioc", "size": -2793, "left": -83}, Decimal("2793"))
    assert r["filled"] == Decimal("2710")
    assert r["left"] == Decimal("83")
    assert r["fully_filled"] is False
    assert r["ioc_short_fill"] is True


def test_reduce_only_larger_than_position_is_not_flagged():
    # A reduce-only close bigger than what exists closes everything that exists; do not treat as failure.
    r = parse({"status": "finished", "finish_as": "reduce_only", "size": -100, "left": -20}, Decimal("100"))
    assert r["filled"] == Decimal("80")
    assert r["ioc_short_fill"] is False


def test_open_gtc_order_is_not_finished():
    r = parse({"status": "open", "size": -10, "left": -10}, Decimal("10"))
    assert r["finished"] is False
    assert r["filled"] == Decimal("0")


def test_missing_payload_falls_back_to_requested():
    r = parse(None, Decimal("5"))
    assert r["filled"] == Decimal("5") and r["finished"] is False


# --- Real Testnet payloads captured by scripts/testnet_partial_fill_probe.py (2026-12-12) ---------
# A reduce-only SELL LIMIT IOC priced at the best bid, sized above that level:
#   {"status": "finished", "finish_as": "ioc", "size": -20, "left": -10, "fill_price": "47531.1"}
#   -> 20 asked, 10 executed, 10 left. Note `left` is SIGNED too.


def test_real_partial_ioc_payload_from_probe():
    r = parse(
        {"status": "finished", "finish_as": "ioc", "size": -20, "left": -10, "fill_price": "47531.1"},
        Decimal("20"),
    )
    assert r["filled"] == Decimal("10")
    assert r["left"] == Decimal("10")
    assert r["ioc_short_fill"] is True
    assert r["fully_filled"] is False


def test_real_zero_fill_ioc_payload_from_probe():
    # Unreachable limit price: the whole size comes back untouched.
    r = parse({"status": "finished", "finish_as": "ioc", "size": -190, "left": -190}, Decimal("190"))
    assert r["filled"] == Decimal("0")
    assert r["left"] == Decimal("190")
    assert r["ioc_short_fill"] is True
