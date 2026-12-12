from __future__ import annotations

import calendar
import logging
import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import utcnow
from app.core.news_intel.calendar_sync import _touch_health, upsert_event
from app.models import NiCalendarEvent

logger = logging.getLogger(__name__)

FOMC_CALENDAR_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
SOURCE = "fed_fomc"
SOURCE_URL = FOMC_CALENDAR_URL
ET = ZoneInfo("America/New_York")

_MONTHS = {calendar.month_name[i]: i for i in range(1, 13)}
_MONTHS.update({calendar.month_abbr[i]: i for i in range(1, 13)})

_YEAR_SPLIT = re.compile(
    r'<div class="panel-heading"><h4><a[^>]*>(\d{4})\s+FOMC Meetings</a></h4></div>',
    re.I,
)
_ROW = re.compile(
    r'fomc-meeting__month[^>]*>\s*<strong>(.*?)</strong>.*?fomc-meeting__date[^>]*>(.*?)</div>',
    re.S | re.I,
)
_TAG = re.compile(r"<[^>]+>")


def _strip_html(text: str) -> str:
    return re.sub(r"\s+", " ", _TAG.sub("", text)).strip()


def _to_utc_naive(local_dt: datetime) -> datetime:
    aware = local_dt.replace(tzinfo=ET)
    return aware.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)


def _parse_month_token(token: str) -> int | None:
    token = token.strip()
    return _MONTHS.get(token) or _MONTHS.get(token[:3].title() if token else "")


def parse_meeting_dates(month_raw: str, date_raw: str, year: int) -> tuple[datetime, datetime, bool] | None:
    """Return (day1_local_date, day2_local_date, has_sep) as date-only datetimes at midnight ET-naive.

    day1 == day2 for single-day meetings. Returns None for notation votes / unparseable.
    """
    month_raw = _strip_html(month_raw)
    date_raw = _strip_html(date_raw)
    if not month_raw or not date_raw:
        return None
    if re.search(r"notation\s+vote", date_raw, re.I):
        return None

    has_sep = "*" in date_raw
    date_clean = date_raw.replace("*", "").strip()

    # Cross-month: "Apr/May" + "30-1"
    if "/" in month_raw:
        parts = [p.strip() for p in month_raw.split("/")]
        if len(parts) != 2:
            return None
        m1 = _parse_month_token(parts[0])
        m2 = _parse_month_token(parts[1])
        if not m1 or not m2:
            return None
        dm = re.match(r"^(\d{1,2})\s*[-–—]\s*(\d{1,2})$", date_clean)
        if not dm:
            return None
        d1, d2 = int(dm.group(1)), int(dm.group(2))
        y2 = year
        # If second month is earlier in calendar (e.g. Dec/Jan), bump year — not seen on Fed page for FOMC.
        start = datetime(year, m1, d1)
        end = datetime(y2, m2, d2)
        return start, end, has_sep

    month = _parse_month_token(month_raw)
    if not month:
        return None

    # Range: 27-28 or 8-9
    dm = re.match(r"^(\d{1,2})\s*[-–—]\s*(\d{1,2})$", date_clean)
    if dm:
        d1, d2 = int(dm.group(1)), int(dm.group(2))
        start = datetime(year, month, d1)
        end = datetime(year, month, d2)
        return start, end, has_sep

    # Single day: "22"
    sm = re.match(r"^(\d{1,2})$", date_clean)
    if sm:
        d = int(sm.group(1))
        day = datetime(year, month, d)
        return day, day, has_sep

    return None


