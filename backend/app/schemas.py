from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator


class AgentDecisionSchema(BaseModel):
    approve: bool
    confidence: float = Field(ge=0.0, le=1.0)
    adjusted_sl_atr: float = Field(ge=0.8, le=3.0)  # clamped to [1.0, 2.5] after parse
    adjusted_tp_atr: float = Field(ge=1.2, le=6.0)  # clamped to [1.5, 6.0] after parse
    reasoning: str


class StrategyCreate(BaseModel):
    name: str
    strategy_type: str
    market_type: str = "futures"
    symbol: str
    timeframe: str = "15m"
    params_json: dict[str, Any] = Field(default_factory=dict)
    enable_ai_filter: bool = True
    ai_min_interval_seconds: int = 60
    custom_prompt: Optional[str] = None
    risk_per_trade_pct: Decimal = Decimal("0.01")
    stop_trigger_price_type: str = "MARK"
    take_profit_trigger_price_type: str = "MARK"
    protection_expiration_seconds: int = Field(default=604800, ge=86400)  # Gate minimum is 1 day
    target_leverage: Decimal = Decimal("1")
    status: str = "PAUSED"


class StrategyUpdate(BaseModel):
    name: Optional[str] = None
    strategy_type: Optional[str] = None
    market_type: Optional[str] = None
    symbol: Optional[str] = None
    timeframe: Optional[str] = None
    params_json: Optional[dict[str, Any]] = None
    enable_ai_filter: Optional[bool] = None
    ai_min_interval_seconds: Optional[int] = None
    custom_prompt: Optional[str] = None
    risk_per_trade_pct: Optional[Decimal] = None
    stop_trigger_price_type: Optional[str] = None
    take_profit_trigger_price_type: Optional[str] = None
    protection_expiration_seconds: Optional[int] = Field(default=None, ge=86400)
    target_leverage: Optional[Decimal] = None
    status: Optional[str] = None


