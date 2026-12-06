from __future__ import annotations

"""Order ownership / kind for NewsIntel cancel path (Gate-v1.0.8 §5.4).

UNKNOWN safety rationale:
- Mis-cancelling a protective order → naked position (unbounded risk)
- Missing an entry cancel → window may fill one entry (bounded by per-trade risk)
Therefore UNKNOWN is never cancelled; instead local stop takeover + P0 alert.
"""

from typing import Any, Literal, Optional

OrderClass = Literal["SYSTEM_ENTRY", "SYSTEM_PROTECT", "FOREIGN", "UNKNOWN"]
# legacy alias used by older call sites
OrderKind = Literal["entry", "protective", "unknown", "foreign"]


def classify_order(
    order: dict[str, Any],
    *,
    protection_order_ids: Optional[set[str]] = None,
    has_intent: bool | None = None,
) -> OrderKind:
    """Legacy 3-way kind used by cancel loops (maps from OrderClass)."""
    cls = classify_order_class(order, protection_order_ids=protection_order_ids, has_intent=has_intent)
    if cls == "SYSTEM_ENTRY":
        return "entry"
    if cls == "SYSTEM_PROTECT":
        return "protective"
    if cls == "FOREIGN":
        return "foreign"
    return "unknown"


def classify_order_class(
    order: dict[str, Any],
    *,
    protection_order_ids: Optional[set[str]] = None,
    has_intent: bool | None = None,
) -> OrderClass:
    """Four-way ownership class (v1.0.8)."""
    protection_order_ids = protection_order_ids or set()

    reduce_only = order.get("reduce_only")
    if reduce_only is None:
        reduce_only = order.get("reduceOnly")
    if reduce_only in (True, 1, "1", "true", "True"):
        return "SYSTEM_PROTECT"

    auto_size = order.get("auto_size") or order.get("autoSize")
    if isinstance(auto_size, str) and auto_size.lower() in {"close_long", "close_short"}:
        return "SYSTEM_PROTECT"

    oid = str(order.get("id") or order.get("exchange_order_id") or "")
    coid = str(order.get("text") or order.get("client_order_id") or order.get("clientOrderId") or "")
    if oid and oid in protection_order_ids:
        return "SYSTEM_PROTECT"
    if coid and coid in protection_order_ids:
        return "SYSTEM_PROTECT"

    # Explicit FOREIGN when caller looked up intents and found none
    if has_intent is False:
        return "FOREIGN"

    if order.get("_local_db"):
        if order.get("reduce_only"):
            return "SYSTEM_PROTECT"
        status = str(order.get("status") or "")
        if status in {"CREATED", "SUBMITTED", "ACKNOWLEDGED", "PARTIAL", "OPEN"}:
            return "SYSTEM_ENTRY"
        return "UNKNOWN"

    if "size" in order or "contract" in order or order.get("status") == "open":
        size = order.get("size")
        try:
            if size is not None and int(size) == 0 and auto_size:
                return "SYSTEM_PROTECT"
        except Exception:
            pass
        # Remote open order: if intent known → system entry; else foreign if has_intent False already handled
        if has_intent is True:
            return "SYSTEM_ENTRY"
        if has_intent is None:
            # Without intent lookup, treat as entry for Dry-Run safety of system books;
            # live cancel path should pass has_intent.
            return "SYSTEM_ENTRY"
        return "FOREIGN"

    return "UNKNOWN"
