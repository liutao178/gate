from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import AI_PROVIDER_PRESETS, GATE_CANCEL_MAX_RPS, GATE_WRITE_MAX_RPS
from app.core.gate_client import gate_client
from app.core.openai_agent import openai_agent
from app.core.reconciler import TERMINAL_INTENT
from app.core.risk_profiles import PRESETS
from app.core.shared_bus import bus
from app.database import get_db, get_system_settings
from app.models import AuditLog, OrderIntent, Position, Strategy, SystemSetting, TradeOrder
from app.schemas import ApiResponse, SettingsOut, SettingsUpdate

router = APIRouter(prefix="/api/settings", tags=["settings"])


def _rid() -> str:
    return uuid.uuid4().hex


def _mask(secret: Optional[str]) -> Optional[str]:
    if not secret:
        return None
    if len(secret) <= 4:
        return "****"
    return "*" * (len(secret) - 4) + secret[-4:]


def _mask_key(key: Optional[str]) -> Optional[str]:
    """API key id (not the secret): first 4 + last 4 so you can tell which key is configured."""
    if not key:
        return None
    if len(key) <= 10:
        return "****"
    return f"{key[:4]}{'*' * (len(key) - 8)}{key[-4:]}"


def settings_to_out(row) -> SettingsOut:
    return SettingsOut(
        risk_profile=row.risk_profile,
        risk_presets=PRESETS,
        execution_mode=row.execution_mode,
        mock_market=row.mock_market,
        kill_switch=row.kill_switch,
        bind_host=row.bind_host,
        account_equity_usdt=row.account_equity_usdt,
        daily_max_loss_usdt=row.daily_max_loss_usdt,
        max_open_positions=row.max_open_positions,
        max_position_notional_pct=row.max_position_notional_pct,
        cooldown_seconds=row.cooldown_seconds,
        max_total_notional_pct=row.max_total_notional_pct,
        max_leverage=row.max_leverage,
        min_margin_ratio=row.min_margin_ratio,
        max_unrealized_loss_usdt=row.max_unrealized_loss_usdt,
        max_drawdown_pct=row.max_drawdown_pct,
        max_consecutive_losses=row.max_consecutive_losses,
        max_slippage_pct=row.max_slippage_pct,
        max_price_deviation_pct=getattr(row, "max_price_deviation_pct", None) or 0.01,
        min_notional_usdt=getattr(row, "min_notional_usdt", None) or 5,
        min_stop_distance_pct=getattr(row, "min_stop_distance_pct", None) or 0.003,
        max_stop_distance_pct=getattr(row, "max_stop_distance_pct", None) or 0.05,
        daily_loss_limit_pct=getattr(row, "daily_loss_limit_pct", None) or 0.05,
        strategy_daily_loss_pct=getattr(row, "strategy_daily_loss_pct", None) or 0.03,
        consecutive_loss_pause_count=getattr(row, "consecutive_loss_pause_count", None) or 4,
        consecutive_loss_pause_hours=getattr(row, "consecutive_loss_pause_hours", None) or 4,
        max_orders_per_day=getattr(row, "max_orders_per_day", None) or 100,
        max_unprotected_ms=getattr(row, "max_unprotected_ms", None) or 3000,
        funding_rate_max=getattr(row, "funding_rate_max", None) or 0.001,
        margin_ratio_warn=getattr(row, "margin_ratio_warn", None) or 3.0,
        margin_ratio_reduce=getattr(row, "margin_ratio_reduce", None) or 1.5,
        max_exposure_multiple=getattr(row, "max_exposure_multiple", None) or 3,
        ai_timeout_ms=getattr(row, "ai_timeout_ms", None) or 8000,
        auto_flatten_on_drift=bool(getattr(row, "auto_flatten_on_drift", False)),
        margin_auto_reduce=bool(getattr(row, "margin_auto_reduce", True)),
        margin_reduce_ratio=row.margin_reduce_ratio or Decimal("0.5"),
        liq_watch_distance_pct=getattr(row, "liq_watch_distance_pct", None) or Decimal("0.10"),
        liq_warn_distance_pct=getattr(row, "liq_warn_distance_pct", None) or Decimal("0.05"),
        liq_critical_distance_pct=getattr(row, "liq_critical_distance_pct", None) or Decimal("0.03"),
        liq_flatten_distance_pct=getattr(row, "liq_flatten_distance_pct", None) or Decimal("0.015"),
        liq_target_distance_pct=getattr(row, "liq_target_distance_pct", None) or Decimal("0.06"),
        liq_reduce_cooldown_sec=getattr(row, "liq_reduce_cooldown_sec", None) or 30,
        liq_monitor_interval_sec=getattr(row, "liq_monitor_interval_sec", None) or 5,
        min_liq_distance_pct=(
            Decimal("0.08")
            if getattr(row, "min_liq_distance_pct", None) is None
            else row.min_liq_distance_pct
        ),
        stop_to_liq_ratio_max=getattr(row, "stop_to_liq_ratio_max", None) or Decimal("0.5"),
        liq_maintenance_rate_assumed=getattr(row, "liq_maintenance_rate_assumed", None) or Decimal("0.005"),
        liq_auto_lower_leverage=bool(getattr(row, "liq_auto_lower_leverage", True)),
        alert_webhook_url=getattr(row, "alert_webhook_url", None),
        alert_silence_seconds=getattr(row, "alert_silence_seconds", None) or 300,
        max_open_orders=row.max_open_orders,
        open_limit_timeout_seconds=row.open_limit_timeout_seconds,
        max_market_data_age_ms=row.max_market_data_age_ms,
        trading_day_timezone=row.trading_day_timezone,
        dashboard_poll_interval_seconds=row.dashboard_poll_interval_seconds,
        reconcile_interval_seconds=row.reconcile_interval_seconds,
        gate_write_min_interval_ms=row.gate_write_min_interval_ms,
        gate_cancel_min_interval_ms=row.gate_cancel_min_interval_ms,
        gate_rate_limit_backoff_ms=row.gate_rate_limit_backoff_ms,
        protective_order_priority=row.protective_order_priority,
        ai_min_interval_seconds=row.ai_min_interval_seconds,
        ai_max_calls_per_minute=row.ai_max_calls_per_minute,
        ai_max_concurrency=row.ai_max_concurrency,
        ai_daily_call_limit=row.ai_daily_call_limit,
        ai_daily_token_limit=row.ai_daily_token_limit,
        ai_daily_cost_limit_usd=row.ai_daily_cost_limit_usd,
        funding_adverse_window_minutes=row.funding_adverse_window_minutes,
        max_expected_funding_cost_pct_of_risk_budget=row.max_expected_funding_cost_pct_of_risk_budget,
        block_on_stale_funding_data=row.block_on_stale_funding_data,
        funding_cache_max_seconds=row.funding_cache_max_seconds,
        allowed_symbols_json=row.allowed_symbols_json or [],
        ai_provider=row.ai_provider,
        openai_base_url=row.openai_base_url,
        openai_model=row.openai_model,
        openai_api_key_configured=bool(row.openai_api_key_enc),
        openai_api_key_mask=_mask(row.openai_api_key_enc),
        ai_failure_policy=row.ai_failure_policy,
        gate_testnet_base_url=row.gate_testnet_base_url,
        gate_live_base_url=row.gate_live_base_url,
        gate_testnet_configured=bool(row.gate_testnet_api_key_enc and row.gate_testnet_api_secret_enc),
        gate_live_configured=bool(row.gate_live_api_key_enc and row.gate_live_api_secret_enc),
        gate_testnet_api_key_mask=_mask_key(row.gate_testnet_api_key_enc),
        gate_testnet_api_secret_mask=_mask(row.gate_testnet_api_secret_enc),
        gate_live_api_key_mask=_mask_key(row.gate_live_api_key_enc),
        gate_live_api_secret_mask=_mask(row.gate_live_api_secret_enc),
        gate_status=getattr(row, "gate_status", None) or gate_client.status,
        ai_calls_used_today=row.ai_calls_used_today,
        ai_tokens_used_today=row.ai_tokens_used_today,
        ai_cost_used_today_usd=row.ai_cost_used_today_usd,
        boot_stage=row.boot_stage,
        reconcile_ok=bool(getattr(row, "reconcile_ok", False)),
    )


