from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Optional


ACTION_RANK = {"none": 0, "tighten": 1, "reduce": 2}


@dataclass
class ConstraintSlice:
    """One window/cooldown contribution to the merge engine."""

    window_id: str
    kind: str  # IN_WINDOW | COOLDOWN | ALERTING
    severity: str
    block_new_entries: bool = False
    cancel_open_orders: bool = False
    slippage_guard: bool = False
    max_leverage: float | None = None
    position_action: str = "none"
    lease_expires_at: datetime | None = None
    symbols: list[str] = field(default_factory=list)
    source: str = ""


@dataclass
class MergedConstraints:
    block_new_entries: bool = False
    cancel_open_orders: bool = False
    slippage_guard: bool = False
    max_leverage: float | None = None
    position_action: str = "none"
    window_id: str | None = None
    lease_expires_at: datetime | None = None
    sources: list[str] = field(default_factory=list)
    display_phase: str = "IDLE"
    details: dict[str, Any] = field(default_factory=dict)

    def as_bus_constraints(self) -> dict[str, Any]:
        return {
            "block_new_entries": self.block_new_entries,
            "cancel_open_orders": self.cancel_open_orders,
            "max_leverage": self.max_leverage,
            "max_notional_multiple": None,
            "slippage_guard": self.slippage_guard,
            "position_action": self.position_action,
        }


def strictest_action(actions: Iterable[str]) -> str:
    best = "none"
    best_rank = 0
    for a in actions:
        key = (a or "none").lower()
        rank = ACTION_RANK.get(key, 0)
        if rank > best_rank:
            best_rank = rank
            best = key
    return best


def display_phase_for(kinds: Iterable[str]) -> str:
    """UI only — never used for risk decisions."""
    s = set(kinds)
    if "IN_WINDOW" in s:
        return "IN_WINDOW"
    if "COOLDOWN" in s:
        return "COOLDOWN"
    if "ALERTING" in s:
        return "ALERTING"
    return "IDLE"


def merge_constraints(active: list[ConstraintSlice]) -> MergedConstraints:
    """Take the stricter of every overlapping constraint.

    Rules:
    - block OR-ed; cancel OR-ed; slippage OR-ed
    - max_leverage = min of caps (lower = stricter)
    - position_action: none < tighten < reduce
    - COOLDOWN slices must pass position_action=none (caller responsibility)
    """
    if not active:
        return MergedConstraints()

    levers = [c.max_leverage for c in active if c.max_leverage is not None]
    leases = [c.lease_expires_at for c in active if c.lease_expires_at is not None]
    sources = [c.source or c.window_id for c in active]

    return MergedConstraints(
        block_new_entries=any(c.block_new_entries for c in active),
        cancel_open_orders=any(c.cancel_open_orders for c in active),
        slippage_guard=any(c.slippage_guard for c in active),
        max_leverage=min(levers) if levers else None,
        position_action=strictest_action(c.position_action for c in active),
        window_id=active[0].window_id,
        lease_expires_at=min(leases) if leases else None,
        sources=sources,
        display_phase=display_phase_for(c.kind for c in active),
        details={
            "slice_count": len(active),
            "severities": [c.severity for c in active],
            "kinds": [c.kind for c in active],
        },
    )


def slice_from_rules(
    *,
    window_id: str,
    kind: str,
    severity: str,
    rules: dict[str, Any],
    lease_expires_at: Optional[datetime] = None,
    symbols: list[str] | None = None,
) -> ConstraintSlice:
    return ConstraintSlice(
        window_id=window_id,
        kind=kind,
        severity=severity,
        block_new_entries=bool(rules.get("block_new_entries")),
        cancel_open_orders=bool(rules.get("cancel_open_orders")),
        slippage_guard=bool(rules.get("slippage_guard")),
        max_leverage=float(rules["max_leverage"]) if rules.get("max_leverage") is not None else None,
        position_action=str(rules.get("position_action") or "none"),
        lease_expires_at=lease_expires_at,
        symbols=list(symbols or []),
        source=window_id,
    )
