from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any


def _next_weekday(after: datetime, weekday: int) -> datetime:
    """weekday: Mon=0 ... Sun=6"""
    days = (weekday - after.weekday()) % 7
    if days == 0:
        days = 7
    return (after + timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)


def built_in_templates(now: datetime) -> list[dict[str, Any]]:
    """Reference-only A-grade templates for next ~60 days. Overridden by CSV import."""
    out: list[dict[str, Any]] = []

    # Approximate next FOMC: first Wednesday of next month-ish — reference only.
    # Use a deterministic placeholder: next Wednesday 19:00 UTC (~03:00 CST winter).
    decision = _next_weekday(now, 2).replace(hour=19, minute=0)
    if decision <= now:
        decision = decision + timedelta(days=7)
    press = decision + timedelta(minutes=30)
    out.append(
        {
            "external_id": f"tmpl-fomc-{decision.date().isoformat()}",
            "source": "template",
            "title": "FOMC_DAY Rate Decision + Press Conference",
            "country": "US",
            "category": "FED",
            "severity": "A",
            "scope": "ALL",
            "symbols_json": None,
            "decision_at": decision,
            "press_at": press,
            "scheduled_at": decision,
            "timezone": "UTC",
            "source_url": "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm",
            "reference_only": True,
        }
    )

    # Next NFP: first Friday of next month 13:30 UTC
    first = now.replace(day=1, hour=13, minute=30, second=0, microsecond=0)
    if now.month == 12:
        month_start = first.replace(year=now.year + 1, month=1)
    else:
        month_start = first.replace(month=now.month + 1)
    # find first Friday
    nfp = month_start
    while nfp.weekday() != 4:
        nfp += timedelta(days=1)
    nfp = nfp.replace(hour=13, minute=30)
    out.append(
        {
            "external_id": f"tmpl-nfp-{nfp.date().isoformat()}",
            "source": "template",
            "title": "Non-Farm Payrolls (NFP)",
            "country": "US",
            "category": "MACRO_DATA",
            "severity": "A",
            "scope": "ALL",
            "decision_at": None,
            "press_at": None,
            "scheduled_at": nfp,
            "timezone": "UTC",
            "source_url": "https://www.bls.gov/news.release/empsit.toc.htm",
            "reference_only": True,
        }
    )

    # CPI placeholder: ~mid-month 13:30 UTC next occurrence
    cpi = now.replace(day=15, hour=13, minute=30, second=0, microsecond=0)
    if cpi <= now:
        if now.month == 12:
            cpi = cpi.replace(year=now.year + 1, month=1)
        else:
            cpi = cpi.replace(month=now.month + 1)
    out.append(
        {
            "external_id": f"tmpl-cpi-{cpi.date().isoformat()}",
            "source": "template",
            "title": "CPI / Core CPI",
            "country": "US",
            "category": "MACRO_DATA",
            "severity": "A",
            "scope": "ALL",
            "scheduled_at": cpi,
            "timezone": "UTC",
            "source_url": "https://www.bls.gov/cpi/",
            "reference_only": True,
        }
    )
    return out
