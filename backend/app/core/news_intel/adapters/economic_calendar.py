"""ForexFactory weekly economic calendar -> `NiCalendarEvent`.

Why this source: `adapters/fomc_calendar.py` already pulls the FOMC meeting table from
federalreserve.gov, but the **macro data releases** (CPI / NFP / PCE / GDP / Retail Sales / Claims)
have no real source at all — only the three approximate templates in `templates.py`. Official
statistics sites (BLS `bls.ics`) and large media (The Block) sit behind Akamai / Cloudflare IP
blocks on this machine, exactly like the CME FedWatch probe that had to be deleted (CLAUDE.md §6):
retrying with another User-Agent only burns the IP. So do not add a scraper for them.

ForexFactory's public weekly JSON is one request for the whole week, free and keyless. It is a
community mirror, not an official API — pull it hourly at most (that is already what
`calendar_poll_min` does) and let it be one source among several.

Filtering matters more than fetching here. Every A window blocks new entries and every B window caps
leverage, so importing all 100+ weekly rows ("German Factory Orders", speeches, holidays) would
produce dozens of windows a day — i.e. a permanent COOLDOWN. Kept:

  * `country == "USD"`
  * `impact` High -> severity A, Medium -> severity B
  * a release-family whitelist (CPI / PPI / PCE / NFP / GDP / Retail Sales / Unemployment Claims)
  * dropped: the FOMC cluster, because `fomc_calendar` owns it (duplicate windows otherwise)

An event id is `ff:<FAMILY>:<YYYYmmddHHMM>` in UTC: stable across weeks, collapses the `m/m` + `y/y`
variants of one release, and survives a title edit.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.news_intel.calendar_sync import _touch_health, upsert_event
from app.models import NiCalendarEvent

logger = logging.getLogger(__name__)

WEEK_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
SOURCE = "forex_factory"
SOURCE_URL = "https://www.forexfactory.com/calendar"

# A weekly payload does not need an hourly fetch, and the mirror rate-limits hard: fetching three
# times in a few minutes during development earned an HTTP 429 from this very IP. Refresh every 4h
# at most, and back off (30m -> 1h -> 2h -> 4h -> 6h) when it fails.
REFRESH_SEC = 4 * 3600
BACKOFF_START_SEC = 1800
BACKOFF_MAX_SEC = 6 * 3600

_last_ok_at: datetime | None = None
_backoff_until: datetime | None = None
_backoff_sec = 0


def reset_throttle() -> None:
    """Clear the refresh/backoff state (tests only — production keeps it in memory)."""
    global _last_ok_at, _backoff_until, _backoff_sec
    _last_ok_at = None
    _backoff_until = None
    _backoff_sec = 0

IMPACT_SEVERITY = {"High": "A", "Medium": "B"}

# Already covered by adapters/fomc_calendar.py (official source, richer schedule: decision + press).
_FED_OVERLAP = re.compile(
    r"(FOMC|Federal\s+Funds\s+Rate|Fed\s+Chair|Fed\s+Interest\s+Rate|Fed\s+Monetary|Fed\s+Member)",
    re.I,
)

# (family key, matcher, canonical label). Adding a release family is one line — keep them few: each
# High one becomes an entry-blocking window.
FAMILIES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("CPI", re.compile(r"\bCPI\b|Consumer\s+Price\s+Index", re.I), "CPI"),
    ("PPI", re.compile(r"\bPPI\b|Producer\s+Price", re.I), "PPI"),
    ("PCE", re.compile(r"\bPCE\b", re.I), "PCE"),
    ("NFP", re.compile(r"Non[-\s]?Farm|Payrolls", re.I), "Non-Farm Payrolls"),
    ("GDP", re.compile(r"\bGDP\b|Gross\s+Domestic", re.I), "GDP"),
    ("RETAIL_SALES", re.compile(r"Retail\s+Sales", re.I), "Retail Sales"),
    ("CLAIMS", re.compile(r"Unemployment\s+Claims|Jobless", re.I), "Unemployment Claims"),
)

_SEVERITY_RANK = {"C": 1, "B": 2, "A": 3}


def parse_ff_date(value: Any) -> datetime | None:
    """`"2026-12-10T08:30:00-05:00"` -> naive UTC (the whole module works in naive UTC)."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def _family_of(title: str) -> tuple[str, str] | None:
    for key, pattern, label in FAMILIES:
        if pattern.search(title):
            return key, label
    return None


