"""Unit checks for RiskGuard reject codes and AI clamp helpers."""

from decimal import Decimal

import pytest

from app.core.openai_agent import _clamp_decision, _stop_constraints
from app.models import SystemSetting
from app.schemas import AgentDecisionSchema


def test_stop_constraints_use_inward_rounding_and_configured_limits():
    settings = SystemSetting()
    limits = _stop_constraints(settings, {"close": 45438.5, "atr": 1243.042857142858})
    assert limits["adjusted_sl_atr_range"] == [1.0, 1.8277]
    settings.min_stop_distance_pct = Decimal("0.004")
    settings.max_stop_distance_pct = Decimal("0.009")
    limits = _stop_constraints(settings, {"close": 100, "atr": 0.3})
    assert limits["adjusted_sl_atr_range"] == [1.3334, 2.5]


@pytest.mark.parametrize("atr", [None, 0, -1, "NaN", 0.01, 6])
def test_unavailable_or_infeasible_stop_range(atr):
    limits = _stop_constraints(SystemSetting(), {"close": 100, "atr": atr})
    assert limits["adjusted_sl_atr_range"] is None


def test_clamp_sl_tp():
    d = AgentDecisionSchema(
        approve=True,
        confidence=0.5,
        adjusted_sl_atr=0.8,
        adjusted_tp_atr=1.2,
        reasoning="x",
    )
    c = _clamp_decision(d)
    assert c.adjusted_sl_atr == 1.0
    assert c.adjusted_tp_atr == 1.5

    d2 = AgentDecisionSchema(
        approve=True,
        confidence=0.5,
        adjusted_sl_atr=3.0,
        adjusted_tp_atr=6.0,
        reasoning="x",
    )
    c2 = _clamp_decision(d2)
    assert c2.adjusted_sl_atr == 2.5
    assert c2.adjusted_tp_atr == 6.0


def test_gate_api_map_trail_disabled():
    from app.core.gate_api_map import FeatureDisabledError, to_price_type

    try:
        to_price_type("TRAIL", "LAST")
        raised = False
    except FeatureDisabledError:
        raised = True
    assert raised is True
