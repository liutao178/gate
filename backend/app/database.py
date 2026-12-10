from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import AsyncGenerator

from alembic.config import Config as AlembicConfig
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from alembic import command as alembic_command
from app.config import BACKEND_ROOT, get_settings
from app.models import Strategy, SystemSetting

settings = get_settings()
engine = create_async_engine(settings.database_url, echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

# First Alembic revision representing the pre-Alembic v1.0.8 schema. Legacy databases
# created before Alembic (which have tables but no `alembic_version`) are stamped here
# before upgrading to `head`.
BASELINE_REVISION = "5fad1b19ab96"


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with SessionLocal() as session:
        yield session


def run_migrations_sync(database_url: str | None = None) -> None:
    """Apply Alembic migrations to `head` synchronously.

    Handles three database states transparently:
    1. Managed DB (`alembic_version` present) -> `upgrade head`.
    2. Legacy pre-Alembic DB (`system_settings` present, no `alembic_version`) ->
       `stamp BASELINE_REVISION`, then `upgrade head`.
    3. Empty DB (no tables) -> `upgrade head` from scratch.
    """
    target_url = database_url or get_settings().database_url
    sync_url = target_url.replace("+aiosqlite", "").replace("+asyncpg", "+psycopg2")

    cfg = AlembicConfig(str(BACKEND_ROOT / "alembic.ini"))
    cfg.attributes["database_url"] = sync_url
    cfg.attributes["skip_logging_config"] = True

    probe = create_engine(sync_url, poolclass=NullPool)
    try:
        with probe.connect() as conn:
            tables = set(inspect(conn).get_table_names())
    finally:
        probe.dispose()

    if "alembic_version" not in tables and "system_settings" in tables:
        alembic_command.stamp(cfg, BASELINE_REVISION)

    alembic_command.upgrade(cfg, "head")


async def init_db() -> None:
    # Run Alembic before opening the async engine connection to avoid SQLite lock contention.
    await asyncio.to_thread(run_migrations_sync, settings.database_url)

    # `PRAGMA journal_mode=WAL` must run outside any transaction: on a brand-new (rollback-journal)
    # database SQLite raises "cannot change into wal mode from within a transaction". That stayed
    # hidden for a long time because an existing WAL database treats the pragma as a no-op — a
    # fresh install would simply fail to boot. AUTOCOMMIT is required here.
    async with engine.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
        await conn.execute(text("PRAGMA journal_mode=WAL"))

    async with engine.begin() as conn:
        # Gate moved "模拟交易" (futures testnet) to a new host; old fx-api-testnet keys no longer match it.
        await conn.execute(
            text(
                "UPDATE system_settings SET gate_testnet_base_url = :new "
                "WHERE gate_testnet_base_url LIKE '%fx-api-testnet.gateio.ws%'"
            ),
            {"new": "https://api-testnet.gateapi.io/api/v4"},
        )
    async with SessionLocal() as session:
        await seed_defaults(session)


async def seed_defaults(session: AsyncSession) -> None:
    existing = await session.scalar(select(SystemSetting).limit(1))
    if existing is None:
        session.add(SystemSetting())
        await session.commit()

    count = await session.scalar(select(Strategy.id).where(Strategy.archived.is_(False)).limit(1))
    if count is None:
        session.add_all(
            [
                Strategy(
                    name="BTC 15m 趋势回调策略",
                    strategy_type="EMA_PULLBACK",
                    market_type="futures",
                    symbol="BTC_USDT",
                    timeframe="15m",
                    params_json={
                        "ema_fast": 20,
                        "ema_slow": 50,
                        "atr_period": 14,
                        "sl_atr_mult": 1.5,
                        "tp_atr_mult": 2.5,
                    },
                    enable_ai_filter=True,
                    status="RUNNING",
                    target_leverage=Decimal("2"),
                    stop_trigger_price_type="MARK",
                    take_profit_trigger_price_type="MARK",
                ),
                Strategy(
                    name="ETH 1h RSI 反转策略",
                    strategy_type="RSI_REVERSAL",
                    market_type="futures",
                    symbol="ETH_USDT",
                    timeframe="1h",
                    params_json={
                        "rsi_period": 14,
                        "rsi_oversold": 30,
                        "rsi_overbought": 70,
                        "boll_period": 20,
                        "atr_period": 14,
                        "sl_atr_mult": 1.2,
                        "tp_atr_mult": 2.0,
                    },
                    enable_ai_filter=True,
                    status="PAUSED",
                    target_leverage=Decimal("2"),
                    stop_trigger_price_type="MARK",
                    take_profit_trigger_price_type="MARK",
                ),
            ]
        )
        await session.commit()


async def get_system_settings(session: AsyncSession) -> SystemSetting:
    row = await session.scalar(select(SystemSetting).limit(1))
    if row is None:
        row = SystemSetting()
        session.add(row)
        await session.commit()
        await session.refresh(row)
    return row
