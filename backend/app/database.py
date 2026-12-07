from __future__ import annotations

from decimal import Decimal
from typing import AsyncGenerator

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.models import Base, Strategy, SystemSetting

settings = get_settings()
engine = create_async_engine(settings.database_url, echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

# Columns added after initial create_all — SQLite needs explicit ALTER.
_COLUMN_MIGRATIONS: list[tuple[str, str, str]] = [
    ("positions", "stop_version", "INTEGER DEFAULT 1"),
    ("system_settings", "max_price_deviation_pct", "NUMERIC(18,8) DEFAULT 0.01"),
    ("system_settings", "min_notional_usdt", "NUMERIC(18,8) DEFAULT 5"),
    ("system_settings", "min_stop_distance_pct", "NUMERIC(18,8) DEFAULT 0.003"),
    ("system_settings", "max_stop_distance_pct", "NUMERIC(18,8) DEFAULT 0.05"),
    ("system_settings", "daily_loss_limit_pct", "NUMERIC(18,8) DEFAULT 0.05"),
    ("system_settings", "strategy_daily_loss_pct", "NUMERIC(18,8) DEFAULT 0.03"),
    ("system_settings", "consecutive_loss_pause_count", "INTEGER DEFAULT 4"),
    ("system_settings", "consecutive_loss_pause_hours", "INTEGER DEFAULT 4"),
    ("system_settings", "max_orders_per_day", "INTEGER DEFAULT 100"),
    ("system_settings", "max_unprotected_ms", "INTEGER DEFAULT 3000"),
    ("system_settings", "funding_rate_max", "NUMERIC(18,8) DEFAULT 0.001"),
    ("system_settings", "margin_ratio_warn", "NUMERIC(18,8) DEFAULT 3.0"),
    ("system_settings", "margin_ratio_reduce", "NUMERIC(18,8) DEFAULT 1.5"),
    ("system_settings", "max_exposure_multiple", "NUMERIC(18,8) DEFAULT 3"),
    ("system_settings", "ai_timeout_ms", "INTEGER DEFAULT 8000"),
    ("system_settings", "auto_flatten_on_drift", "BOOLEAN DEFAULT 0"),
    ("system_settings", "alert_webhook_url", "VARCHAR(512)"),
    ("system_settings", "alert_silence_seconds", "INTEGER DEFAULT 300"),
    ("system_settings", "reconcile_ok", "BOOLEAN DEFAULT 0"),
    ("ni_window_state", "kind", "VARCHAR(16) DEFAULT 'WINDOW'"),
    ("ni_window_state", "archived_at", "DATETIME"),
    ("ni_news_items", "review_status", "VARCHAR(16) DEFAULT 'none'"),
    # P0 gap fixes
    ("positions", "take_profit_order_id", "VARCHAR(64)"),
    ("positions", "contract_multiplier", "NUMERIC(28,12) DEFAULT 1"),
    ("positions", "realized_pnl", "NUMERIC(18,8) DEFAULT 0"),
    ("positions", "exit_price", "NUMERIC(28,12)"),
    ("positions", "close_reason", "VARCHAR(48)"),
    ("positions", "closed_at", "DATETIME"),
    ("trade_orders", "protection_json", "JSON"),
    ("system_settings", "equity_peak_usdt", "NUMERIC(18,8)"),
    ("system_settings", "margin_auto_reduce", "BOOLEAN DEFAULT 0"),
    ("system_settings", "margin_reduce_ratio", "NUMERIC(18,8) DEFAULT 0.5"),
    ("system_settings", "liq_watch_distance_pct", "NUMERIC(18,8) DEFAULT 0.10"),
    ("system_settings", "liq_warn_distance_pct", "NUMERIC(18,8) DEFAULT 0.05"),
    ("system_settings", "liq_critical_distance_pct", "NUMERIC(18,8) DEFAULT 0.03"),
    ("system_settings", "liq_flatten_distance_pct", "NUMERIC(18,8) DEFAULT 0.015"),
    ("system_settings", "liq_target_distance_pct", "NUMERIC(18,8) DEFAULT 0.06"),
    ("system_settings", "liq_reduce_cooldown_sec", "INTEGER DEFAULT 30"),
    ("system_settings", "liq_monitor_interval_sec", "INTEGER DEFAULT 5"),
    ("system_settings", "min_liq_distance_pct", "NUMERIC(18,8) DEFAULT 0.08"),
    ("system_settings", "stop_to_liq_ratio_max", "NUMERIC(18,8) DEFAULT 0.5"),
    ("system_settings", "liq_maintenance_rate_assumed", "NUMERIC(18,8) DEFAULT 0.005"),
    ("system_settings", "liq_auto_lower_leverage", "BOOLEAN DEFAULT 1"),
    ("positions", "entry_order_id", "VARCHAR(64)"),
]


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with SessionLocal() as session:
        yield session


async def _migrate_columns(conn) -> None:
    for table, column, col_type in _COLUMN_MIGRATIONS:
        rows = await conn.execute(text(f"PRAGMA table_info({table})"))
        existing = {r[1] for r in rows.fetchall()}
        if column not in existing:
            await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}"))


async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await _migrate_columns(conn)
        # Gate moved "模拟交易" (futures testnet) to a new host; old fx-api-testnet keys no longer match it.
        await conn.execute(
            text(
                "UPDATE system_settings SET gate_testnet_base_url = :new "
                "WHERE gate_testnet_base_url LIKE '%fx-api-testnet.gateio.ws%'"
            ),
            {"new": "https://api-testnet.gateapi.io/api/v4"},
        )
        await conn.execute(text("PRAGMA journal_mode=WAL"))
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
