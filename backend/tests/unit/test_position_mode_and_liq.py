"""Regression tests from the 2026-12-07 Testnet liq probe (docs/Gate-v1.0.9-防爆仓专项.md §23.14)."""
from __future__ import annotations

from decimal import Decimal

from app.core.gate_client import parse_pos_margin_mode


def test_isolated_position_with_high_cross_limit_is_isolated():
    # Real testnet payload: isolated 10x, cross_leverage_limit still reports 125.
    p = {"leverage": "10", "cross_leverage_limit": "125", "pos_margin_mode": "isolated"}
    assert parse_pos_margin_mode(p) == "isolated"


def test_isolated_fallback_without_explicit_field_uses_leverage():
    assert parse_pos_margin_mode({"leverage": "10", "cross_leverage_limit": "125"}) == "isolated"


def test_cross_position_has_zero_leverage():
    assert parse_pos_margin_mode({"leverage": "0", "cross_leverage_limit": "20"}) == "cross"
    assert parse_pos_margin_mode({"leverage": "0", "pos_margin_mode": "cross"}) == "cross"


def test_missing_fields_default_cross():
    assert parse_pos_margin_mode({}) == "cross"


def test_isolated_liq_from_position_margin_matches_testnet():
    """Testnet 2-contract long, 10x isolated: margin-based formula reproduces exchange liq within 0.01%."""
    entry = Decimal("47742.9")
    qty_btc = Decimal("0.0002")  # 2 contracts x quanto 0.0001
    margin = Decimal("0.96219")  # position.margin
    maint = Decimal("0.04536345")  # position.maintenance_margin
    mark = Decimal("47751")
    exchange_liq = Decimal("43137.71")
    rate = maint / (qty_btc * mark)  # effective maintenance rate (not position.maintenance_rate)
    liq = (entry * qty_btc - margin) / (qty_btc * (1 - rate))
    assert abs(liq - exchange_liq) / exchange_liq < Decimal("0.0001")
