from __future__ import annotations

import csv
import io
import logging
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import utcnow
from app.core.news_intel.templates import built_in_templates
from app.models import NiCalendarEvent, NiSourceHealth

logger = logging.getLogger(__name__)


def _parse_dt(value: str | None) -> Optional[datetime]:
    if not value:
        return None
    value = value.strip()
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
    ):
        try:
            return datetime.strptime(value.replace("Z", ""), fmt.replace("Z", ""))
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(value.replace("Z", ""))
    except Exception:
        return None


async def upsert_event(session: AsyncSession, payload: dict[str, Any]) -> NiCalendarEvent:
    row = await session.scalar(
        select(NiCalendarEvent).where(
            NiCalendarEvent.source == payload["source"],
            NiCalendarEvent.external_id == payload["external_id"],
        )
    )
    fields = {
        "title": payload["title"],
        "country": payload.get("country"),
        "category": payload.get("category") or "MACRO_DATA",
        "severity": payload.get("severity") or "A",
        "scope": payload.get("scope") or "ALL",
        "symbols_json": payload.get("symbols_json"),
        "decision_at": payload.get("decision_at"),
        "press_at": payload.get("press_at"),
        "scheduled_at": payload["scheduled_at"],
        "timezone": payload.get("timezone") or "UTC",
        "forecast": payload.get("forecast"),
        "previous": payload.get("previous"),
        "actual": payload.get("actual"),
        "source_url": payload.get("source_url"),
        "reference_only": bool(payload.get("reference_only", False)),
        "disabled": bool(payload.get("disabled", False)),
        "raw_json": payload.get("raw_json"),
    }
    if row is None:
        row = NiCalendarEvent(external_id=payload["external_id"], source=payload["source"], **fields)
        session.add(row)
    else:
        # Import/manual source wins over template on same external schedule key by updating non-template
        for k, v in fields.items():
            setattr(row, k, v)
    return row


async def seed_templates(session: AsyncSession, now: datetime) -> int:
    n = 0
    for item in built_in_templates(now):
        await upsert_event(session, item)
        n += 1
    await _touch_health(session, "template", ok=True)
    await session.commit()
    return n


def _validate_iana_timezone(name: str) -> bool:
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(name)
        return True
    except Exception:
        return False


def _to_utc_naive(local_dt: datetime, tz_name: str) -> datetime:
    from zoneinfo import ZoneInfo

    if local_dt.tzinfo is not None:
        return local_dt.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
    aware = local_dt.replace(tzinfo=ZoneInfo(tz_name))
    return aware.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)


async def import_csv(session: AsyncSession, text: str, source: str = "csv_import") -> dict[str, Any]:
    reader = csv.DictReader(io.StringIO(text))
    fieldnames = {h.strip().lower() for h in (reader.fieldnames or []) if h}
    # P1-6: timezone column required (reject whole batch if header missing)
    if "timezone" not in fieldnames:
        return {
            "created": 0,
            "updated": 0,
            "errors": ["CSV missing required column: timezone (IANA, e.g. America/New_York)"],
            "rejected": True,
        }

    created = 0
    updated = 0
    errors: list[str] = []
    pending: list[dict[str, Any]] = []
    for i, raw in enumerate(reader, start=2):
        try:
            if not raw or all(not (v or "").strip() for v in raw.values()):
                continue
            first_val = next(iter(raw.values()), "") or ""
            if first_val.strip().startswith("#"):
                continue
            title = (raw.get("title") or raw.get("event") or "").strip()
            tz = (raw.get("timezone") or "").strip()
            if not tz:
                errors.append(f"line {i}: missing timezone")
                continue
            if not _validate_iana_timezone(tz):
                errors.append(f"line {i}: invalid timezone '{tz}' (need IANA)")
                continue
            scheduled_local = _parse_dt(raw.get("scheduled_at") or raw.get("time") or raw.get("datetime"))
            if not title or not scheduled_local:
                errors.append(f"line {i}: missing title/scheduled_at")
                continue
            scheduled = _to_utc_naive(scheduled_local, tz)
            decision_local = _parse_dt(raw.get("decision_at"))
            press_local = _parse_dt(raw.get("press_at"))
            decision = _to_utc_naive(decision_local, tz) if decision_local else None
            press = _to_utc_naive(press_local, tz) if press_local else None
            symbols = None
            if raw.get("symbols"):
                symbols = [s.strip() for s in raw["symbols"].split("|") if s.strip()]
            external_id = (raw.get("external_id") or raw.get("id") or f"{title}-{scheduled.isoformat()}").strip()
            pending.append(
                {
                    "external_id": external_id,
                    "source": source,
                    "title": title,
                    "country": raw.get("country"),
                    "category": (raw.get("category") or "MACRO_DATA").strip(),
                    "severity": (raw.get("severity") or "A").strip().upper(),
                    "scope": (raw.get("scope") or "ALL").strip().upper(),
                    "symbols_json": symbols,
                    "decision_at": decision,
                    "press_at": press,
                    "scheduled_at": scheduled,
                    "timezone": tz,
                    "forecast": raw.get("forecast"),
                    "previous": raw.get("previous"),
                    "actual": raw.get("actual"),
                    "source_url": raw.get("source_url"),
                    "reference_only": False,
                    "raw_json": dict(raw),
                }
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"line {i}: {exc}")

    if errors:
        # whole-batch reject when any row fails timezone/parse (strict)
        return {"created": 0, "updated": 0, "errors": errors, "rejected": True}

    for payload in pending:
        before = await session.scalar(
            select(NiCalendarEvent.id).where(
                NiCalendarEvent.source == source,
                NiCalendarEvent.external_id == payload["external_id"],
            )
        )
        await upsert_event(session, payload)
        if before is None:
            created += 1
        else:
            updated += 1
    await _touch_health(session, source, ok=True)
    await session.commit()
    return {"created": created, "updated": updated, "errors": [], "rejected": False}


async def _touch_health(session: AsyncSession, source: str, ok: bool, detail: str | None = None) -> None:
    row = await session.scalar(select(NiSourceHealth).where(NiSourceHealth.source == source))
    if row is None:
        row = NiSourceHealth(source=source)
        session.add(row)
    if ok:
        row.state = "OK"
        row.last_ok_at = utcnow()
        row.consecutive_failures = 0
        row.detail = detail
    else:
        row.consecutive_failures = int(row.consecutive_failures or 0) + 1
        row.state = "UNAVAILABLE" if row.consecutive_failures >= 3 else "STALE"
        row.detail = detail
