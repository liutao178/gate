from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from typing import Any, Optional

from fastapi import APIRouter, Depends, File, Request, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.news_intel.calendar_sync import import_csv, seed_templates, upsert_event
from app.core.news_intel.cooldown import open_cooldown_from_news
from app.core.news_intel.event_window import event_window_manager
from app.core.news_intel.manual_guard import manual_guard
from app.core.news_intel.settings_store import load_settings, save_settings
from app.core.news_intel.taxonomy import classify_headline
from app.core.news_intel.webhook_security import webhook_guard
from app.core.shared_bus import bus
from app.core.time_sync import time_sync
from app.database import get_db, get_system_settings
from app.models import (
    NiCalendarEvent,
    NiConfirmMetric,
    NiNewsItem,
    NiNonce,
    NiSourceHealth,
    NiWindowState,
)
from app.schemas import ApiResponse

router = APIRouter(prefix="/api/news", tags=["news-intel"])


def _rid() -> str:
    return uuid.uuid4().hex


class ManualEventIn(BaseModel):
    title: str
    scheduled_at: datetime
    category: str = "MACRO_DATA"
    severity: str = "A"
    scope: str = "ALL"
    symbols: list[str] = Field(default_factory=list)
    decision_at: Optional[datetime] = None
    press_at: Optional[datetime] = None
    source_url: Optional[str] = None
    country: Optional[str] = None


class ReleaseIn(BaseModel):
    reason: str = Field(min_length=1, max_length=512)


class SettingsIn(BaseModel):
    enabled: Optional[bool] = None
    enforce_risk: Optional[bool] = None
    fail_closed: Optional[bool] = None
    position_action: Optional[str] = None
    reduce_ratio: Optional[float] = None
    cancel_open_orders: Optional[bool] = None
    pre_alerts_min: Optional[list[int]] = None
    a_window_before_min: Optional[int] = None
    a_window_after_min: Optional[int] = None
    b_max_leverage: Optional[float] = None
    cooldown_min_a: Optional[int] = None
    cooldown_min_b: Optional[int] = None
    vol_release_enabled: Optional[bool] = None
    window_extend_min: Optional[int] = None
    window_max_extensions: Optional[int] = None
    vol_release_multiple: Optional[float] = None
    merge_gap_min: Optional[int] = None
    webhook_secret: Optional[str] = None
    webhook_max_bytes: Optional[int] = None
    webhook_rate_per_min: Optional[int] = None
    manual_rate_per_min: Optional[int] = None
    reduce_retry_max: Optional[int] = None
    foreign_order_policy: Optional[str] = Field(default=None, pattern="^(report|cancel)$")
    cooldown_b_cancel: Optional[bool] = None
    cooldown_suppress_hits: Optional[int] = None
    window_archive_hour: Optional[int] = None
    fed_fomc_enabled: Optional[bool] = None
    fed_rss_enabled: Optional[bool] = None
    # Macro releases (adapters/economic_calendar.py) and crypto flash news (adapters/crypto_rss.py).
    # `save_settings` drops unknown keys and Pydantic drops undeclared fields, so every key that
    # `DEFAULTS` knows about and the GET returns must be declared here — otherwise a PUT answers 200
    # and changes nothing (docs/NewsIntel-v1.3 §6).
    ff_calendar_enabled: Optional[bool] = None
    crypto_rss_enabled: Optional[bool] = None
    crypto_poll_sec: Optional[int] = Field(default=None, ge=60)
    crypto_rss_auto_window: Optional[bool] = None
    crypto_rss_max_age_hours: Optional[float] = Field(default=None, gt=0)
    news_poll_sec: Optional[int] = None
    # Operationally useful knobs that DEFAULTS already exposes (see test_news_settings_api.py:
    # every DEFAULTS key must be settable here or explicitly whitelisted as read-only).
    block_entries_min_severity: Optional[str] = Field(default=None, pattern="^(A|B|C)$")
    stale_after_hours: Optional[float] = Field(default=None, gt=0)
    etf_outflow_alert_usd: Optional[float] = Field(default=None, ge=0)
    slippage_guard_before_sec: Optional[int] = Field(default=None, ge=0)
    slippage_guard_after_sec: Optional[int] = Field(default=None, ge=0)


class NewsIngestIn(BaseModel):
    title: str
    body: Optional[str] = None
    url: Optional[str] = None
    published_at: Optional[datetime] = None
    source: str = "manual"


