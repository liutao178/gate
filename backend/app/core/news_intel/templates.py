from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any


def built_in_templates(now: datetime) -> list[dict[str, Any]]:
    """Reference-only A-grade templates for next ~60 days. FOMC comes from fed_fomc sync."""
    out: list[dict[str, Any]] = []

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
