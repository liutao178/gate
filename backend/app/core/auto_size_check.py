from __future__ import annotations

"""
Gate conditional order auto_size verification helpers (PRD §9.1).
Checklist items must be confirmed on Testnet before Live reliance.
"""

from typing import Any


CHECKLIST = [
    {
        "id": "rule_semantics",
        "title": "条件单 rule 语义（多单止盈≥ / 止损≤）",
        "default_status": "UNVERIFIED",
    },
    {
        "id": "auto_size_values",
        "title": "auto_size 取值 close_long / close_short 与生效条件",
        "default_status": "UNVERIFIED",
    },
    {
        "id": "reduce_only_accept",
        "title": "条件单是否接受 reduceOnly",
        "default_status": "UNVERIFIED",
    },
    {
        "id": "expiration_unit",
        "title": "expiration 单位（秒）与过期行为",
        "default_status": "UNVERIFIED",
    },
    {
        "id": "sl_tp_combo",
        "title": "stop_profit / stop_loss 二选一还是可同时",
        "default_status": "UNVERIFIED",
    },
    {
        "id": "testnet_live_diff",
        "title": "Testnet 与 Live 字段差异",
        "default_status": "UNVERIFIED",
    },
]


def build_auto_size_payload(
    *,
    symbol: str,
    side: str,
    trigger_price: str,
    price_type: int = 1,
    rule: int,
    expiration: int = 86400,
) -> dict[str, Any]:
    """Payload shape used by GateClient.place_price_order(auto_size=True)."""
    auto = "close_long" if side == "LONG" else "close_short"
    return {
        "initial": {
            "contract": symbol,
            "size": 0,
            "price": "0",
            "tif": "ioc",
            "reduce_only": True,
            "auto_size": auto,
            "text": "t-autosize-check",
        },
        "trigger": {
            "strategy_type": 0,
            "price_type": price_type,
            "price": str(trigger_price),
            "rule": rule,
            "expiration": expiration,
        },
    }


def checklist_snapshot(overrides: dict[str, str] | None = None) -> list[dict[str, Any]]:
    overrides = overrides or {}
    out = []
    for item in CHECKLIST:
        out.append(
            {
                **item,
                "status": overrides.get(item["id"], item["default_status"]),
            }
        )
    return out
