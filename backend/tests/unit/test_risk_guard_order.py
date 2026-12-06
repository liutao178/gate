"""Unit checks for RiskGuard reject codes and AI clamp helpers."""

from app.core.openai_agent import _clamp_decision
from app.schemas import AgentDecisionSchema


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
