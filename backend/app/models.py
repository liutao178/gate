from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.core.clock import utcnow


class Base(DeclarativeBase):
    pass


class Strategy(Base):
    __tablename__ = "strategies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    strategy_type: Mapped[str] = mapped_column(String(32), nullable=False)
    market_type: Mapped[str] = mapped_column(String(16), default="futures")
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), default="15m")
    params_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    enable_ai_filter: Mapped[bool] = mapped_column(Boolean, default=True)
    ai_min_interval_seconds: Mapped[int] = mapped_column(Integer, default=60)
    ai_daily_call_limit: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    ai_daily_token_limit: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    ai_daily_cost_limit_usd: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    stop_trigger_price_type: Mapped[str] = mapped_column(String(16), default="MARK")
    take_profit_trigger_price_type: Mapped[str] = mapped_column(String(16), default="MARK")
    protection_expiration_seconds: Mapped[int] = mapped_column(Integer, default=604800)
    target_leverage: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("1"))
    custom_prompt: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    risk_per_trade_pct: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.01"))
    status: Mapped[str] = mapped_column(String(16), default="PAUSED")
    version: Mapped[int] = mapped_column(Integer, default=1)
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    total_trades: Mapped[int] = mapped_column(Integer, default=0)
    win_trades: Mapped[int] = mapped_column(Integer, default=0)
    realized_pnl: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0"))
    last_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Position(Base):
    __tablename__ = "positions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_id: Mapped[Optional[int]] = mapped_column(ForeignKey("strategies.id"), nullable=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    market_type: Mapped[str] = mapped_column(String(16), default="futures")
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(28, 12), default=Decimal("0"))
    entry_price: Mapped[Decimal] = mapped_column(Numeric(28, 12), default=Decimal("0"))
    stop_loss_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(28, 12), nullable=True)
    take_profit_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(28, 12), nullable=True)
    position_mode: Mapped[str] = mapped_column(String(16), default="single")
    pos_margin_mode: Mapped[str] = mapped_column(String(16), default="cross")
    leverage: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("1"))
    execution_mode: Mapped[str] = mapped_column(String(16), default="DRY_RUN")
    status: Mapped[str] = mapped_column(String(32), default="OPEN")
    exchange_position_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    stop_trigger_price_type: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    take_profit_trigger_price_type: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    protection_expiration: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    protection_order_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    stop_version: Mapped[int] = mapped_column(Integer, default=1)
    unrealized_pnl: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0"))
    # --- P0 additions: TP conditional order id, multiplier, close bookkeeping ---
    take_profit_order_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    entry_order_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)  # client_order_id of the entry
    contract_multiplier: Mapped[Decimal] = mapped_column(Numeric(28, 12), default=Decimal("1"))
    realized_pnl: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0"))
    exit_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(28, 12), nullable=True)
    close_reason: Mapped[Optional[str]] = mapped_column(String(48), nullable=True)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_reconciled_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    opened_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class TradeOrder(Base):
    __tablename__ = "trade_orders"
    __table_args__ = (UniqueConstraint("client_order_id", name="uq_client_order_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_order_id: Mapped[str] = mapped_column(String(64), nullable=False)
    strategy_id: Mapped[Optional[int]] = mapped_column(ForeignKey("strategies.id"), nullable=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    exec_channel: Mapped[str] = mapped_column(String(32), default="GATE_API")
    quantity: Mapped[Decimal] = mapped_column(Numeric(28, 12), default=Decimal("0"))
    price: Mapped[Optional[Decimal]] = mapped_column(Numeric(28, 12), nullable=True)
    stop_loss: Mapped[Optional[Decimal]] = mapped_column(Numeric(28, 12), nullable=True)
    take_profit: Mapped[Optional[Decimal]] = mapped_column(Numeric(28, 12), nullable=True)
    realized_pnl: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0"))
    execution_mode: Mapped[str] = mapped_column(String(16), default="DRY_RUN")
    status: Mapped[str] = mapped_column(String(32), default="CREATED")
    exchange_order_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    order_type: Mapped[str] = mapped_column(String(16), default="LIMIT")
    time_in_force: Mapped[str] = mapped_column(String(8), default="GTC")
    requested_quantity: Mapped[Decimal] = mapped_column(Numeric(28, 12), default=Decimal("0"))
    filled_quantity: Mapped[Decimal] = mapped_column(Numeric(28, 12), default=Decimal("0"))
    average_fill_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(28, 12), nullable=True)
    fee_amount: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0"))
    fee_currency: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    cancel_reason: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    reserved_open_order_risk: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0"))
    reservation_released_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_error_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    last_error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # exchange conditional-order ids placed together with the entry order (for adoption)
    protection_json: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    rate_limit_retry_count: Mapped[int] = mapped_column(Integer, default=0)
    last_rate_limit_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    acknowledged_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    fills: Mapped[list["TradeFill"]] = relationship(back_populates="order")


class TradeFill(Base):
    __tablename__ = "trade_fills"
    __table_args__ = (UniqueConstraint("exchange_fill_id", name="uq_exchange_fill_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    exchange_fill_id: Mapped[str] = mapped_column(String(64), nullable=False)
    order_id: Mapped[int] = mapped_column(ForeignKey("trade_orders.id"), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(28, 12), default=Decimal("0"))
    price: Mapped[Decimal] = mapped_column(Numeric(28, 12), default=Decimal("0"))
    fee_amount: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0"))
    fee_currency: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    filled_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    raw_event_summary: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)

    order: Mapped["TradeOrder"] = relationship(back_populates="fills")


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    trigger_source: Mapped[str] = mapped_column(String(32), default="FAST_SIGNAL")
    signal_direction: Mapped[str] = mapped_column(String(8), default="NONE")
    indicators_snapshot: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    ai_approved: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    ai_confidence: Mapped[Optional[float]] = mapped_column(nullable=True)
    ai_reasoning: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    ai_source: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    ai_provider: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    ai_model: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    ai_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    prompt_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    estimated_cost_usd: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    risk_approved: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    risk_reason: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    final_action: Mapped[str] = mapped_column(String(32), default="NO_SIGNAL")
    run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    request_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    rate_limit_event: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    position_mode_snapshot: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class StrategyRun(Base):
    __tablename__ = "strategy_runs"
    __table_args__ = (UniqueConstraint("run_id", name="uq_run_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    strategy_id: Mapped[int] = mapped_column(ForeignKey("strategies.id"), nullable=False)
    strategy_version: Mapped[int] = mapped_column(Integer, default=1)
    trigger_source: Mapped[str] = mapped_column(String(32), default="MANUAL_TEST")
    status: Mapped[str] = mapped_column(String(16), default="QUEUED")
    stage_summary_json: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    error_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class SystemSetting(Base):
    __tablename__ = "system_settings"

    risk_profile: Mapped[str] = mapped_column(String(16), default="CUSTOM", server_default="CUSTOM")
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    execution_mode: Mapped[str] = mapped_column(String(16), default="DRY_RUN")
    mock_market: Mapped[bool] = mapped_column(Boolean, default=True)
    kill_switch: Mapped[bool] = mapped_column(Boolean, default=False)
    bind_host: Mapped[str] = mapped_column(String(64), default="127.0.0.1")
    account_equity_usdt: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("10000"))
    daily_max_loss_usdt: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("300"))
    max_open_positions: Mapped[int] = mapped_column(Integer, default=3)
    max_position_notional_pct: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.25"))
    cooldown_seconds: Mapped[int] = mapped_column(Integer, default=900)
    max_total_notional_pct: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.50"))
    max_leverage: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("5"))
    min_margin_ratio: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.20"))
    max_unrealized_loss_usdt: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("200"))
    max_drawdown_pct: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.15"))
    max_consecutive_losses: Mapped[int] = mapped_column(Integer, default=5)
    max_slippage_pct: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.005"))
    max_price_deviation_pct: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.01"))
    min_notional_usdt: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("5"))
    min_stop_distance_pct: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.003"))
    max_stop_distance_pct: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.05"))
    daily_loss_limit_pct: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.05"))
    strategy_daily_loss_pct: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.03"))
    consecutive_loss_pause_count: Mapped[int] = mapped_column(Integer, default=4)
    consecutive_loss_pause_hours: Mapped[int] = mapped_column(Integer, default=4)
    max_orders_per_day: Mapped[int] = mapped_column(Integer, default=100)
    max_unprotected_ms: Mapped[int] = mapped_column(Integer, default=3000)
    funding_rate_max: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.001"))
    margin_ratio_warn: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("3.0"))
    margin_ratio_reduce: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("1.5"))
    max_exposure_multiple: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("3"))
    ai_timeout_ms: Mapped[int] = mapped_column(Integer, default=8000)
    auto_flatten_on_drift: Mapped[bool] = mapped_column(Boolean, default=False)
    # Automatic liquidation-distance reduction SHIPS ON (docs/Gate-v1.0.10-行情可靠性.md §2.5): the
    # alternative — seeing a CRITICAL alert and doing nothing — is the worse failure. Opt out per install.
    margin_auto_reduce: Mapped[bool] = mapped_column(Boolean, default=True)
    # margin_reduce_ratio = max fraction of a cross position cut per liq-guard step (docs §23.8 liq_reduce_max_step_pct)
    margin_reduce_ratio: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.5"))
    # Liquidation-distance guard (docs/Gate-v1.0.9-防爆仓专项.md §23.3 / §23.8); room = |mark - liq| / mark
    liq_watch_distance_pct: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.10"))
    liq_warn_distance_pct: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.05"))
    liq_critical_distance_pct: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.03"))
    liq_flatten_distance_pct: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.015"))
    liq_target_distance_pct: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.06"))
    liq_reduce_cooldown_sec: Mapped[int] = mapped_column(Integer, default=30)
    liq_monitor_interval_sec: Mapped[int] = mapped_column(Integer, default=5)
    min_liq_distance_pct: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.08"))
    stop_to_liq_ratio_max: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.5"))
    liq_maintenance_rate_assumed: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0.005"))
    liq_auto_lower_leverage: Mapped[bool] = mapped_column(Boolean, default=True)
    alert_webhook_url: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    alert_silence_seconds: Mapped[int] = mapped_column(Integer, default=300)
    max_open_orders: Mapped[int] = mapped_column(Integer, default=20)
    open_limit_timeout_seconds: Mapped[int] = mapped_column(Integer, default=15)
    max_market_data_age_ms: Mapped[int] = mapped_column(Integer, default=3000)
    trading_day_timezone: Mapped[str] = mapped_column(String(64), default="Asia/Shanghai")
    dashboard_poll_interval_seconds: Mapped[int] = mapped_column(Integer, default=5)
    reconcile_interval_seconds: Mapped[int] = mapped_column(Integer, default=60)
    gate_write_min_interval_ms: Mapped[int] = mapped_column(Integer, default=20)
    gate_cancel_min_interval_ms: Mapped[int] = mapped_column(Integer, default=10)
    gate_rate_limit_backoff_ms: Mapped[int] = mapped_column(Integer, default=200)
    protective_order_priority: Mapped[bool] = mapped_column(Boolean, default=True)
    ai_min_interval_seconds: Mapped[int] = mapped_column(Integer, default=60)
    ai_max_calls_per_minute: Mapped[int] = mapped_column(Integer, default=10)
    ai_max_concurrency: Mapped[int] = mapped_column(Integer, default=3)
    ai_daily_call_limit: Mapped[int] = mapped_column(Integer, default=500)
    ai_daily_token_limit: Mapped[int] = mapped_column(Integer, default=500000)
    ai_daily_cost_limit_usd: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("10"))
    funding_adverse_window_minutes: Mapped[int] = mapped_column(Integer, default=15)
    max_expected_funding_cost_pct_of_risk_budget: Mapped[Decimal] = mapped_column(
        Numeric(18, 8), default=Decimal("0.10")
    )
    block_on_stale_funding_data: Mapped[bool] = mapped_column(Boolean, default=True)
    funding_cache_max_seconds: Mapped[int] = mapped_column(Integer, default=60)
    allowed_symbols_json: Mapped[list[str]] = mapped_column(
        JSON, default=lambda: ["BTC_USDT", "ETH_USDT", "SOL_USDT"]
    )
    ai_provider: Mapped[str] = mapped_column(String(16), default="openai")
    openai_secret_ref: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    openai_base_url: Mapped[str] = mapped_column(String(256), default="https://api.openai.com/v1")
    openai_model: Mapped[str] = mapped_column(String(64), default="gpt-4o-mini")
    openai_api_key_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    ai_failure_policy: Mapped[str] = mapped_column(String(16), default="BLOCK_OPEN")
    gate_testnet_secret_ref: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    gate_live_secret_ref: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    gate_testnet_api_key_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    gate_testnet_api_secret_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    gate_live_api_key_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    gate_live_api_secret_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    gate_testnet_base_url: Mapped[str] = mapped_column(
        String(256), default="https://api-testnet.gateapi.io/api/v4"
    )
    gate_live_base_url: Mapped[str] = mapped_column(String(256), default="https://api.gateio.ws/api/v4")
    gate_status: Mapped[str] = mapped_column(String(16), default="UNVERIFIED")
    ai_calls_used_today: Mapped[int] = mapped_column(Integer, default=0)
    ai_tokens_used_today: Mapped[int] = mapped_column(Integer, default=0)
    ai_cost_used_today_usd: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0"))
    ai_budget_day: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    boot_stage: Mapped[str] = mapped_column(String(32), default="BOOTING")
    reconcile_ok: Mapped[bool] = mapped_column(Boolean, default=False)
    equity_peak_usdt: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class OrderIntent(Base):
    __tablename__ = "order_intents"
    __table_args__ = (UniqueConstraint("client_order_id", name="uq_intent_client_order_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_order_id: Mapped[str] = mapped_column(String(64), nullable=False)
    strategy_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    order_type: Mapped[str] = mapped_column(String(16), default="LIMIT")
    quantity: Mapped[Decimal] = mapped_column(Numeric(28, 12), default=Decimal("0"))
    price: Mapped[Optional[Decimal]] = mapped_column(Numeric(28, 12), nullable=True)
    reduce_only: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(16), default="PENDING")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    exchange_order_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class PositionStop(Base):
    __tablename__ = "position_stops"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    position_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    stop_price: Mapped[Decimal] = mapped_column(Numeric(28, 12), nullable=False)
    qty: Mapped[Decimal] = mapped_column(Numeric(28, 12), default=Decimal("0"))
    version: Mapped[int] = mapped_column(Integer, default=1)
    protection_order_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    price_type: Mapped[str] = mapped_column(String(16), default="MARK")
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class StrategyMetric(Base):
    __tablename__ = "strategy_metrics"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(16), default="LIVE")  # LIVE | BACKTEST
    trade_count: Mapped[int] = mapped_column(Integer, default=0)
    win_rate: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0"))
    profit_factor: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0"))
    expectancy: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0"))
    max_drawdown: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0"))
    sharpe: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    calmar: Mapped[Optional[Decimal]] = mapped_column(Numeric(18, 8), nullable=True)
    realized_pnl: Mapped[Decimal] = mapped_column(Numeric(18, 8), default=Decimal("0"))
    meta_json: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Alert(Base):
    __tablename__ = "alerts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    level: Mapped[str] = mapped_column(String(8), default="P1")
    title: Mapped[str] = mapped_column(String(256), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    dedupe_key: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)
    payload_json: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    delivered: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ReconciliationRun(Base):
    __tablename__ = "reconciliation_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trigger: Mapped[str] = mapped_column(String(32), default="PERIODIC")  # BOOT | EVENT | PERIODIC
    symbol: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    ok: Mapped[bool] = mapped_column(Boolean, default=False)
    drift_count: Mapped[int] = mapped_column(Integer, default=0)
    actions_json: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# --- NewsIntel (v1.1.1) ---


