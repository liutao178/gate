from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.mt5_bridge import probe_mt5
from app.database import get_db, get_system_settings
from app.schemas import ApiResponse, SettingsUpdate

router = APIRouter(prefix="/api/settings", tags=["settings"])


def _rid() -> str:
    return uuid.uuid4().hex


def _public(row) -> dict[str, Any]:
    return {
        "venue": "gold",
        "execution_mode": row.execution_mode,
        "kill_switch": row.kill_switch,
        "default_symbol": row.default_symbol,
        "gate_api_base": row.gate_api_base,
        "mt5_terminal_path": row.mt5_terminal_path,
        "mt5_login": row.mt5_login,
        "mt5_server": row.mt5_server,
        "mt5_password_configured": bool(row.mt5_password),
        "mt5_password_mask": ("*" * 8) if row.mt5_password else None,
        "symbol_map_json": row.symbol_map_json or {},
        "mt5_status": row.mt5_status,
    }


@router.get("", response_model=ApiResponse)
async def get_settings(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    row = await get_system_settings(db)
    return ApiResponse(request_id=_rid(), data=_public(row))


@router.put("", response_model=ApiResponse)
async def put_settings(body: SettingsUpdate, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    row = await get_system_settings(db)
    data = body.model_dump(exclude_unset=True)
    if "mt5_password" in data and not data["mt5_password"]:
        data.pop("mt5_password")
    for k, v in data.items():
        setattr(row, k, v)
    await db.commit()
    await db.refresh(row)
    return ApiResponse(request_id=_rid(), message="saved", data=_public(row))


@router.post("/test-mt5", response_model=ApiResponse)
async def test_mt5(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    row = await get_system_settings(db)
    result = probe_mt5(
        terminal_path=row.mt5_terminal_path,
        login=row.mt5_login,
        password=row.mt5_password,
        server=row.mt5_server,
    )
    row.mt5_status = str(result.get("status") or "UNVERIFIED")
    await db.commit()
    return ApiResponse(request_id=_rid(), ok=bool(result.get("ok")), message=result.get("message") or "", data=result)
