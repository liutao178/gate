from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

from app.core.news_intel.defaults import SEVERITY_RANK
from app.core.shared_bus import bus


@dataclass
class NewsConstraints:
    block_new_entries: bool = False
    cancel_open_orders: bool = False
    max_leverage: float | None = None
    max_notional_multiple: float | None = None
    slippage_guard: bool = False
    window_id: str | None = None
    scope_symbols: list[str] | None = None
    lease_expires_at: datetime | None = None
    lease_expired: bool = False
    data_trust: str = "OK"
    phase: str = "IDLE"
    reason: str = "OK"
    details: dict[str, Any] = field(default_factory=dict)


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", ""))
    except Exception:
        return None


def get_news_constraints(symbol: str, now: datetime, *, order_is_market: bool = False) -> NewsConstraints:
    """Hot-path read: memory only, never raises to caller with uncaught exception."""
    try:
        state = bus.news_intel or {}
        enabled = bool(state.get("enabled", True))
        if not enabled:
            return NewsConstraints(reason="DISABLED", data_trust=str(state.get("data_trust") or "OK"))

        enforce = bool(state.get("constraints_meta", {}).get("enforce_risk", True))
        # recovery_fail_closed always enforces regardless of enforce_risk
        recovery_lock = bool(state.get("recovery_fail_closed"))
        data_trust = str(state.get("data_trust") or "OK")
        phase = str(state.get("phase") or "IDLE")
        lease_expired = bool(state.get("lease_expired"))
        lease_at = _parse_dt(state.get("lease_expires_at"))
        if lease_at and now > lease_at:
            lease_expired = True
            state["lease_expired"] = True

        c = state.get("constraints") or {}
        symbols = list(state.get("symbols") or [])
        in_scope = (not symbols) or (symbol in symbols)

        # Fail-safe: recovery failure
        if recovery_lock:
            return NewsConstraints(
                block_new_entries=True,
                window_id=state.get("window_id"),
                scope_symbols=symbols or None,
                lease_expires_at=lease_at,
                lease_expired=lease_expired,
                data_trust=data_trust,
                phase=phase,
                reason="NEWS_RECOVERY_FAIL_CLOSED",
            )

        # Lease expired: keep last snapshot (do not silently allow)
        if lease_expired and (c.get("block_new_entries") or phase in {"IN_WINDOW", "COOLDOWN", "ALERTING"}):
            if in_scope:
                return NewsConstraints(
                    block_new_entries=True,
                    cancel_open_orders=bool(c.get("cancel_open_orders")),
                    max_leverage=c.get("max_leverage"),
                    slippage_guard=bool(c.get("slippage_guard")),
                    window_id=state.get("window_id"),
                    scope_symbols=symbols or None,
                    lease_expires_at=lease_at,
                    lease_expired=True,
                    data_trust=data_trust,
                    phase=phase,
                    reason="NEWS_LEASE_EXPIRED",
                )

        if not enforce and not recovery_lock:
            # P1-7: enforce_risk=false → alert only; all defensive actions off
            return NewsConstraints(
                block_new_entries=False,
                cancel_open_orders=False,
                max_leverage=None,
                slippage_guard=False,
                window_id=state.get("window_id"),
                scope_symbols=symbols or None,
                lease_expires_at=lease_at,
                lease_expired=lease_expired,
                data_trust=data_trust,
                phase="ALERT ONLY" if phase not in {"IDLE", "CLOSED", None, ""} else phase,
                reason="ENFORCE_OFF",
            )

        # UNAVAILABLE with no active window: optional fail_closed
        fail_closed = bool(state.get("constraints_meta", {}).get("fail_closed", False))
        if data_trust == "UNAVAILABLE" and phase in {"IDLE", "CLOSED"} and fail_closed:
            return NewsConstraints(
                block_new_entries=True,
                data_trust=data_trust,
                phase=phase,
                reason="NEWS_TRUST_FAIL_CLOSED",
            )

        if not in_scope:
            return NewsConstraints(
                data_trust=data_trust,
                phase=phase,
                lease_expires_at=lease_at,
                lease_expired=lease_expired,
                reason="OUT_OF_SCOPE",
            )

        block = bool(c.get("block_new_entries"))
        slip = bool(c.get("slippage_guard"))
        if slip and order_is_market and phase in {"IN_WINDOW", "ALERTING"}:
            # slippage_guard also active in near-publish band via phase/flags
            block = True

        if block or (c.get("max_leverage") is not None):
            reason = "NEWS_WINDOW_BLOCK" if block else "NEWS_LEVERAGE_CAP"
            return NewsConstraints(
                block_new_entries=block,
                cancel_open_orders=bool(c.get("cancel_open_orders")),
                max_leverage=float(c["max_leverage"]) if c.get("max_leverage") is not None else None,
                max_notional_multiple=c.get("max_notional_multiple"),
                slippage_guard=slip,
                window_id=state.get("window_id"),
                scope_symbols=symbols or None,
                lease_expires_at=lease_at,
                lease_expired=lease_expired,
                data_trust=data_trust,
                phase=phase,
                reason=reason,
            )

        return NewsConstraints(
            data_trust=data_trust,
            phase=phase,
            lease_expires_at=lease_at,
            lease_expired=lease_expired,
            window_id=state.get("window_id"),
            scope_symbols=symbols or None,
            reason="OK",
        )
    except Exception as exc:  # noqa: BLE001
        return NewsConstraints(block_new_entries=True, reason="NEWS_BRIDGE_ERROR", details={"error": str(exc)})


def severity_at_least(severity: str, minimum: str) -> bool:
    return SEVERITY_RANK.get(severity, 0) >= SEVERITY_RANK.get(minimum, 0)