class StrategyOut(BaseModel):
    id: int
    name: str
    strategy_type: str
    market_type: str
    symbol: str
    timeframe: str
    params_json: dict[str, Any]
    enable_ai_filter: bool
    ai_min_interval_seconds: int
    custom_prompt: Optional[str]
    risk_per_trade_pct: Decimal
    stop_trigger_price_type: str
    take_profit_trigger_price_type: str
    protection_expiration_seconds: int
    target_leverage: Decimal
    status: str
    version: int
    archived: bool
    total_trades: int
    win_trades: int
    realized_pnl: Decimal
    last_run_at: Optional[datetime]
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class SettingsUpdate(BaseModel):
    risk_profile: Literal["CUSTOM", "CONSERVATIVE", "BALANCED", "GROWTH"] = "CUSTOM"
    execution_mode: Optional[str] = None
    mock_market: Optional[bool] = None
    kill_switch: Optional[bool] = None
    account_equity_usdt: Optional[Decimal] = None
    daily_max_loss_usdt: Optional[Decimal] = None
    max_open_positions: Optional[int] = None
    max_position_notional_pct: Optional[Decimal] = None
    cooldown_seconds: Optional[int] = None
    max_total_notional_pct: Optional[Decimal] = None
    max_leverage: Optional[Decimal] = None
    min_margin_ratio: Optional[Decimal] = None
    max_unrealized_loss_usdt: Optional[Decimal] = None
    max_drawdown_pct: Optional[Decimal] = None
    max_consecutive_losses: Optional[int] = None
    max_slippage_pct: Optional[Decimal] = None
    max_price_deviation_pct: Optional[Decimal] = None
    min_notional_usdt: Optional[Decimal] = None
    min_stop_distance_pct: Optional[Decimal] = None
    max_stop_distance_pct: Optional[Decimal] = None
    daily_loss_limit_pct: Optional[Decimal] = None
    strategy_daily_loss_pct: Optional[Decimal] = None
    consecutive_loss_pause_count: Optional[int] = None
    consecutive_loss_pause_hours: Optional[int] = None
    max_orders_per_day: Optional[int] = None
    max_unprotected_ms: Optional[int] = None
    funding_rate_max: Optional[Decimal] = None
    margin_ratio_warn: Optional[Decimal] = None
    margin_ratio_reduce: Optional[Decimal] = None
    max_exposure_multiple: Optional[Decimal] = None
    ai_timeout_ms: Optional[int] = None
    auto_flatten_on_drift: Optional[bool] = None
    margin_auto_reduce: Optional[bool] = None
    margin_reduce_ratio: Optional[Decimal] = None
    liq_watch_distance_pct: Optional[Decimal] = Field(default=None, gt=0, lt=1)
    liq_warn_distance_pct: Optional[Decimal] = Field(default=None, gt=0, lt=1)
    liq_critical_distance_pct: Optional[Decimal] = Field(default=None, gt=0, lt=1)
    liq_flatten_distance_pct: Optional[Decimal] = Field(default=None, gt=0, lt=1)
    liq_target_distance_pct: Optional[Decimal] = Field(default=None, gt=0, lt=1)
    liq_reduce_cooldown_sec: Optional[int] = Field(default=None, ge=5, le=3600)
    liq_monitor_interval_sec: Optional[int] = Field(default=None, ge=1, le=60)
    min_liq_distance_pct: Optional[Decimal] = Field(default=None, ge=0, lt=1)
    stop_to_liq_ratio_max: Optional[Decimal] = Field(default=None, gt=0, le=1)
    liq_maintenance_rate_assumed: Optional[Decimal] = Field(default=None, gt=0, lt=0.2)
    liq_auto_lower_leverage: Optional[bool] = None
    alert_webhook_url: Optional[str] = None
    alert_silence_seconds: Optional[int] = None
    max_open_orders: Optional[int] = None
    open_limit_timeout_seconds: Optional[int] = None
    max_market_data_age_ms: Optional[int] = None
    trading_day_timezone: Optional[str] = None
    dashboard_poll_interval_seconds: Optional[int] = None
    reconcile_interval_seconds: Optional[int] = None
    gate_write_min_interval_ms: Optional[int] = None
    gate_cancel_min_interval_ms: Optional[int] = None
    gate_rate_limit_backoff_ms: Optional[int] = None
    protective_order_priority: Optional[bool] = None
    ai_min_interval_seconds: Optional[int] = None
    ai_max_calls_per_minute: Optional[int] = None
    ai_max_concurrency: Optional[int] = None
    ai_daily_call_limit: Optional[int] = None
    ai_daily_token_limit: Optional[int] = None
    ai_daily_cost_limit_usd: Optional[Decimal] = None
    funding_adverse_window_minutes: Optional[int] = None
    max_expected_funding_cost_pct_of_risk_budget: Optional[Decimal] = None
    block_on_stale_funding_data: Optional[bool] = None
    funding_cache_max_seconds: Optional[int] = None
    allowed_symbols_json: Optional[list[str]] = None
    ai_provider: Optional[str] = None
    openai_base_url: Optional[str] = None
    openai_model: Optional[str] = None
    openai_api_key: Optional[str] = None
    ai_failure_policy: Optional[str] = None
    gate_testnet_base_url: Optional[str] = None
    gate_live_base_url: Optional[str] = None
    gate_testnet_api_key: Optional[str] = None
    gate_testnet_api_secret: Optional[str] = None
    gate_live_api_key: Optional[str] = None
    gate_live_api_secret: Optional[str] = None
    confirm_live: Optional[str] = None

    @field_validator("gate_write_min_interval_ms")
    @classmethod
    def validate_write_interval(cls, v: Optional[int]) -> Optional[int]:
        if v is None:
            return v
        if v < 10:
            raise ValueError("gate_write_min_interval_ms must be >= 10 (≤100 r/s Gate ceiling)")
        return v

    @field_validator("gate_cancel_min_interval_ms")
    @classmethod
    def validate_cancel_interval(cls, v: Optional[int]) -> Optional[int]:
        if v is None:
            return v
        if v < 5:
            raise ValueError("gate_cancel_min_interval_ms must be >= 5 (≤200 r/s Gate ceiling)")
        return v


