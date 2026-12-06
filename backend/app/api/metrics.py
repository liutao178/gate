from __future__ import annotations

import time
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.openai_agent import openai_agent
from app.core.reconciler import reconciler
from app.core.shared_bus import bus
from app.core.time_sync import time_sync
from app.database import get_db, get_system_settings
from app.models import AuditLog, Position, ReconciliationRun, Strategy, StrategyMetric, TradeOrder
from app.schemas import ApiResponse

router = APIRouter(prefix="/api/metrics", tags=["metrics"])


def _rid() -> str:
    return uuid.uuid4().hex


@router.get("/positions", response_model=ApiResponse)
async def metrics_positions(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    rows = (
        await db.scalars(select(Position).where(Position.status.in_(["OPEN", "OPENING", "CLOSING"])))
    ).all()
    return ApiResponse(
        request_id=_rid(),
        data={
            "count": len(rows),
            "items": [
                {
                    "id": p.id,
                    "symbol": p.symbol,
                    "side": p.side,
                    "qty": str(p.quantity),
                    "stop_version": getattr(p, "stop_version", 1),
                    "protection_order_id": p.protection_order_id,
                    "status": p.status,
                }
                for p in rows
            ],
        },
    )


@router.get("/latency", response_model=ApiResponse)
async def metrics_latency() -> ApiResponse:
    return ApiResponse(
        request_id=_rid(),
        data={
            "feed_latency_ms": bus.feed_latency_ms,
            "feed_heartbeat_ms": bus.feed_heartbeat_ms,
            "orchestrator_heartbeat_ms": bus.orchestrator_heartbeat_ms,
            "reconcile_heartbeat_ms": bus.reconcile_heartbeat_ms,
            "watchdog_heartbeat_ms": bus.watchdog_heartbeat_ms,
            "time_offset_ms": time_sync.offset_ms,
            "now_ms": int(time.time() * 1000),
        },
    )


@router.get("/ai", response_model=ApiResponse)
async def metrics_ai(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    settings = await get_system_settings(db)
    return ApiResponse(
        request_id=_rid(),
        data={
            "provider": settings.ai_provider,
            "model": settings.openai_model,
            "calls_used": settings.ai_calls_used_today,
            "calls_limit": settings.ai_daily_call_limit,
            "tokens_used": settings.ai_tokens_used_today,
            "cost_used_usd": str(settings.ai_cost_used_today_usd),
            "budget_exhausted": bus.ai_budget_exhausted,
            "circuit_open": bus.ai_circuit_open,
            "circuit_until": bus.ai_circuit_until,
            "fail_streak": getattr(openai_agent, "_fail_streak", 0),
            "timeout_ms": getattr(settings, "ai_timeout_ms", 8000),
        },
    )


@router.get("/reconcile", response_model=ApiResponse)
async def metrics_reconcile(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    recent = (
        await db.scalars(select(ReconciliationRun).order_by(ReconciliationRun.id.desc()).limit(20))
    ).all()
    return ApiResponse(
        request_id=_rid(),
        data={
            "ok": bus.reconcile_ok,
            "last_summary": reconciler.last_summary,
            "runs": [
                {
                    "id": r.id,
                    "trigger": r.trigger,
                    "symbol": r.symbol,
                    "ok": r.ok,
                    "drift_count": r.drift_count,
                    "summary": r.summary,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                }
                for r in recent
            ],
        },
    )


@router.get("/risk-rejects", response_model=ApiResponse)
async def metrics_risk_rejects(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    from app.core.pnl import settings_day_start
    from app.database import get_system_settings

    today = settings_day_start(await get_system_settings(db))
    rows = (
        await db.scalars(
            select(AuditLog)
            .where(AuditLog.created_at >= today, AuditLog.final_action == "RISK_REJECTED")
            .order_by(AuditLog.id.desc())
            .limit(100)
        )
    ).all()
    by_reason: dict[str, int] = {}
    for r in rows:
        key = r.risk_reason or "UNKNOWN"
        by_reason[key] = by_reason.get(key, 0) + 1
    return ApiResponse(
        request_id=_rid(),
        data={"total": len(rows), "by_reason": by_reason},
    )


@router.get("/news-intel", response_model=ApiResponse)
async def metrics_news_intel() -> ApiResponse:
    ni = bus.news_intel or {}
    metrics = ni.get("metrics") or {}
    return ApiResponse(
        request_id=_rid(),
        data={
            "phase": ni.get("phase"),
            "data_trust": ni.get("data_trust"),
            "window_id": ni.get("window_id"),
            "lease_expires_at": ni.get("lease_expires_at"),
            "lease_expired": ni.get("lease_expired"),
            "blocks_total": metrics.get("blocks_total", 0),
            "cancels_total": metrics.get("cancels_total", 0),
            "cancel_latency_ms": metrics.get("cancel_latency_ms", 0),
            "source_failures": metrics.get("source_failures", 0),
            "lease_expired_total": metrics.get("lease_expired_total", 0),
            "recovery_fail_total": metrics.get("recovery_fail_total", 0),
            "clock_tier": ni.get("clock_tier", "NORMAL"),
            "cancel_fail_total": metrics.get("cancel_fail_total", 0),
            "unknown_order_ratio": metrics.get("unknown_order_ratio", 0),
            "foreign_order_total": metrics.get("foreign_order_total", 0),
            "reduce_stuck_total": metrics.get("reduce_stuck_total", 0),
            "takeover_total": metrics.get("takeover_total", 0),
            "runtime_restart_total": metrics.get("runtime_restart_total", 0),
            "tighten_rollback_total": metrics.get("tighten_rollback_total", 0),
            "blocked_manual_open_total": metrics.get("blocked_manual_open_total", 0),
            "window_duration_total": metrics.get("window_duration_total", 0),
            "cooldown_total": metrics.get("cooldown_total", 0),
        },
    )


@router.get("/strategy/{strategy_id}", response_model=ApiResponse)
async def metrics_strategy(strategy_id: int, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    st = await db.get(Strategy, strategy_id)
    if not st:
        return ApiResponse(request_id=_rid(), ok=False, error_code="NOT_FOUND")
    metrics = (
        await db.scalars(
            select(StrategyMetric)
            .where(StrategyMetric.strategy_id == strategy_id)
            .order_by(StrategyMetric.id.desc())
            .limit(10)
        )
    ).all()
    trades = await db.scalar(
        select(func.count()).select_from(TradeOrder).where(TradeOrder.strategy_id == strategy_id)
    )
    return ApiResponse(
        request_id=_rid(),
        data={
            "strategy": {
                "id": st.id,
                "name": st.name,
                "total_trades": st.total_trades,
                "win_trades": st.win_trades,
                "realized_pnl": str(st.realized_pnl),
                "order_count": int(trades or 0),
            },
            "metrics": [
                {
                    "id": m.id,
                    "source": m.source,
                    "trade_count": m.trade_count,
                    "win_rate": str(m.win_rate),
                    "profit_factor": str(m.profit_factor),
                    "max_drawdown": str(m.max_drawdown),
                    "realized_pnl": str(m.realized_pnl),
                    "created_at": m.created_at.isoformat() if m.created_at else None,
                }
                for m in metrics
            ],
        },
    )