def _mask_settings(cfg: dict[str, Any]) -> dict[str, Any]:
    out = dict(cfg)
    secret = out.get("webhook_secret")
    out["webhook_secret_configured"] = bool(secret)
    if secret:
        s = str(secret)
        out["webhook_secret_masked"] = (s[:4] + "…" + s[-4:]) if len(s) >= 12 else "••••"
    else:
        out["webhook_secret_masked"] = None
    out.pop("webhook_secret", None)

    token = out.get("manual_token")
    out["manual_token_configured"] = bool(token)
    # One-time injection for same-origin UI: return token only when already configured
    # (frontend keeps it in memory; not written to localStorage by our client).
    if token:
        out["manual_token"] = str(token)
    else:
        out.pop("manual_token", None)
    return out


async def _persist_and_cooldown(
    db: AsyncSession,
    *,
    title: str,
    body: str | None,
    url: str | None,
    published_at: datetime | None,
    source: str,
) -> dict[str, Any]:
    title = title[:512]
    hit = classify_headline(title, body or "")
    row = NiNewsItem(
        source=(source or "manual")[:64],
        title=title,
        body=(body or "")[:8000],
        url=url,
        published_at=published_at or time_sync.now(),
        category=hit.category,
        tags_json=[hit.reason],
        severity=hit.severity,
        confidence=hit.confidence,
        scope=hit.scope,
        symbols_json=hit.symbols or None,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)

    cooldown_id = None
    if hit.severity in {"A", "B"}:
        cfg = await load_settings(db)
        settings = await get_system_settings(db)
        cd = await open_cooldown_from_news(
            db, news=row, cfg=cfg, settings=settings, now=time_sync.now()
        )
        cooldown_id = cd.window_id if cd else None

    return {
        "id": row.id,
        "severity": hit.severity,
        "category": hit.category,
        "scope": hit.scope,
        "symbols": hit.symbols,
        "reason": hit.reason,
        "cooldown_window_id": cooldown_id,
        "phase": bus.news_intel.get("phase"),
    }


@router.get("/state", response_model=ApiResponse)
async def news_state() -> ApiResponse:
    return ApiResponse(request_id=_rid(), data=dict(bus.news_intel))


@router.get("/calendar", response_model=ApiResponse)
async def news_calendar(
    days: int = 14,
    severity: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
) -> ApiResponse:
    now = time_sync.now()
    end = now + timedelta(days=max(1, min(days, 60)))
    q = select(NiCalendarEvent).where(
        NiCalendarEvent.disabled.is_(False),
        NiCalendarEvent.scheduled_at >= now - timedelta(days=1),
        NiCalendarEvent.scheduled_at <= end,
    )
    if severity:
        q = q.where(NiCalendarEvent.severity == severity.upper())
    rows = (await db.scalars(q.order_by(NiCalendarEvent.scheduled_at.asc()))).all()
    return ApiResponse(
        request_id=_rid(),
        data=[
            {
                "id": r.id,
                "external_id": r.external_id,
                "source": r.source,
                "title": r.title,
                "country": r.country,
                "category": r.category,
                "severity": r.severity,
                "scope": r.scope,
                "symbols": r.symbols_json,
                "decision_at": r.decision_at.isoformat() if r.decision_at else None,
                "press_at": r.press_at.isoformat() if r.press_at else None,
                "scheduled_at": r.scheduled_at.isoformat(),
                "timezone": r.timezone,
                "source_url": r.source_url,
                "reference_only": r.reference_only,
            }
            for r in rows
        ],
    )