class SettingsOut(BaseModel):
    risk_profile: str = "CUSTOM"
    risk_presets: dict[str, dict[str, Decimal]] = Field(default_factory=dict)
    execution_mode: str
    mock_market: bool
    kill_switch: bool
    bind_host: str
    account_equity_usdt: Decimal
    daily_max_loss_usdt: Decimal
    max_open_positions: int
    max_position_notional_pct: Decimal
    cooldown_seconds: int
    max_total_notional_pct: Decimal
    max_leverage: Decimal
    min_margin_ratio: Decimal
    max_unrealized_loss_usdt: Decimal
    max_drawdown_pct: Decimal
    max_consecutive_losses: int
    max_slippage_pct: Decimal
    max_price_deviation_pct: Decimal = Decimal("0.01")
    min_notional_usdt: Decimal = Decimal("5")
    min_stop_distance_pct: Decimal = Decimal("0.003")
    max_stop_distance_pct: Decimal = Decimal("0.05")
    daily_loss_limit_pct: Decimal = Decimal("0.05")
    strategy_daily_loss_pct: Decimal = Decimal("0.03")
    consecutive_loss_pause_count: int = 4
    consecutive_loss_pause_hours: int = 4
    max_orders_per_day: int = 100
    max_unprotected_ms: int = 3000
    funding_rate_max: Decimal = Decimal("0.001")
    margin_ratio_warn: Decimal = Decimal("3.0")
    margin_ratio_reduce: Decimal = Decimal("1.5")
    max_exposure_multiple: Decimal = Decimal("3")
    ai_timeout_ms: int = 8000
    auto_flatten_on_drift: bool = False
    margin_auto_reduce: bool = True
    margin_reduce_ratio: Decimal = Decimal("0.5")
    liq_watch_distance_pct: Decimal = Decimal("0.10")
    liq_warn_distance_pct: Decimal = Decimal("0.05")
    liq_critical_distance_pct: Decimal = Decimal("0.03")
    liq_flatten_distance_pct: Decimal = Decimal("0.015")
    liq_target_distance_pct: Decimal = Decimal("0.06")
    liq_reduce_cooldown_sec: int = 30
    liq_monitor_interval_sec: int = 5
    min_liq_distance_pct: Decimal = Decimal("0.08")
    stop_to_liq_ratio_max: Decimal = Decimal("0.5")
    liq_maintenance_rate_assumed: Decimal = Decimal("0.005")
    liq_auto_lower_leverage: bool = True
    alert_webhook_url: Optional[str] = None
    alert_silence_seconds: int = 300
    max_open_orders: int
    open_limit_timeout_seconds: int
    max_market_data_age_ms: int
    trading_day_timezone: str
    dashboard_poll_interval_seconds: int
    reconcile_interval_seconds: int
    gate_write_min_interval_ms: int
    gate_cancel_min_interval_ms: int
    gate_rate_limit_backoff_ms: int
    protective_order_priority: bool
    ai_min_interval_seconds: int
    ai_max_calls_per_minute: int
    ai_max_concurrency: int
    ai_daily_call_limit: int
    ai_daily_token_limit: int
    ai_daily_cost_limit_usd: Decimal
    funding_adverse_window_minutes: int
    max_expected_funding_cost_pct_of_risk_budget: Decimal
    block_on_stale_funding_data: bool
    funding_cache_max_seconds: int
    allowed_symbols_json: list[str]
    ai_provider: str
    openai_base_url: str
    openai_model: str
    openai_api_key_configured: bool
    openai_api_key_mask: Optional[str]
    ai_failure_policy: str
    gate_testnet_base_url: str
    gate_live_base_url: str
    gate_testnet_configured: bool
    gate_live_configured: bool
    gate_testnet_api_key_mask: Optional[str] = None
    gate_testnet_api_secret_mask: Optional[str] = None
    gate_live_api_key_mask: Optional[str] = None
    gate_live_api_secret_mask: Optional[str] = None
    gate_status: str
    ai_calls_used_today: int
    ai_tokens_used_today: int
    ai_cost_used_today_usd: Decimal
    boot_stage: str
    reconcile_ok: bool = False

    model_config = {"from_attributes": True}


class ApiResponse(BaseModel):
    request_id: str
    ok: bool = True
    error_code: Optional[str] = None
    message: Optional[str] = None
    data: Optional[Any] = None


class KillSwitchRequest(BaseModel):
    enabled: bool = True


class RunOnceOut(BaseModel):
    run_id: str
    status: str


class StrategyRunOut(BaseModel):
    run_id: str
    strategy_id: int
    strategy_version: int
    trigger_source: str
    status: str
    stage_summary_json: Optional[dict[str, Any]]
    error_code: Optional[str]
    created_at: datetime
    started_at: Optional[datetime]
    finished_at: Optional[datetime]

    model_config = {"from_attributes": True}