def meetings_to_events(start: datetime, end: datetime, has_sep: bool) -> list[dict[str, Any]]:
    """Build calendar event payloads (UTC-naive times) from local meeting days."""
    out: list[dict[str, Any]] = []
    multi = start.date() != end.date()
    sep_note = " + SEP" if has_sep else ""
    range_label = (
        f"{start.month}/{start.day}-{end.month}/{end.day}"
        if start.month != end.month
        else f"{start.month}/{start.day}-{end.day}"
    )
    if has_sep:
        range_label += "*"

    if multi:
        day1_local = start.replace(hour=9, minute=0, second=0, microsecond=0)
        day1_utc = _to_utc_naive(day1_local)
        out.append(
            {
                "external_id": f"fomc-{start.date().isoformat()}-d1",
                "source": SOURCE,
                "title": "FOMC Meeting Day 1 (watch liquidity)",
                "country": "US",
                "category": "FED",
                "severity": "B",
                "scope": "ALL",
                "symbols_json": None,
                "decision_at": None,
                "press_at": None,
                "scheduled_at": day1_utc,
                "timezone": "America/New_York",
                "source_url": SOURCE_URL,
                "reference_only": False,
                "raw_json": {"meeting_start": start.date().isoformat(), "meeting_end": end.date().isoformat()},
            }
        )

    decision_local = end.replace(hour=14, minute=0, second=0, microsecond=0)
    press_local = end.replace(hour=14, minute=30, second=0, microsecond=0)
    decision_utc = _to_utc_naive(decision_local)
    press_utc = _to_utc_naive(press_local)
    out.append(
        {
            "external_id": f"fomc-{end.date().isoformat()}",
            "source": SOURCE,
            "title": f"FOMC_DAY Rate Decision{sep_note} + Press ({range_label})",
            "country": "US",
            "category": "FED",
            "severity": "A",
            "scope": "ALL",
            "symbols_json": None,
            "decision_at": decision_utc,
            "press_at": press_utc,
            "scheduled_at": decision_utc,
            "timezone": "America/New_York",
            "source_url": SOURCE_URL,
            "reference_only": False,
            "raw_json": {
                "meeting_start": start.date().isoformat(),
                "meeting_end": end.date().isoformat(),
                "has_sep": has_sep,
                "decision_et": "14:00",
                "press_et": "14:30",
            },
        }
    )
    return out


def parse_meetings(html: str, *, years: set[int] | None = None) -> list[dict[str, Any]]:
    """Parse FOMC calendar HTML into upsert payloads."""
    parts = _YEAR_SPLIT.split(html)
    events: list[dict[str, Any]] = []
    # parts: [preamble, year1, body1, year2, body2, ...]
    for i in range(1, len(parts), 2):
        year = int(parts[i])
        if years is not None and year not in years:
            continue
        body = parts[i + 1] if i + 1 < len(parts) else ""
        # Stop at next panel content already handled by split
        for month_raw, date_raw in _ROW.findall(body):
            parsed = parse_meeting_dates(month_raw, date_raw, year)
            if not parsed:
                continue
            start, end, has_sep = parsed
            events.extend(meetings_to_events(start, end, has_sep))
    return events


async def fetch_calendar_html() -> str:
    async with httpx.AsyncClient(trust_env=False, timeout=15.0, follow_redirects=True) as client:
        resp = await client.get(
            FOMC_CALENDAR_URL,
            headers={"User-Agent": "gate-boot-newsintel/1.0"},
        )
        resp.raise_for_status()
        return resp.text


async def sync_fomc_to_db(session: AsyncSession, *, now: datetime | None = None) -> dict[str, Any]:
    """Fetch + upsert FOMC meetings for current and next calendar year."""
    now = now or utcnow()
    years = {now.year, now.year + 1}
    try:
        html = await fetch_calendar_html()
        payloads = parse_meetings(html, years=years)
        if not payloads:
            raise RuntimeError("fomc calendar parse returned 0 events")
        created = 0
        updated = 0
        for payload in payloads:
            before = await session.scalar(
                select(NiCalendarEvent).where(
                    NiCalendarEvent.source == SOURCE,
                    NiCalendarEvent.external_id == payload["external_id"],
                )
            )
            await upsert_event(session, payload)
            if before is None:
                created += 1
            else:
                updated += 1
        await _touch_health(session, SOURCE, ok=True, detail=f"events={len(payloads)}")
        await session.commit()
        return {"ok": True, "created": created, "updated": updated, "total": len(payloads), "years": sorted(years)}
    except Exception as exc:  # noqa: BLE001
        logger.warning("fomc calendar sync failed: %s", exc)
        await _touch_health(session, SOURCE, ok=False, detail=str(exc)[:500])
        await session.commit()
        raise
