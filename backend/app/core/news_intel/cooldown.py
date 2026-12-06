from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.news_intel.defaults import CONFIDENCE_RANK
from app.core.news_intel.taxonomy import resolve_scope
from app.core.notifier import notifier
from app.core.shared_bus import bus
from app.models import AuditLog, NiNewsItem, NiWindowState, SystemSetting

logger = logging.getLogger(__name__)


def cooldown_minutes(severity: str, cfg: dict[str, Any]) -> int:
    if severity == "A":
        return int(cfg.get("cooldown_min_a") or 30)
    if severity == "B":
        return int(cfg.get("cooldown_min_b") or 15)
    return 0


async def _keyword_suppressed(session: AsyncSession, reason: str, cfg: dict[str, Any], now: datetime) -> bool:
    """Same keyword reason ≥ N hits in 24h → suppress COOLDOWN (review queue)."""
    if not reason or reason in {"none", "negated_hack"}:
        return False
    threshold = int(cfg.get("cooldown_suppress_hits") or 3)
    since = now - timedelta(hours=24)
    # tags_json stored as JSON list; SQLite JSON1 may vary — count by title tag in tags_json via raw filter
    rows = (
        await session.scalars(
            select(NiNewsItem).where(NiNewsItem.created_at >= since, NiNewsItem.severity.in_(["A", "B"]))
        )
    ).all()
    hits = 0
    for r in rows:
        tags = r.tags_json or []
        if reason in tags:
            hits += 1
    return hits >= threshold


async def open_cooldown_from_news(
    session: AsyncSession,
    *,
    news: NiNewsItem,
    cfg: dict[str, Any],
    settings: SystemSetting,
    now: datetime,
) -> NiWindowState | None:
    """Create a COOLDOWN window from classified flash news.

    A: block + cancel system entries (via tick enter); never reduce/tighten.
    """
    sev = (news.severity or "C").upper()
    mins = cooldown_minutes(sev, cfg)
    if mins <= 0:
        return None

    conf = (news.confidence or "medium").lower()
    if CONFIDENCE_RANK.get(conf, 0) < CONFIDENCE_RANK.get("medium", 2):
        news.review_status = "pending"
        await session.commit()
        return None

    reason = (news.tags_json or ["none"])[0] if news.tags_json else "none"
    if await _keyword_suppressed(session, reason, cfg, now):
        news.review_status = "pending"
        await session.commit()
        await notifier.emit(
            event_key="news.high_severity",
            level="P1",
            title="关键词抑制 → 复核队列",
            message=f"{reason} · {news.title[:160]}",
            dedupe_key=f"ni-suppress-{reason}-{news.id}",
        )
        return None

    whitelist = list(settings.allowed_symbols_json or [])
    scope = (news.scope or "ALL").upper()
    symbols = resolve_scope(scope, news.symbols_json, whitelist)
    wid = f"cd-news-{news.id}"
    end = now + timedelta(minutes=mins)
    row = NiWindowState(
        window_id=wid,
        state="COOLDOWN",
        kind="COOLDOWN",
        scope=scope,
        symbols_json=symbols or whitelist,
        severity=sev,
        title=f"COOLDOWN: {(news.title or '')[:200]}",
        event_ids_json=[],
        start_at=now,
        end_at=end,
        entered_at=now,
        extensions=0,
        merged_from_json=None,
        version=1,
    )
    session.add(row)
    session.add(
        AuditLog(
            strategy_id=None,
            symbol=(symbols[0] if symbols else "ALL"),
            trigger_source="NEWS_INTEL",
            signal_direction="NONE",
            final_action="NEWS_COOLDOWN_ENTER",
            risk_approved=False,
            risk_reason=f"severity={sev}",
            indicators_snapshot={
                "window_id": wid,
                "news_id": news.id,
                "minutes": mins,
                "category": news.category,
                "cancel_open_orders": sev == "A",
            },
        )
    )
    await session.commit()

    # Bus publish deferred to EventWindowManager tick merge; hint phase if idle
    if bus.news_intel.get("phase") in {None, "IDLE", "ALERTING"}:
        bus.news_intel["phase"] = "COOLDOWN"
        bus.news_intel["window_id"] = wid

    level = "P0" if sev == "A" else "P1"
    event_key = "news_intel.manual_cooldown" if (news.source or "").startswith("manual") else "news.high_severity"
    await notifier.emit(
        event_key=event_key,
        level=level,
        title=f"突发冷静期 {sev}",
        message=f"{mins}m · {news.title[:180]}",
        dedupe_key=f"ni-cd-{wid}",
        payload={"window_id": wid, "news_id": news.id, "severity": sev},
    )
    return row
