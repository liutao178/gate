from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

from pydantic import BaseModel, Field


class ApiResponse(BaseModel):
    ok: bool = True
    request_id: str = ""
    message: str = ""
    data: Any = None


class StrategyCreate(BaseModel):
    name: str
    strategy_type: str
    market_type: str = "cfd"
    symbol: str = "XAUUSD"
    timeframe: str = "15m"
    params_json: dict[str, Any] = Field(default_factory=dict)
    enable_ai_filter: bool = False
    ai_min_interval_seconds: int = 60
    custom_prompt: Optional[str] = None
    risk_per_trade_pct: Decimal = Decimal("0.01")
    stop_trigger_price_type: str = "LAST"
    take_profit_trigger_price_type: str = "LAST"
    protection_expiration_seconds: int = 604800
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
    protection_expiration_seconds: Optional[int] = None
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
    source_venue: str
    source_strategy_id: Optional[int]
    source_version: Optional[int]
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    latest_metric: Any = None

    model_config = {"from_attributes": True}


class ImportRequest(BaseModel):
    strategy_ids: Optional[list[int]] = None  # None = import all non-archived
    overwrite_params: bool = False  # if True, refresh params from Gate for existing copies
    force_symbol: Optional[str] = None  # e.g. XAUUSD; else use symbol_map


class SettingsUpdate(BaseModel):
    execution_mode: Optional[str] = None
    kill_switch: Optional[bool] = None
    default_symbol: Optional[str] = None
    gate_api_base: Optional[str] = None
    mt5_terminal_path: Optional[str] = None
    mt5_login: Optional[int] = None
    mt5_password: Optional[str] = None
    mt5_server: Optional[str] = None
    symbol_map_json: Optional[dict[str, Any]] = None
