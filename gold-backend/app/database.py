from __future__ import annotations

from typing import AsyncGenerator

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.models import Base, SystemSetting

settings = get_settings()
settings.resolve_data_dir()
engine = create_async_engine(settings.database_url, echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with SessionLocal() as session:
        row = await session.scalar(select(SystemSetting).limit(1))
        if not row:
            session.add(
                SystemSetting(
                    gate_api_base=settings.gate_api_base,
                    default_symbol=settings.default_import_symbol,
                    symbol_map_json={
                        "BTC_USDT": "XAUUSD",
                        "ETH_USDT": "XAUUSD",
                        "SOL_USDT": "XAUUSD",
                    },
                )
            )
            await session.commit()


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with SessionLocal() as session:
        yield session


async def get_system_settings(session: AsyncSession) -> SystemSetting:
    row = await session.scalar(select(SystemSetting).limit(1))
    if not row:
        row = SystemSetting()
        session.add(row)
        await session.commit()
        await session.refresh(row)
    return row
