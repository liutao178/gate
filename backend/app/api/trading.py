from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pydantic import BaseModel, Field

from app.core.auto_size_check import build_auto_size_payload, checklist_snapshot
from app.core.gate_client import gate_client
from app.core.kill_switch import cancel_entry_orders
from app.core.pnl import drawdown_pct, settings_day_start, update_equity_peak
from app.core.position_closer import close_position_market
from app.core.shared_bus import bus
from app.database import get_db, get_system_settings
from app.models import Alert, AuditLog, Position, ReconciliationRun, Strategy, TradeOrder
from app.schemas import ApiResponse, KillSwitchRequest

router = APIRouter(prefix="/api/trading", tags=["trading"])


def _rid() -> str:
    return uuid.uuid4().hex


@router.get("/overview", response_model=ApiResponse)
async def overview(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    settings = await get_system_settings(db)
    strategies = (await db.scalars(select(Strategy).where(Strategy.archived.is_(False)))).all()
    running = sum(1 for s in strategies if s.status == "RUNNING")
    positions = (
        await db.scalars(select(Position).where(Position.status.in_(["OPEN", "OPENING", "CLOSING"])))
    ).all()
    today = settings_day_start(settings)  # trading-day boundary (settings.trading_day_timezone)
    intercepts = await db.scalar(
        select(func.count())
        .select_from(AuditLog)
        .where(
            AuditLog.created_at >= today,
            AuditLog.final_action.in_(["AI_REJECTED", "RISK_REJECTED"]),
        )
    )
    triggers = await db.scalar(
        select(func.count()).select_from(AuditLog).where(AuditLog.created_at >= today)
    )
    day_pnl = await db.scalar(
        select(func.coalesce(func.sum(TradeOrder.realized_pnl), 0)).where(TradeOrder.created_at >= today)
    )
    pos_out = []
    exposure = Decimal("0")
    for p in positions:
        mark = bus.latest_marks.get(p.symbol) or bus.latest_prices.get(p.symbol) or p.entry_price
        mult = Decimal(str(p.contract_multiplier or 1))
        upnl = ((mark - p.entry_price) if p.side == "LONG" else (p.entry_price - mark)) * p.quantity * mult
        exposure += abs(mark * p.quantity * mult)
        pos_out.append(
            {
                "id": p.id,
                "strategy_id": p.strategy_id,
                "symbol": p.symbol,
                "side": p.side,
                "quantity": str(p.quantity),
                "entry_price": str(p.entry_price),
                "mark_price": str(mark),
                "stop_loss_price": str(p.stop_loss_price) if p.stop_loss_price is not None else None,
                "take_profit_price": str(p.take_profit_price) if p.take_profit_price is not None else None,
                "position_mode": p.position_mode,
                "pos_margin_mode": p.pos_margin_mode,
                "leverage": str(p.leverage),
                "unrealized_pnl": str(upnl),
                "liq": bus.liq_positions.get(f"{p.symbol}:{p.side}"),
                "protection_order_id": p.protection_order_id,
                "stop_version": getattr(p, "stop_version", 1),
                "stop_trigger_price_type": p.stop_trigger_price_type,
                "status": p.status,
            }
        )
    equity = Decimal(settings.account_equity_usdt)
    if settings.execution_mode != "DRY_RUN" and gate_client.status == "VERIFIED":
        try:
            live_eq = await gate_client.get_equity(settings)
            if live_eq is not None:
                equity = live_eq
                settings.account_equity_usdt = equity
                update_equity_peak(settings, equity)
                await db.commit()
        except Exception:
            pass
    status = bus.status_snapshot()
    return ApiResponse(
        request_id=_rid(),
        data={
            "account_equity_usdt": str(equity),
            "equity_peak_usdt": str(settings.equity_peak_usdt) if settings.equity_peak_usdt is not None else None,
            "drawdown_pct": float(drawdown_pct(settings)),
            "margin_state": bus.margin_state,
            "margin_ratio": bus.margin_ratio,
            "liq_level": bus.liq_level,
            "liq_min_room_pct": (bus.liq_min_room * 100) if bus.liq_min_room is not None else None,
            "today_pnl": str(day_pnl or 0),
            "running_strategies": running,
            "total_strategies": len(strategies),
            "today_triggers": int(triggers or 0),
            "today_intercepts": int(intercepts or 0),
            "exposure_usdt": str(exposure),
            "exposure_pct": float(exposure / equity) if equity else 0,
            "trading_ready": status["trading_ready"] and not settings.kill_switch,
            "boot_stage": settings.boot_stage or status["boot_stage"],
            "execution_mode": settings.execution_mode,
            "mock_market": settings.mock_market,
            "kill_switch": settings.kill_switch,
            "ai_budget": {
                "calls_used": settings.ai_calls_used_today,
                "calls_limit": settings.ai_daily_call_limit,
                "tokens_used": settings.ai_tokens_used_today,
                "tokens_limit": settings.ai_daily_token_limit,
                "cost_used_usd": str(settings.ai_cost_used_today_usd),
                "cost_limit_usd": str(settings.ai_daily_cost_limit_usd),
                "exhausted": bus.ai_budget_exhausted,
                "circuit_open": bus.ai_circuit_open,
            },
            "reconcile_ok": bus.reconcile_ok,
            "gate_status": gate_client.status,
            "channels": status,
            "news_intel": {
                "phase": bus.news_intel.get("phase"),
                "data_trust": bus.news_intel.get("data_trust"),
                "lease_ok": not bool(bus.news_intel.get("lease_expired")),
                "enabled": bus.news_intel.get("enabled"),
                "window_id": bus.news_intel.get("window_id"),
            },
            "positions": pos_out,
            "poll_interval_seconds": settings.dashboard_poll_interval_seconds,
        },
    )


@router.get("/klines", response_model=ApiResponse)
async def klines(
    symbol: str = Query("BTC_USDT"),
    timeframe: str = Query("15m"),
    db: AsyncSession = Depends(get_db),
) -> ApiResponse:
    candles = bus.get_klines(symbol, timeframe)
    markers = []
    orders = (
        await db.scalars(
            select(TradeOrder)
            .where(TradeOrder.symbol == symbol, TradeOrder.status == "FILLED")
            .order_by(TradeOrder.created_at.desc())
            .limit(50)
        )
    ).all()
    for o in orders:
        markers.append(
            {
                "time": int(o.created_at.timestamp()),
                "side": o.side,
                "price": str(o.average_fill_price or o.price or 0),
                "exec_channel": o.exec_channel,
            }
        )
    return ApiResponse(request_id=_rid(), data={"symbol": symbol, "timeframe": timeframe, "candles": candles, "markers": markers})


@router.get("/orders", response_model=ApiResponse)
async def list_orders(
    page: int = 1,
    page_size: int = 20,
    strategy_id: Optional[int] = None,
    execution_mode: Optional[str] = None,
    exec_channel: Optional[str] = None,
    status: Optional[str] = None,
    symbol: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
) -> ApiResponse:
    page_size = min(max(page_size, 1), 100)
    q = select(TradeOrder)
    if strategy_id is not None:
        q = q.where(TradeOrder.strategy_id == strategy_id)
    if execution_mode:
        q = q.where(TradeOrder.execution_mode == execution_mode)
    if exec_channel:
        q = q.where(TradeOrder.exec_channel == exec_channel)
    if status:
        q = q.where(TradeOrder.status == status)
    if symbol:
        q = q.where(TradeOrder.symbol == symbol)
    q = q.order_by(TradeOrder.id.desc()).offset((page - 1) * page_size).limit(page_size)
    rows = (await db.scalars(q)).all()
    data = []
    for o in rows:
        data.append(
            {
                "id": o.id,
                "client_order_id": o.client_order_id,
                "strategy_id": o.strategy_id,
                "symbol": o.symbol,
                "side": o.side,
                "exec_channel": o.exec_channel,
                "quantity": str(o.quantity),
                "price": str(o.price) if o.price is not None else None,
                "status": o.status,
                "execution_mode": o.execution_mode,
                "time_in_force": o.time_in_force,
                "order_type": o.order_type,
                "filled_quantity": str(o.filled_quantity),
                "average_fill_price": str(o.average_fill_price) if o.average_fill_price else None,
                "fee_amount": str(o.fee_amount),
                "cancel_reason": o.cancel_reason,
                "rate_limit_retry_count": o.rate_limit_retry_count,
                "realized_pnl": str(o.realized_pnl),
                "created_at": o.created_at.isoformat() + "Z",
            }
        )
    return ApiResponse(request_id=_rid(), data={"items": data, "page": page, "page_size": page_size})


@router.get("/reconcile-runs", response_model=ApiResponse)
async def reconcile_runs(
    page: int = 1,
    page_size: int = 20,
    db: AsyncSession = Depends(get_db),
) -> ApiResponse:
    page_size = min(max(page_size, 1), 100)
    rows = (
        await db.scalars(
            select(ReconciliationRun)
            .order_by(ReconciliationRun.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    items = [
        {
            "id": r.id,
            "trigger": r.trigger,
            "symbol": r.symbol,
            "ok": r.ok,
            "drift_count": r.drift_count,
            "summary": r.summary,
            "actions_json": r.actions_json,
            "created_at": r.created_at.isoformat() + "Z" if r.created_at else None,
        }
        for r in rows
    ]
    return ApiResponse(request_id=_rid(), data={"items": items, "page": page, "page_size": page_size})


@router.get("/alerts", response_model=ApiResponse)
async def list_alerts(
    page: int = 1,
    page_size: int = 20,
    db: AsyncSession = Depends(get_db),
) -> ApiResponse:
    page_size = min(max(page_size, 1), 100)
    rows = (
        await db.scalars(
            select(Alert).order_by(Alert.id.desc()).offset((page - 1) * page_size).limit(page_size)
        )
    ).all()
    items = [
        {
            "id": a.id,
            "event_key": a.event_key,
            "level": a.level,
            "title": a.title,
            "message": a.message,
            "delivered": a.delivered,
            "created_at": a.created_at.isoformat() + "Z" if a.created_at else None,
        }
        for a in rows
    ]
    return ApiResponse(request_id=_rid(), data={"items": items, "page": page, "page_size": page_size})


@router.get("/audit-logs", response_model=ApiResponse)
async def audit_logs(
    page: int = 1,
    page_size: int = 20,
    db: AsyncSession = Depends(get_db),
) -> ApiResponse:
    page_size = min(max(page_size, 1), 100)
    rows = (
        await db.scalars(
            select(AuditLog).order_by(AuditLog.id.desc()).offset((page - 1) * page_size).limit(page_size)
        )
    ).all()
    items = []
    for a in rows:
        items.append(
            {
                "id": a.id,
                "strategy_id": a.strategy_id,
                "symbol": a.symbol,
                "trigger_source": a.trigger_source,
                "signal_direction": a.signal_direction,
                "ai_approved": a.ai_approved,
                "ai_confidence": a.ai_confidence,
                "ai_reasoning": a.ai_reasoning,
                "ai_source": a.ai_source,
                "ai_provider": a.ai_provider,
                "ai_model": a.ai_model,
                "ai_status": a.ai_status,
                "risk_approved": a.risk_approved,
                "risk_reason": a.risk_reason,
                "final_action": a.final_action,
                "indicators_snapshot": a.indicators_snapshot,
                "run_id": a.run_id,
                "created_at": a.created_at.isoformat() + "Z",
            }
        )
    return ApiResponse(request_id=_rid(), data={"items": items, "page": page, "page_size": page_size})


@router.post("/positions/{position_id}/close", response_model=ApiResponse)
async def close_position(position_id: int, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    settings = await get_system_settings(db)
    if settings.execution_mode in {"TESTNET", "LIVE"} and settings.mock_market:
        raise HTTPException(status_code=400, detail="TRADE_REJECTED_MOCK_MARKET")
    pos = await db.get(Position, position_id)
    if not pos or pos.status not in {"OPEN", "OPENING"}:
        raise HTTPException(status_code=404, detail="position not found")
    async with bus.close_intent_locks[position_id]:
        await db.refresh(pos)
        if pos.status not in {"OPEN", "OPENING"}:
            raise HTTPException(status_code=409, detail="position is no longer open")
        res = await close_position_market(
            db, settings, pos, reason="MANUAL_CLOSE", channel="MANUAL_CLOSE", id_prefix="t-man"
        )
        await db.commit()
        order = res["order"]
        return ApiResponse(
            request_id=_rid(),
            data={
                "position_id": position_id,
                "order_status": order.status,
                "realized_pnl": str(res.get("pnl")) if res.get("ok") else None,
            },
        )


@router.post("/kill-switch", response_model=ApiResponse)
async def kill_switch(body: KillSwitchRequest, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    settings = await get_system_settings(db)
    settings.kill_switch = bool(body.enabled)
    cancel_summary: dict = {}
    if body.enabled:
        strategies = (await db.scalars(select(Strategy).where(Strategy.status == "RUNNING"))).all()
        for s in strategies:
            s.status = "PAUSED"
        # cancel entry orders on the EXCHANGE (not only locally). Protective reduce-only / conditional
        # orders are kept so open positions stay protected.
        cancel_summary = await cancel_entry_orders(db, settings)
        # drain open signals (bounded: STOP/CLOSE/KILL events are re-queued, so never loop on empty())
        drained = 0
        for _ in range(bus.event_queue.qsize()):
            try:
                ev = bus.event_queue.get_nowait()
            except Exception:
                break
            if ev.event_type in {"STOP", "CLOSE", "KILL"}:
                bus.event_queue.put_nowait(ev)
            else:
                drained += 1
        db.add(
            AuditLog(
                strategy_id=None,
                symbol="*",
                trigger_source="MANUAL_TEST",
                signal_direction="NONE",
                final_action="RISK_REJECTED",
                risk_reason=f"KILL_SWITCH drained={drained} cancel={cancel_summary}"[:256],
            )
        )
    await db.commit()
    return ApiResponse(
        request_id=_rid(),
        data={"kill_switch": settings.kill_switch, "cancel": cancel_summary},
        message="kill switch persisted"
        if not (cancel_summary or {}).get("remote_failed") and not (cancel_summary or {}).get("error")
        else "kill switch persisted, but some exchange orders could NOT be cancelled — check manually",
    )


@router.post("/reset-drawdown", response_model=ApiResponse)
async def reset_drawdown(db: AsyncSession = Depends(get_db)) -> ApiResponse:
    """Re-base the equity peak to the current equity (acknowledge a drawdown halt)."""
    settings = await get_system_settings(db)
    settings.equity_peak_usdt = Decimal(str(settings.account_equity_usdt or 0))
    db.add(
        AuditLog(
            strategy_id=None,
            symbol="*",
            trigger_source="MANUAL_TEST",
            signal_direction="NONE",
            final_action="RISK_REJECTED",
            risk_reason=f"DRAWDOWN_RESET peak={settings.equity_peak_usdt}",
        )
    )
    await db.commit()
    return ApiResponse(
        request_id=_rid(),
        data={"equity_peak_usdt": str(settings.equity_peak_usdt), "drawdown_pct": 0.0},
    )


class AutoSizeProbeRequest(BaseModel):
    symbol: str = "BTC_USDT"
    side: str = Field(default="LONG", pattern="^(LONG|SHORT)$")
    trigger_price: Optional[str] = None
    dry_run_only: bool = True
    checklist_overrides: Optional[dict[str, str]] = None


@router.get("/auto-size-checklist", response_model=ApiResponse)
async def auto_size_checklist() -> ApiResponse:
    return ApiResponse(request_id=_rid(), data={"items": checklist_snapshot()})


@router.post("/auto-size-probe", response_model=ApiResponse)
async def auto_size_probe(body: AutoSizeProbeRequest, db: AsyncSession = Depends(get_db)) -> ApiResponse:
    """Build / optionally place a Testnet auto_size conditional order for field verification."""
    settings = await get_system_settings(db)
    mark = bus.latest_marks.get(body.symbol) or bus.latest_prices.get(body.symbol)
    trigger = body.trigger_price or (str(mark) if mark is not None else "0")
    rule = 2 if body.side == "LONG" else 1
    payload = build_auto_size_payload(
        symbol=body.symbol,
        side=body.side,
        trigger_price=trigger,
        rule=rule,
    )
    place_result = None
    if not body.dry_run_only:
        if settings.execution_mode == "LIVE":
            raise HTTPException(status_code=400, detail="auto_size probe forbidden in LIVE; use TESTNET")
        if settings.execution_mode == "DRY_RUN":
            place_result = {"ok": True, "status": "MOCK", "id": "dry-autosize-probe"}
        else:
            from decimal import Decimal as D

            place_result = await gate_client.place_price_order(
                settings,
                symbol=body.symbol,
                side=body.side,
                quantity=D("1"),
                trigger_price=D(trigger),
                price_type="MARK",
                rule=rule,
                expiration=3600,
                reduce_only=True,
                auto_size=True,
                text="t-autosize-probe",
            )
    return ApiResponse(
        request_id=_rid(),
        data={
            "payload": payload,
            "place_result": place_result,
            "checklist": checklist_snapshot(body.checklist_overrides),
            "note": "逐项在 Testnet 核对后把 checklist_overrides 标为 VERIFIED",
        },
    )
