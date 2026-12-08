from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.gate_import import fetch_gate_strategies, map_symbol
from app.database import get_db, get_system_settings
from app.models import Strategy
from app.schemas import ApiResponse, ImportRequest, StrategyCreate, StrategyOut, StrategyUpdate

router = APIRouter(prefix="/api/strategies", tags=["strategies"])


def _rid() -> str:
    return uuid.uuid4().hex


def _out(row: Strategy) -> dict[str, Any]:
    data = StrategyOut.model_validate(row).model_dump(mode="json")
    data["latest_metric"] = None
    return data


@router.get("", response_model=ApiResponse)
async def list_strategies(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    rows = (
        await db.scalars(select(Strategy).where(Strategy.archived.is_(False)).order_by(Strategy.id))
    ).all()
    return ApiResponse(request_id=_rid(), data=[_out(r) for r in rows])


@router.post("", response_model=ApiResponse)
async def create_strategy(body: StrategyCreate, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    row = Strategy(**body.model_dump(), source_venue="local")
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return ApiResponse(request_id=_rid(), data=_out(row))


@router.get("/gate-templates", response_model=ApiResponse)
async def list_gate_templates(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    """Preview Gate strategies without importing (for UI picker)."""
    settings = await get_system_settings(db)
    try:
        remote = await fetch_gate_strategies(settings.gate_api_base)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Gate API unreachable: {exc}") from exc
    slim = [
        {
            "id": r.get("id"),
            "name": r.get("name"),
            "strategy_type": r.get("strategy_type"),
            "symbol": r.get("symbol"),
            "timeframe": r.get("timeframe"),
            "version": r.get("version"),
            "status": r.get("status"),
            "params_json": r.get("params_json"),
        }
        for r in remote
        if not r.get("archived")
    ]
    return ApiResponse(request_id=_rid(), data=slim)


@router.post("/import-from-gate", response_model=ApiResponse)
async def import_from_gate(body: ImportRequest, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    """Pull strategy templates from Gate API into local copies. Never mirrors Gate RUNNING."""
    settings = await get_system_settings(db)
    try:
        remote = await fetch_gate_strategies(settings.gate_api_base)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Gate API unreachable: {exc}") from exc

    wanted = set(body.strategy_ids) if body.strategy_ids else None
    created, updated, skipped = 0, 0, 0
    results: list[dict[str, Any]] = []

    for item in remote:
        sid = item.get("id")
        if wanted is not None and sid not in wanted:
            continue
        if item.get("archived"):
            continue

        existing = await db.scalar(
            select(Strategy).where(
                Strategy.source_venue == "gate",
                Strategy.source_strategy_id == sid,
                Strategy.archived.is_(False),
            )
        )
        symbol = map_symbol(
            str(item.get("symbol") or ""),
            settings.symbol_map_json,
            body.force_symbol,
            settings.default_symbol,
        )
        params = item.get("params_json") or {}
        payload = {
            "name": item.get("name") or f"gate-{sid}",
            "strategy_type": item.get("strategy_type") or "EMA_PULLBACK",
            "market_type": "cfd",
            "symbol": symbol,
            "timeframe": item.get("timeframe") or "15m",
            "params_json": params,
            "enable_ai_filter": bool(item.get("enable_ai_filter", False)),
            "ai_min_interval_seconds": int(item.get("ai_min_interval_seconds") or 60),
            "custom_prompt": item.get("custom_prompt"),
            "risk_per_trade_pct": Decimal(str(item.get("risk_per_trade_pct") or "0.01")),
            "stop_trigger_price_type": "LAST",
            "take_profit_trigger_price_type": "LAST",
            "protection_expiration_seconds": int(item.get("protection_expiration_seconds") or 604800),
            "target_leverage": Decimal(str(item.get("target_leverage") or "1")),
            "source_venue": "gate",
            "source_strategy_id": int(sid) if sid is not None else None,
            "source_version": int(item.get("version") or 1),
        }

        if existing:
            if not body.overwrite_params:
                skipped += 1
                results.append({"action": "skipped", "id": existing.id, "source_strategy_id": sid})
                continue
            for k, v in payload.items():
                setattr(existing, k, v)
            existing.version = int(existing.version or 1) + 1
            existing.updated_at = datetime.utcnow()
            updated += 1
            results.append({"action": "updated", "id": existing.id, "source_strategy_id": sid})
        else:
            row = Strategy(**payload, status="PAUSED")
            db.add(row)
            await db.flush()
            created += 1
            results.append({"action": "created", "id": row.id, "source_strategy_id": sid})

    await db.commit()
    return ApiResponse(
        request_id=_rid(),
        message=f"imported created={created} updated={updated} skipped={skipped}",
        data={"created": created, "updated": updated, "skipped": skipped, "items": results},
    )


@router.put("/{strategy_id}", response_model=ApiResponse)
async def update_strategy(
    strategy_id: int, body: StrategyUpdate, db: AsyncSession = Depends(get_db)
) -> ApiResponse:
    row = await db.get(Strategy, strategy_id)
    if not row or row.archived:
        raise HTTPException(status_code=404, detail="strategy not found")
    if row.status == "RUNNING":
        raise HTTPException(status_code=409, detail="pause strategy before editing")
    for k, v in body.model_dump(exclude_unset=True).items():
        setattr(row, k, v)
    row.version = int(row.version or 1) + 1
    row.updated_at = datetime.utcnow()
    await db.commit()
    await db.refresh(row)
    return ApiResponse(request_id=_rid(), data=_out(row))


@router.delete("/{strategy_id}", response_model=ApiResponse)
async def delete_strategy(strategy_id: int, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    row = await db.get(Strategy, strategy_id)
    if not row:
        raise HTTPException(status_code=404, detail="strategy not found")
    row.archived = True
    row.status = "PAUSED"
    await db.commit()
    return ApiResponse(request_id=_rid(), message="archived")


@router.post("/{strategy_id}/toggle", response_model=ApiResponse)
async def toggle_strategy(strategy_id: int, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    row = await db.get(Strategy, strategy_id)
    if not row or row.archived:
        raise HTTPException(status_code=404, detail="strategy not found")
    settings = await get_system_settings(db)
    if settings.kill_switch and row.status != "RUNNING":
        raise HTTPException(status_code=409, detail="kill switch active")
    row.status = "PAUSED" if row.status == "RUNNING" else "RUNNING"
    row.updated_at = datetime.utcnow()
    await db.commit()
    await db.refresh(row)
    return ApiResponse(request_id=_rid(), data=_out(row))
