from __future__ import annotations

"""Gate API enum/field mappings. Last verified against Gate docs: 2026-12-05."""


class PriceTypeMappingError(ValueError):
    pass


class FeatureDisabledError(ValueError):
    pass


# Ordinary conditional / plan orders only (v1.0.3)
CONDITIONAL_PRICE_TYPE = {
    "LAST": 0,
    "MARK": 1,
    "INDEX": 2,
}

# TrailOrder contrast table — NEVER use at runtime
TRAIL_PRICE_TYPE_CONTRAST = {
    "LAST": 1,
    "MARK": 3,
    "INDEX": 2,
}

POSITION_MODES = {"single", "dual", "dual_plus"}
POS_MARGIN_MODES = {"cross", "isolated"}
TIF_MAP = {
    "GTC": "gtc",
    "IOC": "ioc",
    "FOK": "fok",
    "POC": "poc",
}


def to_price_type(order_type: str, business_enum: str) -> int:
    ot = (order_type or "").upper()
    be = (business_enum or "").upper()
    if ot in {"TRAIL", "TRAILORDER", "TRACKING"}:
        raise FeatureDisabledError("TrailOrder is disabled in v1.0.3 (FEATURE_DISABLED)")
    if ot not in {"CONDITIONAL", "PRICE_ORDER", "PLAN"}:
        raise PriceTypeMappingError(f"Unsupported order_type for price_type mapping: {order_type}")
    if be not in CONDITIONAL_PRICE_TYPE:
        raise PriceTypeMappingError(f"Unsupported business price type: {business_enum}")
    value = CONDITIONAL_PRICE_TYPE[be]
    if value not in {0, 1, 2}:
        raise PriceTypeMappingError(f"Mapped price_type out of range: {value}")
    return value


def normalize_position_mode(value: str | None) -> str:
    v = (value or "single").lower()
    if v not in POSITION_MODES:
        raise ValueError(f"Unknown position_mode: {value}")
    return v


def normalize_pos_margin_mode(value: str | None) -> str:
    v = (value or "cross").lower()
    if v not in POS_MARGIN_MODES:
        raise ValueError(f"Unknown pos_margin_mode: {value}")
    return v


def to_tif(business_tif: str) -> str:
    key = (business_tif or "GTC").upper()
    if key == "FOK":
        raise FeatureDisabledError("FOK disabled in v1.0.3")
    if key == "POC":
        raise FeatureDisabledError("POC disabled in v1.0.3")
    if key not in TIF_MAP:
        raise ValueError(f"Unknown time_in_force: {business_tif}")
    return TIF_MAP[key]


def self_check() -> None:
    assert to_price_type("CONDITIONAL", "LAST") == 0
    assert to_price_type("CONDITIONAL", "MARK") == 1
    assert to_price_type("CONDITIONAL", "INDEX") == 2
    try:
        to_price_type("TRAIL", "LAST")
        raise AssertionError("TRAIL must fail")
    except FeatureDisabledError:
        pass


self_check()