@router.get("/week-summary", response_model=ApiResponse)
async def week_summary(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    now = time_sync.now()
    end = now + timedelta(days=7)
    rows = (
        await db.scalars(
            select(NiCalendarEvent)
            .where(
                NiCalendarEvent.disabled.is_(False),
                NiCalendarEvent.severity.in_(["A", "B"]),
                NiCalendarEvent.scheduled_at >= now,
                NiCalendarEvent.scheduled_at <= end,
            )
            .order_by(NiCalendarEvent.scheduled_at.asc())
        )
    ).all()
    return ApiResponse(
        request_id=_rid(),
        data={
            "from": now.isoformat(),
            "to": end.isoformat(),
            "count": len(rows),
            "items": [
                {
                    "title": r.title,
                    "severity": r.severity,
                    "scheduled_at": r.scheduled_at.isoformat(),
                    "category": r.category,
                    "reference_only": r.reference_only,
                }
                for r in rows
            ],
        },
    )


@router.get("/feed", response_model=ApiResponse)
async def news_feed(limit: int = 50, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    rows = (
        await db.scalars(select(NiNewsItem).order_by(NiNewsItem.created_at.desc()).limit(min(limit, 200)))
    ).all()
    return ApiResponse(
        request_id=_rid(),
        data=[
            {
                "id": r.id,
                "source": r.source,
                "title": r.title,
                "body": r.body,
                "url": r.url,
                "published_at": r.published_at.isoformat() if r.published_at else None,
                "category": r.category,
                "severity": r.severity,
                "confidence": r.confidence,
                "scope": r.scope,
                "symbols": r.symbols_json,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ],
    )


@router.get("/confirm", response_model=ApiResponse)
async def news_confirm(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    # latest per metric_key
    rows = (
        await db.scalars(select(NiConfirmMetric).order_by(NiConfirmMetric.created_at.desc()).limit(50))
    ).all()
    latest: dict[str, Any] = {}
    for r in rows:
        if r.metric_key not in latest:
            latest[r.metric_key] = {
                "metric_key": r.metric_key,
                "value": r.value_json,
                "as_of": r.as_of.isoformat() if r.as_of else None,
                "is_eod": r.is_eod,
                "source": r.source,
                "created_at": r.created_at.isoformat(),
            }
    return ApiResponse(request_id=_rid(), data=list(latest.values()))


@router.get("/windows/active", response_model=ApiResponse)
async def active_windows(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    now = time_sync.now()
    rows = (
        await db.scalars(
            select(NiWindowState).where(
                NiWindowState.state.notin_(["CLOSED"]),
                NiWindowState.end_at >= now,
            )
        )
    ).all()
    return ApiResponse(
        request_id=_rid(),
        data={
            "bus": {
                "phase": bus.news_intel.get("phase"),
                "constraints": bus.news_intel.get("constraints"),
                "lease_expires_at": bus.news_intel.get("lease_expires_at"),
                "data_trust": bus.news_intel.get("data_trust"),
            },
            "windows": [
                {
                    "window_id": r.window_id,
                    "state": r.state,
                    "title": r.title,
                    "severity": r.severity,
                    "scope": r.scope,
                    "symbols": r.symbols_json,
                    "start_at": r.start_at.isoformat(),
                    "end_at": r.end_at.isoformat(),
                    "remaining_sec": max(0, int((r.end_at - now).total_seconds())),
                    "merged_from": r.merged_from_json,
                    "extensions": r.extensions,
                }
                for r in rows
            ],
        },
    )


@router.get("/trust", response_model=ApiResponse)
async def news_trust(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    rows = (await db.scalars(select(NiSourceHealth))).all()
    return ApiResponse(
        request_id=_rid(),
        data={
            "data_trust": bus.news_intel.get("data_trust"),
            "sources": [
                {
                    "source": r.source,
                    "state": r.state,
                    "last_ok_at": r.last_ok_at.isoformat() if r.last_ok_at else None,
                    "consecutive_failures": r.consecutive_failures,
                    "detail": r.detail,
                }
                for r in rows
            ],
        },
    )


@router.get("/settings", response_model=ApiResponse)
async def get_news_settings(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    cfg = await load_settings(db)
    return ApiResponse(request_id=_rid(), data=_mask_settings(cfg))


@router.put("/settings", response_model=ApiResponse)
async def put_news_settings(body: SettingsIn, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    patch = {k: v for k, v in body.model_dump().items() if v is not None}
    # empty string clears secret
    if "webhook_secret" in body.model_dump(exclude_unset=True) and body.webhook_secret == "":
        patch["webhook_secret"] = None
    cfg = await save_settings(db, patch)
    bus.news_intel["enabled"] = bool(cfg.get("enabled", True))
    bus.news_intel["constraints_meta"] = {
        "enforce_risk": bool(cfg.get("enforce_risk", True)),
        "fail_closed": bool(cfg.get("fail_closed", False)),
    }
    return ApiResponse(request_id=_rid(), data=_mask_settings(cfg))


@router.post("/settings/webhook-secret/rotate", response_model=ApiResponse)
async def rotate_webhook_secret(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    secret = webhook_guard.generate_secret()
    cfg = await save_settings(db, {"webhook_secret": secret})
    data = _mask_settings(cfg)
    data["webhook_secret"] = secret  # one-time reveal
    return ApiResponse(request_id=_rid(), data=data)


@router.post("/settings/manual-token/rotate", response_model=ApiResponse)
async def rotate_manual_token(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    token = manual_guard.generate_token()
    cfg = await save_settings(db, {"manual_token": token})
    data = _mask_settings(cfg)
    data["manual_token"] = token
    return ApiResponse(request_id=_rid(), data=data)


class ReviewIn(BaseModel):
    status: str = Field(pattern="^(valid|false_positive|pending)$")


@router.get("/review-queue", response_model=ApiResponse)
async def review_queue(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    rows = (
        await db.scalars(
            select(NiNewsItem)
            .where(NiNewsItem.review_status == "pending")
            .order_by(NiNewsItem.created_at.desc())
            .limit(100)
        )
    ).all()
    return ApiResponse(
        request_id=_rid(),
        data=[
            {
                "id": r.id,
                "title": r.title,
                "severity": r.severity,
                "category": r.category,
                "confidence": r.confidence,
                "tags": r.tags_json,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "review_status": r.review_status,
            }
            for r in rows
        ],
    )


@router.post("/review-queue/{news_id}", response_model=ApiResponse)
async def review_queue_decide(news_id: int, body: ReviewIn, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    row = await db.get(NiNewsItem, news_id)
    if row is None:
        return ApiResponse(request_id=_rid(), ok=False, error_code="NOT_FOUND", message="news not found")
    row.review_status = body.status
    await db.commit()
    return ApiResponse(request_id=_rid(), data={"id": news_id, "review_status": body.status})


@router.post("/events", response_model=ApiResponse)
async def create_event(body: ManualEventIn, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    if body.scope in {"SYMBOL", "SYMBOL_SET"} and not body.symbols:
        return ApiResponse(
            request_id=_rid(),
            ok=False,
            error_code="SCOPE_REQUIRES_SYMBOLS",
            message="SYMBOL/SYMBOL_SET 必须填写 symbols",
        )
    ext = f"manual-{uuid.uuid4().hex[:12]}"
    await upsert_event(
        db,
        {
            "external_id": ext,
            "source": "manual",
            "title": body.title,
            "country": body.country,
            "category": body.category,
            "severity": body.severity.upper(),
            "scope": body.scope.upper(),
            "symbols_json": body.symbols or None,
            "decision_at": body.decision_at,
            "press_at": body.press_at,
            "scheduled_at": body.scheduled_at,
            "timezone": "UTC",
            "source_url": body.source_url,
            "reference_only": False,
        },
    )
    await db.commit()
    # immediate tick
    cfg = await load_settings(db)
    settings = await get_system_settings(db)
    await event_window_manager.tick(db, settings, cfg, time_sync.now())
    return ApiResponse(request_id=_rid(), data={"external_id": ext})


@router.post("/windows/{window_id}/release", response_model=ApiResponse)
async def release_window(window_id: str, body: ReleaseIn, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    cfg = await load_settings(db)
    ok = await event_window_manager.release_window(db, window_id, body.reason, cfg, time_sync.now())
    return ApiResponse(request_id=_rid(), data={"released": ok})


@router.post("/calendar/import", response_model=ApiResponse)
async def calendar_import(file: UploadFile = File(...), db: AsyncSession = Depends(get_db)) -> ApiResponse:
    raw = (await file.read()).decode("utf-8", errors="replace")
    result = await import_csv(db, raw, source="csv_import")
    cfg = await load_settings(db)
    settings = await get_system_settings(db)
    await event_window_manager.tick(db, settings, cfg, time_sync.now())
    return ApiResponse(request_id=_rid(), data=result)


@router.post("/calendar/seed-templates", response_model=ApiResponse)
async def seed_calendar_templates(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    n = await seed_templates(db, time_sync.now())
    return ApiResponse(request_id=_rid(), data={"seeded": n})


@router.post("/feed/manual")
async def feed_manual(request: Request, db: AsyncSession = Depends(get_db)):
    """Operator console paste — local token + origin; may open COOLDOWN."""
    cfg = await load_settings(db)
    # ensure token exists
    if not cfg.get("manual_token"):
        token = manual_guard.generate_token()
        cfg = await save_settings(db, {"manual_token": token})
    auth = manual_guard.verify(
        configured_token=str(cfg.get("manual_token") or ""),
        provided_token=request.headers.get("X-NewsIntel-Local-Token"),
        origin=request.headers.get("Origin"),
        rate_per_min=int(cfg.get("manual_rate_per_min") or 10),
    )
    if not auth.ok:
        return JSONResponse(
            status_code=401,
            content={
                "ok": False,
                "request_id": _rid(),
                "error_code": auth.error_code or "NEWS_MANUAL_AUTH_REQUIRED",
                "message": auth.message,
            },
        )
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(
            status_code=400,
            content={"ok": False, "request_id": _rid(), "error_code": "BAD_JSON", "message": "JSON body required"},
        )
    title = str(payload.get("title") or "").strip()
    if not title:
        return JSONResponse(
            status_code=400,
            content={"ok": False, "request_id": _rid(), "error_code": "TITLE_REQUIRED", "message": "title required"},
        )
    published_at = None
    if payload.get("published_at"):
        try:
            published_at = datetime.fromisoformat(str(payload["published_at"]).replace("Z", ""))
        except Exception:
            published_at = None
    data = await _persist_and_cooldown(
        db,
        title=title,
        body=str(payload["body"]) if payload.get("body") is not None else None,
        url=str(payload["url"]) if payload.get("url") else None,
        published_at=published_at,
        source=str(payload.get("source") or "manual")[:64],
    )
    # tick so COOLDOWN cancel/merge applies immediately
    settings = await get_system_settings(db)
    cfg2 = await load_settings(db)
    await event_window_manager.tick(db, settings, cfg2, time_sync.now())
    data["phase"] = bus.news_intel.get("phase")
    data["constraints"] = bus.news_intel.get("constraints")
    return ApiResponse(request_id=_rid(), data=data)


@router.post("/webhook/ingest")
async def webhook_ingest(request: Request, db: AsyncSession = Depends(get_db)):
    """External push: HMAC-SHA256 + timestamp ±5m + nonce + rate/size limits."""
    cfg = await load_settings(db)
    max_bytes = int(cfg.get("webhook_max_bytes") or 65536)
    rate = int(cfg.get("webhook_rate_per_min") or 60)
    raw = await request.body()
    if len(raw) > max_bytes:
        return JSONResponse(
            status_code=413,
            content={
                "ok": False,
                "request_id": _rid(),
                "error_code": "WEBHOOK_BODY_TOO_LARGE",
                "message": f"body > {max_bytes} bytes",
            },
        )
    if not webhook_guard.check_rate(rate):
        return JSONResponse(
            status_code=429,
            content={
                "ok": False,
                "request_id": _rid(),
                "error_code": "WEBHOOK_RATE_LIMIT",
                "message": f">{rate}/min exceeded",
            },
        )

    secret = cfg.get("webhook_secret")
    secret_s = str(secret) if secret else None
    nonce_hdr = request.headers.get("X-NewsIntel-Nonce")
    # Persisted nonce replay protection survives restarts (ni_nonce, TTL 10m)
    if secret_s and nonce_hdr:
        seen = await db.scalar(select(NiNonce.id).where(NiNonce.nonce == nonce_hdr[:128]))
        if seen is not None:
            return JSONResponse(
                status_code=401,
                content={
                    "ok": False,
                    "request_id": _rid(),
                    "error_code": "WEBHOOK_NONCE_REPLAY",
                    "message": "nonce already used",
                },
            )
    auth = webhook_guard.verify(
        secret=secret_s,
        body=raw,
        signature=request.headers.get("X-NewsIntel-Signature"),
        timestamp=request.headers.get("X-NewsIntel-Timestamp"),
        nonce=request.headers.get("X-NewsIntel-Nonce"),
        require_secret=bool(secret_s),
    )
    if not auth.ok:
        return JSONResponse(
            status_code=401,
            content={
                "ok": False,
                "request_id": _rid(),
                "error_code": auth.error_code,
                "message": auth.message,
            },
        )

    if secret_s and nonce_hdr:
        db.add(NiNonce(nonce=nonce_hdr[:128], seen_at=datetime.utcnow()))
        await db.commit()

    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except Exception:
        return JSONResponse(
            status_code=400,
            content={
                "ok": False,
                "request_id": _rid(),
                "error_code": "WEBHOOK_JSON_INVALID",
                "message": "body must be JSON object",
            },
        )
    if not isinstance(payload, dict):
        return JSONResponse(
            status_code=400,
            content={
                "ok": False,
                "request_id": _rid(),
                "error_code": "WEBHOOK_JSON_INVALID",
                "message": "body must be a single news object (batch later)",
            },
        )
    title = str(payload.get("title") or "").strip()
    if not title:
        return JSONResponse(
            status_code=400,
            content={
                "ok": False,
                "request_id": _rid(),
                "error_code": "WEBHOOK_TITLE_REQUIRED",
                "message": "title required",
            },
        )
    published_at = None
    if payload.get("published_at"):
        try:
            published_at = datetime.fromisoformat(str(payload["published_at"]).replace("Z", ""))
        except Exception:
            published_at = None

    data = await _persist_and_cooldown(
        db,
        title=title,
        body=str(payload["body"]) if payload.get("body") is not None else None,
        url=str(payload["url"]) if payload.get("url") else None,
        published_at=published_at,
        source=str(payload.get("source") or "webhook")[:64],
    )
    return ApiResponse(request_id=_rid(), data=data)
