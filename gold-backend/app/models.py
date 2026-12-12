from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import JSON, Boolean, DateTime, Integer, Numeric, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.utcnow()


class Base(DeclarativeBase):
    pass


class Strategy(Base):
    """Local copy of a strategy template (often imported from Gate)."""

    __tablename__ = "strategies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    strategy_type: Mapped[str] = mapped_column(String(32), nullable=False)
    market_type: Mapped[str] = mapped_column(String(16), default="cfd")
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), default="15m")
    params_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    enable_ai_filter: Mapped[bool] = mapped_column(Boolean, default=False)
    ai_min_interval_seconds: Mapped[int] = mapped_column(Integer, default=60)
    custom_prompt: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    risk_per_trade_pct: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.01"))
    stop_trigger_price_type: Mapped[str] = mapped_column(String(16), default="LAST")
    take_profit_trigger_price_type: Mapped[str] = mapped_column(String(16), default="LAST")
    protection_expiration_seconds: Mapped[int] = mapped_column(Integer, default=604800)
    target_leverage: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("1"))
    status: Mapped[str] = mapped_column(String(16), default="PAUSED")
    version: Mapped[int] = mapped_column(Integer, default=1)
    archived: Mapped[bool] = mapped_column(Boolean, default=False)

    # Provenance — Gate template identity (never shares RUNNING with Gate)
    source_venue: Mapped[str] = mapped_column(String(16), default="local")
    source_strategy_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    source_version: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class SystemSetting(Base):
    __tablename__ = "system_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    execution_mode: Mapped[str] = mapped_column(String(16), default="DRY_RUN")
    kill_switch: Mapped[bool] = mapped_column(Boolean, default=False)
    default_symbol: Mapped[str] = mapped_column(String(32), default="XAUUSD")
    gate_api_base: Mapped[str] = mapped_column(String(256), default="http://127.0.0.1:8000")
    mt5_terminal_path: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    mt5_login: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    mt5_password: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    mt5_server: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    symbol_map_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    mt5_status: Mapped[str] = mapped_column(String(32), default="UNVERIFIED")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