@router.get("", response_model=ApiResponse)
async def get_settings(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    row = await get_system_settings(db)
    return ApiResponse(request_id=_rid(), data=settings_to_out(row).model_dump(mode="json"))


async def _guard_account_change(db: AsyncSession, row: SystemSetting, data: dict) -> None:
    next_mode = data.get("execution_mode", row.execution_mode)
    if next_mode not in {"TESTNET", "LIVE", "DRY_RUN"}:
        raise HTTPException(status_code=400, detail="无效的交易环境")
    for mode in ("TESTNET", "LIVE"):
        prefix = f"gate_{mode.lower()}_"
        changed = any(
            data.get(prefix + field) and data[prefix + field] != getattr(row, prefix + field + "_enc")
            for field in ("api_key", "api_secret")
        )
        base = prefix + "base_url"
        if not changed and data.get(base, getattr(row, base)) == getattr(row, base):
            continue
        history = select(Position.id).where(Position.execution_mode == mode).union_all(
            select(TradeOrder.id).where(TradeOrder.execution_mode == mode)
        )
        if await db.scalar(history.limit(1)) is not None:
            raise HTTPException(status_code=409, detail=f"{mode} 已有交易记录，禁止直接更换账户。请先核对持仓、挂单并备份隔离历史。")
        if mode == row.execution_mode and getattr(row, prefix + "api_key_enc"):
            raise HTTPException(status_code=409, detail="不支持在当前交易环境热换密钥，请先暂停策略并切到 DRY_RUN。")
    if next_mode == row.execution_mode:
        return
    for query in (
        select(Strategy.id).where(Strategy.status == "RUNNING"),
        select(Position.id).where(Position.status != "CLOSED"),
        select(TradeOrder.id).where(TradeOrder.status.notin_(["FILLED", "CANCELED", "REJECTED", "FAILED", "EXPIRED"])),
        select(OrderIntent.id).where(OrderIntent.status.notin_(TERMINAL_INTENT)),
    ):
        if await db.scalar(query.limit(1)) is not None:
            raise HTTPException(status_code=409, detail="存在运行中策略、持仓或未完结订单，禁止切换交易环境。")


RISK_FIELDS = frozenset("""
    risk_profile account_equity_usdt daily_max_loss_usdt max_open_positions max_position_notional_pct
    cooldown_seconds max_total_notional_pct max_leverage min_margin_ratio max_unrealized_loss_usdt
    max_drawdown_pct max_consecutive_losses max_slippage_pct max_price_deviation_pct min_notional_usdt
    min_stop_distance_pct max_stop_distance_pct daily_loss_limit_pct strategy_daily_loss_pct
    consecutive_loss_pause_count consecutive_loss_pause_hours max_orders_per_day max_unprotected_ms
    funding_rate_max margin_ratio_warn margin_ratio_reduce max_exposure_multiple auto_flatten_on_drift
    margin_auto_reduce margin_reduce_ratio min_liq_distance_pct stop_to_liq_ratio_max max_open_orders
    open_limit_timeout_seconds max_market_data_age_ms trading_day_timezone reconcile_interval_seconds
    protective_order_priority funding_adverse_window_minutes max_expected_funding_cost_pct_of_risk_budget
    block_on_stale_funding_data funding_cache_max_seconds allowed_symbols_json
""".split()) | {field for field in SettingsUpdate.model_fields if field.startswith("liq_")}


def _guard_risk_change(row: SystemSetting, data: dict) -> None:
    current = row.execution_mode
    target = data.get("execution_mode", current)
    changed = {key for key in RISK_FIELDS.intersection(data) if data[key] != getattr(row, key)}
    if changed and "LIVE" in (current, target):
        raise HTTPException(409, "实盘或切换实盘时禁止修改全局风控。请先单独切至非实盘，调整后再确认。")
    if any(data[key] is None for key in changed):
        raise HTTPException(400, "风控参数不能清空。")
    if "account_equity_usdt" in changed and (current != "DRY_RUN" or target != "DRY_RUN"):
        raise HTTPException(409, "仅 DRY_RUN 可修改模拟权益。")
    profile = data.get("risk_profile", row.risk_profile)
    if profile != "CUSTOM" and profile not in PRESETS:
        raise HTTPException(400, "未知风险模式。")
    if profile in PRESETS:
        for key in ("daily_loss_limit_pct", "max_leverage"):
            limit = PRESETS[profile][key]
            if key in changed and data[key] > limit:
                raise HTTPException(400, "日亏或杠杆超过所选模式上限。")
            if "risk_profile" in changed:
                data[key] = min(data.get(key, getattr(row, key)), limit)
    if target == "LIVE" or profile in PRESETS:
        def value(key):
            return data.get(key, getattr(row, key))

        if not (value("margin_auto_reduce") and value("liq_auto_lower_leverage")
                and value("protective_order_priority") and value("min_liq_distance_pct") > 0
                and 0 < value("margin_reduce_ratio") <= 1 and 0 < value("stop_to_liq_ratio_max") < 1
                and 0 < value("max_unprotected_ms") <= 3000
                and value("liq_watch_distance_pct") > value("liq_warn_distance_pct")
                > value("liq_critical_distance_pct") > value("liq_flatten_distance_pct") > 0
                and value("liq_target_distance_pct") > value("liq_warn_distance_pct")):
            raise HTTPException(400, "实盘和预设模式要求强平预检、自动降杠杆、自动处置及保护性平仓优先，且止损须早于强平。")
    for key in changed & {"daily_loss_limit_pct", "strategy_daily_loss_pct", "max_open_positions",
                          "max_leverage", "daily_max_loss_usdt", "max_exposure_multiple", "account_equity_usdt"}:
        if data[key] <= 0:
            raise HTTPException(400, f"{key} 必须大于零。")


@router.put("", response_model=ApiResponse)
async def put_settings(body: SettingsUpdate, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    row = await get_system_settings(db)
    data = body.model_dump(exclude_unset=True)
    orig_mode = row.execution_mode
    orig_equity = row.account_equity_usdt
    _guard_risk_change(row, data)

    if "gate_write_min_interval_ms" in data:
        if data["gate_write_min_interval_ms"] < int(1000 / GATE_WRITE_MAX_RPS):
            raise HTTPException(status_code=400, detail="write interval exceeds Gate 100 r/s ceiling")
    if "gate_cancel_min_interval_ms" in data:
        if data["gate_cancel_min_interval_ms"] < int(1000 / GATE_CANCEL_MAX_RPS):
            raise HTTPException(status_code=400, detail="cancel interval exceeds Gate 200 r/s ceiling")

    if any(k.startswith("liq_") and k.endswith("_distance_pct") for k in data):
        d = {
            k: Decimal(str(data.get(k, getattr(row, k, None) or default)))
            for k, default in (
                ("liq_watch_distance_pct", "0.10"),
                ("liq_warn_distance_pct", "0.05"),
                ("liq_critical_distance_pct", "0.03"),
                ("liq_flatten_distance_pct", "0.015"),
                ("liq_target_distance_pct", "0.06"),
            )
        }
        if not (
            d["liq_watch_distance_pct"]
            > d["liq_warn_distance_pct"]
            > d["liq_critical_distance_pct"]
            > d["liq_flatten_distance_pct"]
        ):
            raise HTTPException(
                status_code=400,
                detail="liq distances must satisfy watch > warn > critical > flatten",
            )
        if d["liq_target_distance_pct"] <= d["liq_warn_distance_pct"]:
            raise HTTPException(
                status_code=400,
                detail="liq_target_distance_pct must be greater than liq_warn_distance_pct",
            )

    if data.get("execution_mode") == "LIVE" and body.confirm_live != "CONFIRM LIVE":
        raise HTTPException(status_code=400, detail="confirm_live must be 'CONFIRM LIVE'")
    await _guard_account_change(db, row, data)
    next_mode = data.get("execution_mode", row.execution_mode)
    for mode in ("testnet", "live"):
        for suffix in ("api_key", "api_secret"):
            field = f"gate_{mode}_{suffix}"
            secret = data.pop(field, None)
            if secret:
                setattr(row, field + "_enc", secret)
        base = f"gate_{mode}_base_url"
        if base in data:
            setattr(row, base, data.pop(base))
    # Testnet/Live always use real Gate market data; force mock off instead of 400.
    if next_mode in {"TESTNET", "LIVE"}:
        data["mock_market"] = False

    if data.get("execution_mode") in {"LIVE", "TESTNET"}:
        row.execution_mode = next_mode
        hc = await gate_client.health_check(row)
        if not hc.get("ok"):
            await db.rollback()
            raise HTTPException(status_code=400, detail=f"Gate not ready for {next_mode}: {hc.get('error')}")
        row.gate_status = hc.get("status", "UNVERIFIED")
    if data.get("execution_mode") == "LIVE":
        db.add(
            AuditLog(
                strategy_id=None,
                symbol="*",
                trigger_source="MANUAL_TEST",
                signal_direction="NONE",
                final_action="NO_SIGNAL",
                risk_reason="CONFIRM_LIVE",
            )
        )

    if data.get("ai_provider") and data["ai_provider"] != row.ai_provider:
        preset = AI_PROVIDER_PRESETS.get(data["ai_provider"])
        if preset:
            if "openai_base_url" not in data:
                data["openai_base_url"] = preset["base_url"]
            if "openai_model" not in data:
                data["openai_model"] = preset["model"]

    openai_key = data.pop("openai_api_key", None)
    if openai_key:
        row.openai_api_key_enc = openai_key
    data.pop("confirm_live", None)

    for k, v in data.items():
        if hasattr(row, k):
            setattr(row, k, v)

    if row.bind_host not in {"127.0.0.1", "localhost"}:
        raise HTTPException(status_code=400, detail="bind_host must be 127.0.0.1")

    # Manually changing equity or switching execution mode re-bases the drawdown peak; otherwise an
    # intentional edit (e.g. 10000 -> 5000 in DRY_RUN) would immediately look like a 50% drawdown.
    if row.execution_mode != orig_mode:
        # A mode switch changes what "equity" even means (simulated vs. the exchange balance), so the
        # old peak is meaningless and ratcheting it forward is what blocked TESTNET on 2026-12-14:
        # peak 9898 (DRY_RUN) vs equity 48 (testnet) = a permanent 99.5% drawdown. Clear it and let
        # the next reconcile seed it from the real account.
        row.equity_peak_usdt = None
    elif row.account_equity_usdt != orig_equity:
        row.equity_peak_usdt = row.account_equity_usdt

    await db.commit()
    if row.execution_mode != orig_mode and row.execution_mode != "DRY_RUN":
        bus.reconcile_ok = False
        bus.trading_ready = False
    await db.refresh(row)
    bus.gate_status = getattr(row, "gate_status", None) or gate_client.status
    return ApiResponse(request_id=_rid(), data=settings_to_out(row).model_dump(mode="json"))


@router.post("/test-openai", response_model=ApiResponse)
async def test_openai(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    row = await get_system_settings(db)
    result = await openai_agent.test_connectivity(row)
    return ApiResponse(request_id=_rid(), ok=bool(result.get("ok")), data=result, message=result.get("error"))


@router.post("/test-gate", response_model=ApiResponse)
async def test_gate(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    row = await get_system_settings(db)
    result = await gate_client.health_check(row)
    row.gate_status = result.get("status") or row.gate_status
    await db.commit()
    bus.gate_status = row.gate_status
    return ApiResponse(request_id=_rid(), ok=bool(result.get("ok")), data=result, message=result.get("error"))
