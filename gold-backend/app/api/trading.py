from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db, get_system_settings
from app.models import Strategy
from app.schemas import ApiResponse

router = APIRouter(prefix="/api/trading", tags=["trading"])


def _rid() -> str:
    return uuid.uuid4().hex


@router.get("/overview", response_model=ApiResponse)
async def overview(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    settings = await get_system_settings(db)
    running = await db.scalar(
        select(func.count()).select_from(Strategy).where(
            Strategy.archived.is_(False), Strategy.status == "RUNNING"
        )
    )
    total = await db.scalar(
        select(func.count()).select_from(Strategy).where(Strategy.archived.is_(False))
    )
    data: dict[str, Any] = {
        "venue": "gold",
        "execution_mode": settings.execution_mode,
        "kill_switch": settings.kill_switch,
        "mock_market": True,  # MT5 feed not wired yet
        "gate_status": settings.mt5_status,  # reused by shared header widget as channel status
        "mt5_status": settings.mt5_status,
        "trading_ready": False,
        "boot_stage": "STRATEGY_ONLY",
        "reconcile_ok": True,
        "channels": {
            "feed_alive": False,
            "orchestrator_alive": False,
            "private_ws_status": "n/a",
            "feed_latency_ms": None,
        },
        "strategy_counts": {"total": int(total or 0), "running": int(running or 0)},
        "positions": [],
        "equity": None,
        "note": "黄金通道骨架：策略导入/启停已就绪，MT5 行情与下单后续接入",
    }
    return ApiResponse(request_id=_rid(), data=data)


@router.post("/kill-switch", response_model=ApiResponse)
async def kill_switch(body: dict[str, Any], db: AsyncSession = Depends(get_db)) -> ApiResponse:
    settings = await get_system_settings(db)
    enabled = bool(body.get("enabled"))
    settings.kill_switch = enabled
    if enabled:
        rows = (
            await db.scalars(select(Strategy).where(Strategy.status == "RUNNING"))
        ).all()
        for r in rows:
            r.status = "PAUSED"
    await db.commit()
    return ApiResponse(request_id=_rid(), message="kill switch updated", data={"enabled": enabled})


@router.get("/orders", response_model=ApiResponse)
async def orders() -> ApiResponse:
    return ApiResponse(request_id=_rid(), data=[])


@router.get("/audit-logs", response_model=ApiResponse)
async def audit_logs() -> ApiResponse:
    return ApiResponse(request_id=_rid(), data=[])


@router.get("/reconcile-runs", response_model=ApiResponse)
async def reconcile_runs() -> ApiResponse:
    return ApiResponse(request_id=_rid(), data=[])


@router.get("/alerts", response_model=ApiResponse)
async def alerts() -> ApiResponse:
    return ApiResponse(request_id=_rid(), data=[])


@router.get("/klines", response_model=ApiResponse)
async def klines() -> ApiResponse:
    return ApiResponse(request_id=_rid(), data=[])