def parse_events(rows: Any) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Filter the weekly payload down to the events that deserve a window.

    Returns `(payloads, stats)`; `stats` is what gets stored in the source health detail so a
    silently-shrinking calendar is visible instead of just "0 events this week".
    """
    stats = {"rows": 0, "usd": 0, "kept": 0, "fed": 0, "impact": 0, "family": 0, "bad": 0, "dup": 0}
    kept: dict[tuple[str, datetime], dict[str, Any]] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            stats["bad"] += 1
            continue
        stats["rows"] += 1
        if str(row.get("country") or "").strip().upper() != "USD":
            continue
        stats["usd"] += 1
        at = parse_ff_date(row.get("date"))
        if at is None:
            stats["bad"] += 1
            continue
        severity = IMPACT_SEVERITY.get(str(row.get("impact") or "").strip().title())
        if severity is None:  # Low / Holiday / anything unknown
            stats["impact"] += 1
            continue
        title = " ".join(str(row.get("title") or "").split())
        if not title:
            stats["bad"] += 1
            continue
        if _FED_OVERLAP.search(title):
            stats["fed"] += 1
            continue
        family = _family_of(title)
        if family is None:
            stats["family"] += 1
            continue
        key = (family[0], at)
        payload = {
            "external_id": f"ff:{family[0]}:{at:%Y%m%d%H%M}",
            "source": SOURCE,
            "title": title[:256],
            "country": "US",
            "category": "MACRO_DATA",
            "severity": severity,
            "scope": "ALL",
            # Ready to trade on: windows are built from this. (The `template` rows are
            # reference_only=True, which is exactly why they never produced a window.)
            "reference_only": False,
            "scheduled_at": at,
            "timezone": "UTC",
            "forecast": (str(row.get("forecast") or "").strip() or None),
            "previous": (str(row.get("previous") or "").strip() or None),
            "source_url": SOURCE_URL,
            "raw_json": {
                "title": title,
                "impact": row.get("impact"),
                "date": row.get("date"),
                "forecast": row.get("forecast"),
                "previous": row.get("previous"),
            },
        }
        prev = kept.get(key)
        if prev is None:
            kept[key] = payload
            continue
        stats["dup"] += 1
        # One release is published as m/m + y/y variants at the same minute: keep the strongest
        # severity, then the m/m figure (it is the one quoted in headlines).
        better = _SEVERITY_RANK[payload["severity"]] > _SEVERITY_RANK[prev["severity"]]
        if not better and payload["severity"] == prev["severity"]:
            better = "m/m" in title and "m/m" not in prev["title"]
        if better:
            kept[key] = payload
    stats["kept"] = len(kept)
    return list(kept.values()), stats


async def fetch_week_json() -> Any:
    """One request for the whole week. trust_env=False: the system proxy must not intercept this."""
    async with httpx.AsyncClient(trust_env=False, timeout=15.0, follow_redirects=True) as client:
        resp = await client.get(
            WEEK_URL,
            headers={"User-Agent": "gate-boot-newsintel/1.0", "Accept": "application/json"},
        )
        resp.raise_for_status()
        return resp.json()


async def sync_ff_calendar_to_db(session: AsyncSession, *, now: datetime | None = None) -> dict[str, Any]:
    """Fetch + upsert this week's USD macro releases. Caller commits; failures raise after health."""
    global _last_ok_at, _backoff_until, _backoff_sec
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    if _backoff_until is not None and now < _backoff_until:
        return {"ok": False, "skipped": "backoff", "retry_at": _backoff_until.isoformat()}
    if _last_ok_at is not None and (now - _last_ok_at).total_seconds() < REFRESH_SEC:
        return {"ok": True, "skipped": "fresh"}
    try:
        rows = await fetch_week_json()
        payloads, stats = parse_events(rows)
        if not payloads:
            raise RuntimeError(f"forex factory gave no usable USD event (rows={stats['rows']})")
        created = updated = 0
        for payload in payloads:
            exists = await session.scalar(
                select(NiCalendarEvent).where(
                    NiCalendarEvent.source == SOURCE,
                    NiCalendarEvent.external_id == payload["external_id"],
                )
            )
            await upsert_event(session, payload)
            if exists is None:
                created += 1
            else:
                updated += 1
        _last_ok_at = now
        _backoff_until = None
        _backoff_sec = 0
        await _touch_health(
            session,
            SOURCE,
            ok=True,
            detail=f"kept={len(payloads)} " + " ".join(f"{k}={v}" for k, v in stats.items()),
        )
        await session.commit()
        return {"ok": True, "created": created, "updated": updated, "total": len(payloads), **stats}
    except Exception as exc:  # noqa: BLE001
        _backoff_sec = min(BACKOFF_MAX_SEC, max(BACKOFF_START_SEC, _backoff_sec * 2))
        _backoff_until = now + timedelta(seconds=_backoff_sec)
        logger.warning(
            "forex factory calendar sync failed (%s); next attempt in %ss: %s",
            type(exc).__name__,
            _backoff_sec,
            exc,
        )
        await _touch_health(session, SOURCE, ok=False, detail=str(exc)[:500])
        await session.commit()
        raise