class NiCalendarEvent(Base):
    __tablename__ = "ni_calendar_events"
    __table_args__ = (UniqueConstraint("source", "external_id", name="uq_ni_cal_source_ext"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    external_id: Mapped[str] = mapped_column(String(128), nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False, default="template")
    title: Mapped[str] = mapped_column(String(256), nullable=False)
    country: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    category: Mapped[str] = mapped_column(String(32), default="MACRO_DATA")
    severity: Mapped[str] = mapped_column(String(8), default="A")
    scope: Mapped[str] = mapped_column(String(16), default="ALL")
    symbols_json: Mapped[Optional[list[str]]] = mapped_column(JSON, nullable=True)
    decision_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    press_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    forecast: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    previous: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    actual: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    source_url: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    reference_only: Mapped[bool] = mapped_column(Boolean, default=False)
    disabled: Mapped[bool] = mapped_column(Boolean, default=False)
    raw_json: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class NiWindowState(Base):
    __tablename__ = "ni_window_state"
    __table_args__ = (UniqueConstraint("window_id", name="uq_ni_window_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    window_id: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(16), default="SCHEDULED")
    kind: Mapped[str] = mapped_column(String(16), default="WINDOW")  # WINDOW | COOLDOWN
    scope: Mapped[str] = mapped_column(String(16), default="ALL")
    symbols_json: Mapped[Optional[list[str]]] = mapped_column(JSON, nullable=True)
    severity: Mapped[str] = mapped_column(String(8), default="A")
    title: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    event_ids_json: Mapped[Optional[list[int]]] = mapped_column(JSON, nullable=True)
    start_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    end_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    entered_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    exited_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    extensions: Mapped[int] = mapped_column(Integer, default=0)
    merged_from_json: Mapped[Optional[list[str]]] = mapped_column(JSON, nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    archived_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class NiConstraintSnapshot(Base):
    __tablename__ = "ni_constraint_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    window_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    rules_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class NiNewsItem(Base):
    __tablename__ = "ni_news_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(64), nullable=False, default="manual")
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    body: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    url: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    category: Mapped[str] = mapped_column(String(32), default="CRYPTO_NATIVE")
    tags_json: Mapped[Optional[list[str]]] = mapped_column(JSON, nullable=True)
    severity: Mapped[str] = mapped_column(String(8), default="C")
    confidence: Mapped[str] = mapped_column(String(16), default="medium")
    review_status: Mapped[str] = mapped_column(String(16), default="none")  # none/pending/valid/false_positive
    scope: Mapped[str] = mapped_column(String(16), default="ALL")
    symbols_json: Mapped[Optional[list[str]]] = mapped_column(JSON, nullable=True)
    raw_json: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class NiConfirmMetric(Base):
    __tablename__ = "ni_confirm_metrics"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    metric_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    value_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    as_of: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    is_eod: Mapped[bool] = mapped_column(Boolean, default=True)
    source: Mapped[str] = mapped_column(String(64), default="unknown")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class NiSourceHealth(Base):
    __tablename__ = "ni_source_health"
    __table_args__ = (UniqueConstraint("source", name="uq_ni_source"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(16), default="OK")
    last_ok_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    detail: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class NiSetting(Base):
    __tablename__ = "ni_settings"
    __table_args__ = (UniqueConstraint("key", name="uq_ni_setting_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(128), nullable=False)
    value_json: Mapped[Any] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class NiRawPayload(Base):
    __tablename__ = "ni_raw_payload"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    payload_blob: Mapped[str] = mapped_column(Text, nullable=False)


class NiReduceProgress(Base):
    __tablename__ = "ni_reduce_progress"
    __table_args__ = (UniqueConstraint("window_id", "position_key", name="uq_ni_reduce_win_pos"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    window_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    position_key: Mapped[str] = mapped_column(String(64), nullable=False)
    target_qty: Mapped[Decimal] = mapped_column(Numeric(28, 12), nullable=False)
    filled_qty: Mapped[Decimal] = mapped_column(Numeric(28, 12), default=Decimal("0"))
    status: Mapped[str] = mapped_column(String(16), default="PENDING")  # PENDING/DONE/REDUCE_STUCK
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class NiNonce(Base):
    __tablename__ = "ni_nonce"
    __table_args__ = (UniqueConstraint("nonce", name="uq_ni_nonce"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    nonce: Mapped[str] = mapped_column(String(128), nullable=False)
    seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class NiOrderClass(Base):
    __tablename__ = "ni_order_class"
    __table_args__ = (UniqueConstraint("order_id", name="uq_ni_order_class_oid"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[str] = mapped_column(String(128), nullable=False)
    class_name: Mapped[str] = mapped_column(String(32), nullable=False)
    decided_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
