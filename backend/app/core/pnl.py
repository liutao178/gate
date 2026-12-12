"""Pure helpers: PnL math, trading-day boundaries, equity-peak tracking."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional
from zoneinfo import ZoneInfo

from app.core.clock import utcnow

ZERO = Decimal("0")


def compute_pnl(
    side: str,
    entry_price: Decimal,
    exit_price: Decimal,
    quantity: Decimal,
    multiplier: Decimal = Decimal("1"),
    fee: Decimal = ZERO,
) -> Decimal:
    """USDT-margined linear contract PnL = (exit - entry) * qty * multiplier (sign by side) - fee."""
    entry = Decimal(str(entry_price))
    exit_ = Decimal(str(exit_price))
    qty = Decimal(str(quantity))
    mult = Decimal(str(multiplier or 1))
    diff = (exit_ - entry) if str(side).upper() == "LONG" else (entry - exit_)
    return diff * qty * mult - Decimal(str(fee or 0))


def trading_day_start_utc(tz_name: Optional[str], now_utc: Optional[datetime] = None) -> datetime:
    """Start of the current *trading day* (in `tz_name`) expressed as naive UTC (DB convention)."""
    now = now_utc or utcnow()
    try:
        tz = ZoneInfo(tz_name or "UTC")
    except Exception:  # noqa: BLE001
        tz = ZoneInfo("UTC")
    local_now = now.replace(tzinfo=timezone.utc).astimezone(tz)
    local_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    return local_start.astimezone(timezone.utc).replace(tzinfo=None)


def trading_day_key(tz_name: Optional[str], now_utc: Optional[datetime] = None) -> str:
    now = now_utc or utcnow()
    try:
        tz = ZoneInfo(tz_name or "UTC")
    except Exception:  # noqa: BLE001
        tz = ZoneInfo("UTC")
    return now.replace(tzinfo=timezone.utc).astimezone(tz).date().isoformat()


def settings_day_start(settings: Any, now_utc: Optional[datetime] = None) -> datetime:
    return trading_day_start_utc(getattr(settings, "trading_day_timezone", None), now_utc)


def update_equity_peak(settings: Any, equity: Optional[Decimal] = None) -> Decimal:
    """Ratchet `settings.equity_peak_usdt` up to the current equity; returns the peak."""
    eq = Decimal(str(equity if equity is not None else (settings.account_equity_usdt or 0)))
    peak = settings.equity_peak_usdt
    peak_d = Decimal(str(peak)) if peak is not None else ZERO
    if peak_d <= 0 or eq > peak_d:
        settings.equity_peak_usdt = eq
        return eq
    return peak_d


def drawdown_pct(settings: Any) -> Decimal:
    eq = Decimal(str(settings.account_equity_usdt or 0))
    peak = Decimal(str(settings.equity_peak_usdt)) if settings.equity_peak_usdt is not None else eq
    peak = max(peak, eq)
    if peak <= 0:
        return ZERO
    return (peak - eq) / peak


def evaluate_margin(settings: Any, acct: dict) -> tuple[str, Optional[float]]:
    """Map an exchange account snapshot to OK / WARN / REDUCE / LOW_AVAILABLE.

    margin_ratio = equity / maintenance_margin  (higher is safer; compared with margin_ratio_warn / _reduce)
    LOW_AVAILABLE: available / equity < min_margin_ratio
    Missing fields => "OK" (cannot judge; never invent a block).
    """
    equity = acct.get("equity")
    maint = acct.get("maintenance_margin")
    avail = acct.get("available")
    ratio: Optional[float] = None
    state = "OK"
    if equity is not None and maint is not None and maint > 0:
        ratio = float(equity / maint)
        if ratio < float(settings.margin_ratio_reduce or 0):
            state = "REDUCE"
        elif ratio < float(settings.margin_ratio_warn or 0):
            state = "WARN"
    if state != "REDUCE" and equity is not None and equity > 0 and avail is not None:
        min_ratio = Decimal(str(getattr(settings, "min_margin_ratio", None) or 0))
        if min_ratio > 0 and (avail / equity) < min_ratio:
            # only meaningful when there is something to protect (positions hold margin)
            if acct.get("position_margin", Decimal("0")) > 0 or (maint is not None and maint > 0):
                state = "LOW_AVAILABLE"
    return state, ratio


__all__ = [
    "evaluate_margin",
    "compute_pnl",
    "trading_day_start_utc",
    "trading_day_key",
    "settings_day_start",
    "update_equity_peak",
    "drawdown_pct",
    "timedelta",
]
