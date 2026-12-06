from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.news_intel.defaults import DEFAULTS
from app.models import NiSetting


async def load_settings(session: AsyncSession) -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    rows = (await session.scalars(select(NiSetting))).all()
    for row in rows:
        cfg[row.key] = row.value_json
    return cfg


async def save_settings(session: AsyncSession, patch: dict[str, Any]) -> dict[str, Any]:
    cfg = await load_settings(session)
    for key, value in patch.items():
        if key not in DEFAULTS and key not in {"webhook_secret", "manual_token"}:
            continue
        cfg[key] = value
        existing = await session.scalar(select(NiSetting).where(NiSetting.key == key))
        if existing is None:
            session.add(NiSetting(key=key, value_json=value))
        else:
            existing.value_json = value
    await session.commit()
    return cfg
