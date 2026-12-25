"""Read-only snapshot builders shared by the HTTP endpoints and the SSE stream.

Both `/api/trading/overview` (polling) and `/api/stream` (push) need the same payloads.
Keeping one implementation means the two can never drift, and lets the stream reuse the
exchange-equity cache below instead of hitting Gate on every push.
"""

from __future__ import annotations

import calendar
import time
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.gate_client import gate_client
from app.core.pnl import compute_pnl, drawdown_pct, settings_day_start, update_equity_peak
from app.core.shared_bus import bus
from app.database import get_system_settings
from app.models import AuditLog, Position, Strategy, TradeOrder

# Account equity is read from the exchange, not the DB, so it costs a signed REST call.
# 5-second freshness is pointless for a balance; the dashboard only needs to notice drift.
EQUITY_TTL_SECONDS = 15.0
_equity_cache: dict[str, tuple[float, Decimal]] = {}


def reset_equity_cache() -> None:
    """Test hook — keeps cached equity from leaking between cases."""
    _equity_cache.clear()


async def _exchange_equity(settings: Any) -> Decimal | None:
    key = str(settings.execution_mode)
    cached = _equity_cache.get(key)
    now = time.time()
    if cached is not None and now - cached[0] < EQUITY_TTL_SECONDS:
        return cached[1]
    value = await gate_client.get_equity(settings)
    if value is not None:
        _equity_cache[key] = (now, value)
    return value


def _decision_out(a: AuditLog) -> dict[str, Any]:
    """One compact decision row for the dashboard feed.

    The event feed only knows that a signal *happened*; what became of it lives in `audit_logs`.
    Shipped alongside the snapshot so the UI can answer "why is nothing being opened?" without
    a second endpoint. Read-only and bounded (last 20 rows, AI text truncated).
    """
    created = a.created_at
    return {
        "id": a.id,
        "symbol": a.symbol,
        "strategy_id": a.strategy_id,
        "trigger_source": a.trigger_source,
        "signal_direction": a.signal_direction,
        "final_action": a.final_action,
        "ai_approved": a.ai_approved,
        "risk_reason": a.risk_reason,
        "ai_reasoning": (a.ai_reasoning or "")[:200] or None,
        "ts": calendar.timegm(created.utctimetuple()) + created.microsecond / 1_000_000,
    }


async def build_overview(db: AsyncSession) -> dict[str, Any]:
    """Dashboard payload. Returned as-is by `/api/trading/overview` and pushed over SSE."""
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
    recent_decisions = (
        await db.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(20))
    ).all()
    pos_out = []
    exposure = Decimal("0")
    for p in positions:
        mark = bus.latest_marks.get(p.symbol) or bus.latest_prices.get(p.symbol) or p.entry_price
        mult = Decimal(str(p.contract_multiplier or 1))
        upnl = compute_pnl(p.side, p.entry_price, mark, p.quantity, mult)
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
            live_eq = await _exchange_equity(settings)
            if live_eq is not None:
                changed = live_eq != Decimal(str(settings.account_equity_usdt or 0))
                equity = live_eq
                settings.account_equity_usdt = equity
                update_equity_peak(settings, equity)
                if changed:
                    await db.commit()
        except Exception:  # noqa: BLE001 - a failed equity read must not blank the dashboard
            pass
    status = bus.status_snapshot()
    return {
        "snapshot_ts": time.time(),
        "risk_profile": settings.risk_profile,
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
        "recent_decisions": [_decision_out(a) for a in recent_decisions],
        "poll_interval_seconds": settings.dashboard_poll_interval_seconds,
    }


async def build_ready(db: AsyncSession) -> dict[str, Any]:
    """Health payload. Shared by `/health/ready` and the SSE stream."""
    from app.core.reconciler import reconciler
    from app.core.time_sync import time_sync

    row = await get_system_settings(db)
    snap = bus.status_snapshot()
    trading_ready = bool(
        snap["trading_ready"]
        and not row.kill_switch
        and row.boot_stage == "READY"
        and bus.reconcile_ok
        and (row.execution_mode == "DRY_RUN" or gate_client.status == "VERIFIED")
    )
    return {
        "trading_ready": trading_ready,
        "boot_stage": row.boot_stage,
        "kill_switch": row.kill_switch,
        "execution_mode": row.execution_mode,
        "mock_market": row.mock_market,
        "gate": {
            "status": gate_client.status,
            "base_url": gate_client.base_url,
            "error": gate_client.last_error,
            "key_permissions": gate_client.key_permissions,
        },
        "time_sync": time_sync.snapshot(),
        "reconcile": {
            "ok": bus.reconcile_ok,
            "last_summary": reconciler.last_summary,
        },
        "rate_limit_hits_minute": bus.rate_limit_hits_minute,
        "watchdog_heartbeat_ms": bus.watchdog_heartbeat_ms,
        "channels": snap,
        "ai_provider": row.ai_provider,
        "ai_budget_exhausted": bus.ai_budget_exhausted,
        "ai_circuit_open": bus.ai_circuit_open,
        "news_intel": {
            "enabled": bus.news_intel.get("enabled"),
            "phase": bus.news_intel.get("phase"),
            "data_trust": bus.news_intel.get("data_trust"),
            "lease_ok": not bool(bus.news_intel.get("lease_expired")),
            "enforce_risk": (bus.news_intel.get("constraints_meta") or {}).get("enforce_risk", True),
            "window_id": bus.news_intel.get("window_id"),
        },
    }


def status_signature() -> tuple[Any, ...]:
    """Cheap fingerprint of the in-memory state the dashboard reacts to.

    The SSE loop pushes a full snapshot when this changes, so operators see kill switches
    and reconcile failures immediately instead of up to a poll-interval later.
    """
    return (
        bus.trading_ready,
        bus.boot_stage,
        bus.reconcile_ok,
        bus.gate_status,
        bus.margin_state,
        bus.liq_level,
        bus.private_ws_status,
        bus.ai_budget_exhausted,
        bus.ai_circuit_open,
        bus.open_blocked_stale_market,
        bus.market_source,
        # Which symbol went stale, so the banner text updates when the culprit changes even though
        # `market_source` stays "gate-ws-stale" the whole time.
        tuple(bus.stale_symbols),
        # Warm-up flips and backfill completion are status changes an operator waits for:
        # without them the dashboard would show "预热中" until the next 5s frame at best.
        tuple(
            sorted(
                (key, int(info.get("bars") or 0) >= int(info.get("needed") or 1))
                for key, info in bus.kline_progress.items()
            )
        ),
        bool(bus.kline_backfill.get("done")),
        # Basis points, so a risk-limit tier crossing pushes a frame but tick noise does not.
        int((bus.liq_rate_observed or 0) * 10000),
        bus.margin_auto_reduce,
        bus.news_intel.get("phase"),
        bus.news_intel.get("window_id"),
        bus.news_intel.get("lease_expired"),
        len(bus.hard_stops),
    )
