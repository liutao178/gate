from __future__ import annotations

import math
import time
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_DOWN, Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import utcnow
from app.core.news_intel.risk_bridge import get_news_constraints
from app.core.pnl import drawdown_pct, settings_day_start, update_equity_peak
from app.core.risk_profiles import entry_budget
from app.core.shared_bus import bus
from app.core.time_sync import time_sync
from app.models import OrderIntent, Position, SystemSetting, TradeOrder


@dataclass
class RiskDecision:
    approved: bool
    reason: str
    quantity: Decimal = Decimal("0")
    details: dict[str, Any] | None = None
    leverage: Decimal | None = None  # set when RiskGuard lowered the requested leverage (docs §23.5)


def position_notional(position: Position) -> Decimal:
    price = bus.latest_marks.get(position.symbol) or bus.latest_prices.get(position.symbol) or position.entry_price
    return abs(Decimal(str(price or 0)) * Decimal(position.quantity or 0) * Decimal(position.contract_multiplier or 1))


def stop_distance_limits(settings: SystemSetting) -> tuple[Decimal, Decimal]:
    return (
        Decimal(getattr(settings, "min_stop_distance_pct", None) or "0.003"),
        Decimal(getattr(settings, "max_stop_distance_pct", None) or "0.05"),
    )


class RiskGuard:
    """Fixed check order (v1.0.8):

    Open path: kill → reconcile/stale → News constraints → idempotency → …
    Close path: kill only — News MUST NOT be consulted (P0-3).
    """

    async def evaluate_close(
        self,
        session: AsyncSession,
        settings: SystemSetting,
        *,
        symbol: str,
        client_order_id: str | None = None,
    ) -> RiskDecision:
        """Flat / reduce / stop / protect / cancel path — News never applies."""
        _ = session, symbol, client_order_id
        if settings.kill_switch:
            return RiskDecision(False, "KILL_SWITCH")
        return RiskDecision(True, "OK")

    async def _count_limits(self, session: AsyncSession, settings: SystemSetting, open_count: int) -> RiskDecision | None:
        max_pos = int(settings.max_open_positions or 2)
        if open_count >= max_pos:
            return RiskDecision(False, "EXPOSURE_EXCEEDED", details={
                "limit": "MAX_POSITIONS", "open_count": open_count, "max_positions": max_pos,
            })
        pending = await session.scalar(
            select(func.count()).select_from(TradeOrder)
            .where(TradeOrder.status.in_(["SUBMITTING", "ACKNOWLEDGED", "OPEN", "NEW", "PARTIALLY_FILLED"]))
        )
        max_orders = int(settings.max_open_orders or 20)
        if (pending or 0) >= max_orders:
            return RiskDecision(False, "EXPOSURE_EXCEEDED", details={
                "limit": "MAX_OPEN_ORDERS", "max_open_orders": max_orders, "pending": pending,
            })
        today = await session.scalar(
            select(func.count()).select_from(TradeOrder).where(TradeOrder.created_at >= settings_day_start(settings))
        )
        daily = int(settings.max_orders_per_day or 100)
        if (today or 0) >= daily:
            return RiskDecision(False, "EXPOSURE_EXCEEDED", details={
                "limit": "DAILY_ORDERS", "max_orders_per_day": daily, "orders_today": today,
            })
        return None

    async def precheck_capacity(
        self, session: AsyncSession, settings: SystemSetting, *, positions: list[Position], symbol: str,
        entry: Decimal, target_leverage: Decimal, meta: dict[str, Any],
    ) -> RiskDecision | None:
        if target_leverage > settings.max_leverage:
            return RiskDecision(False, "EXPOSURE_EXCEEDED", details={"limit": "MAX_LEVERAGE"})
        blocked = await self._count_limits(session, settings, len(positions))
        if blocked:
            return blocked
        equity = Decimal(settings.account_equity_usdt)
        minimum = max(
            entry * Decimal(str(meta.get("contract_multiplier", 1))) * Decimal(str(meta.get("min_qty", "0.001"))),
            Decimal(settings.min_notional_usdt or "5"),
        )
        held = sum(position_notional(position) for position in positions if position.symbol == symbol)
        total = sum(position_notional(position) for position in positions)
        total_cap = equity * Decimal(settings.max_total_notional_pct or 0)
        limits = {
            "POSITION_CAP": equity * Decimal(settings.max_position_notional_pct) - held,
            "EXPOSURE_MULTIPLE": equity * Decimal(settings.max_exposure_multiple or "3"),
        }
        if total_cap > 0:
            limits["TOTAL_CAP"] = total_cap - total
        for limit, remaining in limits.items():
            if minimum > remaining:
                return RiskDecision(False, "EXPOSURE_EXCEEDED", details={
                    "limit": limit, "minimum_notional": str(minimum), "remaining": str(remaining),
                })
        return None

    async def evaluate_open(
        self,
        session: AsyncSession,
        settings: SystemSetting,
        *,
        symbol: str,
        side: str,
        entry_price: Decimal,
        stop_loss: Decimal,
        client_order_id: str,
        market_type: str,
        position_mode: str,
        target_leverage: Decimal,
        risk_per_trade_pct: Decimal,
        contract_multiplier: Decimal = Decimal("1"),
        qty_step: Decimal = Decimal("0.001"),
        min_qty: Decimal = Decimal("0.001"),
        mark_price: Decimal | None = None,
        funding_rate: Decimal | None = None,
        strategy_id: int | None = None,
        order_is_market: bool = False,
        funding_next_apply: float | None = None,
        funding_fetched_at: float | None = None,
    ) -> RiskDecision:
        # 1) Kill switch
        if settings.kill_switch:
            return RiskDecision(False, "KILL_SWITCH")

        if bus.resume_blocked():
            return RiskDecision(False, "RESUME_REQUIRED")

        if not bus.reconcile_ok and settings.execution_mode != "DRY_RUN":
            return RiskDecision(False, "RECONCILE_REQUIRED")

        if bus.open_blocked_stale_market:
            return RiskDecision(False, "MARKET_STALE")

        # 1b) NewsIntel — OPEN PATH ONLY (never call from evaluate_close)
        news = get_news_constraints(symbol, time_sync.now(), order_is_market=order_is_market)
        if news.block_new_entries:
            metrics = bus.news_intel.setdefault("metrics", {})
            metrics["blocks_total"] = int(metrics.get("blocks_total") or 0) + 1
            if str(client_order_id).startswith(("manual", "man-", "ui-")):
                metrics["blocked_manual_open_total"] = int(metrics.get("blocked_manual_open_total") or 0) + 1
            return RiskDecision(
                False,
                news.reason or "NEWS_WINDOW_BLOCK",
                details={
                    "window_id": news.window_id,
                    "phase": news.phase,
                    "data_trust": news.data_trust,
                    "lease_expired": news.lease_expired,
                },
            )
        if news.max_leverage is not None and float(target_leverage) > float(news.max_leverage):
            metrics = bus.news_intel.setdefault("metrics", {})
            metrics["blocks_total"] = int(metrics.get("blocks_total") or 0) + 1
            return RiskDecision(
                False,
                "NEWS_LEVERAGE_CAP",
                details={"max_leverage": news.max_leverage, "phase": news.phase},
            )

        # 2) Idempotency (intent + order)
        dup_intent = await session.scalar(
            select(OrderIntent.id).where(OrderIntent.client_order_id == client_order_id)
        )
        if dup_intent is not None:
            return RiskDecision(False, "DUPLICATE_INTENT")
        dup = await session.scalar(
            select(TradeOrder.id).where(TradeOrder.client_order_id == client_order_id)
        )
        if dup is not None:
            return RiskDecision(False, "DUPLICATE_INTENT")

        # 3) Whitelist
        allowed = settings.allowed_symbols_json or []
        if symbol not in allowed:
            return RiskDecision(False, "SYMBOL_NOT_ALLOWED")

        if position_mode == "dual_plus":
            return RiskDecision(False, "DUAL_PLUS_FORBIDDEN")

        if target_leverage > settings.max_leverage:
            return RiskDecision(False, "EXPOSURE_EXCEEDED", details={"limit": "MAX_LEVERAGE"})

        # 4) Price validity
        px = Decimal(entry_price)
        if px <= 0 or not math.isfinite(float(px)):
            return RiskDecision(False, "PRICE_INVALID")
        ref = Decimal(mark_price) if mark_price is not None else px
        if ref > 0:
            deviation = abs(px - ref) / ref
            max_dev = Decimal(getattr(settings, "max_price_deviation_pct", None) or "0.01")
            if deviation > max_dev:
                return RiskDecision(False, "PRICE_INVALID", details={"deviation": str(deviation)})

        # 5) Funding
        if funding_fetched_at is not None and getattr(settings, "block_on_stale_funding_data", False):
            max_age = max(1, int(getattr(settings, "funding_cache_max_seconds", None) or 60)) * 5
            if time.time() - float(funding_fetched_at) > max_age:
                return RiskDecision(
                    False,
                    "FUNDING_TOO_HIGH",
                    details={"funding_data": "STALE", "age_s": round(time.time() - float(funding_fetched_at), 1)},
                )
        if funding_rate is not None:
            max_fr = Decimal(getattr(settings, "funding_rate_max", None) or "0.001")
            if abs(Decimal(funding_rate)) > max_fr:
                return RiskDecision(False, "FUNDING_TOO_HIGH", details={"funding_rate": str(funding_rate)})

        # 6) Exposure / positions
        open_count = await session.scalar(
            select(func.count()).select_from(Position).where(Position.status.in_(["OPEN", "OPENING"]))
        )
        blocked = await self._count_limits(session, settings, open_count or 0)
        if blocked:
            return blocked
        day_start = settings_day_start(settings)

        last_order_ts = await session.scalar(
            select(func.max(TradeOrder.created_at)).where(TradeOrder.symbol == symbol)
        )
        if last_order_ts is not None:
            elapsed = (utcnow() - last_order_ts).total_seconds()
            if elapsed < settings.cooldown_seconds:
                return RiskDecision(False, "COOLDOWN")

        # 7) Stop validity + distance
        if stop_loss is None or stop_loss <= 0:
            return RiskDecision(False, "STOP_INVALID")
        if side == "LONG" and stop_loss >= entry_price:
            return RiskDecision(False, "STOP_INVALID")
        if side == "SHORT" and stop_loss <= entry_price:
            return RiskDecision(False, "STOP_INVALID")

        stop_distance_pct = abs(entry_price - stop_loss) / entry_price
        min_stop, max_stop = stop_distance_limits(settings)
        if stop_distance_pct < min_stop or stop_distance_pct > max_stop:
            return RiskDecision(
                False,
                "STOP_INVALID",
                details={"stop_distance_pct": str(stop_distance_pct)},
            )

        # 8) Daily / strategy loss + consecutive losses
        equity = Decimal(settings.account_equity_usdt)
        day_pnl = await session.scalar(
            select(func.coalesce(func.sum(TradeOrder.realized_pnl), 0)).where(
                TradeOrder.created_at >= day_start
            )
        )
        day_pnl_d = Decimal(str(day_pnl or 0))
        daily_limit_pct = Decimal(getattr(settings, "daily_loss_limit_pct", None) or "0.05")
        if day_pnl_d <= -(equity * daily_limit_pct):
            return RiskDecision(False, "DAILY_LOSS_LIMIT")
        # legacy absolute fuse still honored if tighter
        if day_pnl_d <= -Decimal(settings.daily_max_loss_usdt):
            return RiskDecision(False, "DAILY_LOSS_LIMIT")

        if strategy_id is not None:
            st_pnl = await session.scalar(
                select(func.coalesce(func.sum(TradeOrder.realized_pnl), 0)).where(
                    TradeOrder.strategy_id == strategy_id,
                    TradeOrder.created_at >= day_start,
                )
            )
            st_limit = Decimal(getattr(settings, "strategy_daily_loss_pct", None) or "0.03")
            if Decimal(str(st_pnl or 0)) <= -(equity * st_limit):
                return RiskDecision(False, "DAILY_LOSS_LIMIT")

            pause_n = int(getattr(settings, "consecutive_loss_pause_count", None) or 4)
            pause_h = int(getattr(settings, "consecutive_loss_pause_hours", None) or 4)
            recent = (
                await session.scalars(
                    select(TradeOrder)
                    .where(
                        TradeOrder.strategy_id == strategy_id,
                        TradeOrder.status == "FILLED",
                        TradeOrder.realized_pnl != 0,
                    )
                    .order_by(TradeOrder.finished_at.desc())
                    .limit(pause_n)
                )
            ).all()
            if len(recent) >= pause_n and all(Decimal(r.realized_pnl) < 0 for r in recent):
                newest = recent[0].finished_at or recent[0].created_at
                if newest and utcnow() - newest < timedelta(hours=pause_h):
                    return RiskDecision(False, "COOLDOWN", details={"consecutive_losses": pause_n})

        # 8b) Global consecutive losses (all strategies)
        global_n = int(getattr(settings, "max_consecutive_losses", None) or 0)
        if global_n > 0:
            pause_h_g = int(getattr(settings, "consecutive_loss_pause_hours", None) or 4)
            recent_all = (
                await session.scalars(
                    select(TradeOrder)
                    .where(TradeOrder.status == "FILLED", TradeOrder.realized_pnl != 0)
                    .order_by(TradeOrder.finished_at.desc(), TradeOrder.id.desc())
                    .limit(global_n)
                )
            ).all()
            if len(recent_all) >= global_n and all(Decimal(str(r.realized_pnl)) < 0 for r in recent_all):
                newest_g = recent_all[0].finished_at or recent_all[0].created_at
                if newest_g and utcnow() - newest_g < timedelta(hours=pause_h_g):
                    return RiskDecision(
                        False, "COOLDOWN", details={"global_consecutive_losses": global_n}
                    )

        # 8c) Equity drawdown from peak (peak ratchets up; reset via POST /api/trading/reset-drawdown)
        update_equity_peak(settings, equity)
        max_dd = Decimal(str(getattr(settings, "max_drawdown_pct", None) or 0))
        if max_dd > 0:
            dd = drawdown_pct(settings)
            if dd >= max_dd:
                return RiskDecision(
                    False,
                    "DRAWDOWN_LIMIT",
                    details={"drawdown_pct": str(dd), "peak": str(settings.equity_peak_usdt), "equity": str(equity)},
                )

        # 8d) Aggregate unrealised loss + total notional of open positions
        open_positions = (
            await session.scalars(select(Position).where(Position.status.in_(["OPEN", "OPENING"])))
        ).all()
        unrealised = Decimal("0")
        open_notional = Decimal("0")
        for p in open_positions:
            mk = bus.latest_marks.get(p.symbol) or bus.latest_prices.get(p.symbol)
            mult_p = Decimal(str(p.contract_multiplier or 1))
            qty_p = Decimal(str(p.quantity or 0))
            open_notional += position_notional(p)
            if mk:
                diff = (Decimal(str(mk)) - Decimal(str(p.entry_price))) * (1 if p.side == "LONG" else -1)
                unrealised += diff * qty_p * mult_p
        max_ul = Decimal(str(getattr(settings, "max_unrealized_loss_usdt", None) or 0))
        if max_ul > 0 and unrealised <= -max_ul:
            return RiskDecision(
                False, "UNREALIZED_LOSS_LIMIT", details={"unrealized": str(unrealised), "limit": str(max_ul)}
            )

        # 8e) Margin health (set by Reconciler from the exchange account; Testnet/Live only)
        if settings.execution_mode != "DRY_RUN" and bus.margin_state in {"REDUCE", "LOW_AVAILABLE"}:
            return RiskDecision(
                False,
                "MARGIN_LIMIT",
                details={"margin_state": bus.margin_state, "margin_ratio": bus.margin_ratio},
            )

        # 8f) Liquidation distance (docs §23.3): WARN or worse => no new opens (set by liq_guard from exchange liq_price)
        if settings.execution_mode != "DRY_RUN" and bus.liq_level in {"WARN", "CRITICAL", "FLATTEN"}:
            return RiskDecision(
                False,
                "LIQ_LIMIT",
                details={"liq_level": bus.liq_level, "liq_min_room": bus.liq_min_room},
            )

        # 8g) Projected liquidation distance of the NEW position (docs §23.5 rules 19/20).
        # Orders are opened ISOLATED at the leverage (gate_client.set_leverage sends only `leverage`),
        # so the closed form liq = E*(1 -/+ 1/L)/(1 -/+ r) applies and does not depend on the quantity.
        from app.core.liq_guard import max_leverage_for_room, projected_room  # local: liq_guard imports position_closer

        eff_leverage: Decimal | None = None
        min_liq_raw = getattr(settings, "min_liq_distance_pct", None)
        min_liq = Decimal(str(min_liq_raw if min_liq_raw is not None else "0.08"))
        if min_liq > 0:
            r_assumed = Decimal(str(getattr(settings, "liq_maintenance_rate_assumed", None) or "0.005"))
            ratio_max = Decimal(str(getattr(settings, "stop_to_liq_ratio_max", None) or "0.5"))
            lev0 = Decimal(str(target_leverage))
            room_proj = projected_room(side, px, lev0, r_assumed)
            if room_proj is None:
                return RiskDecision(False, "LIQ_PRICE_UNKNOWN", details={"leverage": str(lev0)})
            need = max(min_liq, stop_distance_pct / ratio_max)
            if room_proj < need:
                too_close = room_proj < min_liq
                details = {
                    "projected_room": str(room_proj.quantize(Decimal("0.0001"))),
                    "min_liq_distance_pct": str(min_liq),
                    "stop_distance_pct": str(stop_distance_pct.quantize(Decimal("0.0001"))),
                    "stop_to_liq_ratio_max": str(ratio_max),
                    "leverage": str(lev0),
                }
                lowered: Decimal | None = None
                if bool(getattr(settings, "liq_auto_lower_leverage", True)):
                    # Quantity is sized from the risk budget, not from leverage, so a lower leverage only raises the
                    # margin per position: strictly safer. Round DOWN to a whole leverage.
                    cap = max_leverage_for_room(side, need, r_assumed)
                    if cap is not None and cap >= 1:
                        cand = Decimal(int(min(cap, lev0)))
                        check = projected_room(side, px, cand, r_assumed) if cand >= 1 else None
                        if check is not None and check >= need and cand < lev0:
                            lowered = cand
                if lowered is None:
                    return RiskDecision(
                        False, "LIQ_TOO_CLOSE" if too_close else "STOP_BEYOND_LIQ", details=details
                    )
                eff_leverage = lowered
        # 9) AI budget / circuit
        if bus.ai_circuit_open:
            return RiskDecision(False, "AI_BUDGET_EXHAUSTED")
        if bus.ai_budget_exhausted:
            return RiskDecision(False, "AI_BUDGET_EXHAUSTED")

        # 10) Size from risk formula
        risk_budget = await entry_budget(session, settings, equity * Decimal(risk_per_trade_pct))
        if risk_budget <= 0:
            return RiskDecision(False, "EXPOSURE_EXCEEDED", details={"limit": "PORTFOLIO_RISK"})
        stop_distance = abs(entry_price - stop_loss)
        if stop_distance <= 0:
            return RiskDecision(False, "STOP_INVALID")

        raw_qty = risk_budget / (stop_distance * contract_multiplier)
        qty = (raw_qty / qty_step).to_integral_value(rounding=ROUND_DOWN) * qty_step
        if qty < min_qty:
            return RiskDecision(False, "EXPOSURE_EXCEEDED", details={"limit": "RISK_BUDGET", "raw_qty": str(raw_qty)})

        notional = qty * entry_price * contract_multiplier
        max_mult = Decimal(getattr(settings, "max_exposure_multiple", None) or "3")
        if notional > equity * max_mult:
            qty = ((equity * max_mult) / (entry_price * contract_multiplier) / qty_step).to_integral_value(
                rounding=ROUND_DOWN
            ) * qty_step
            notional = qty * entry_price * contract_multiplier
        # A per-position cap must include what the symbol already holds. On 2026-12-15 two
        # 56-contract entries (each inside the 250 USDT cap) produced a 112-contract position = 49%
        # of equity — the check only looked at the new order.
        held_notional = sum(position_notional(position) for position in open_positions if position.symbol == symbol)
        pos_cap = equity * Decimal(settings.max_position_notional_pct)
        headroom = pos_cap - held_notional
        if notional > headroom:
            # Shrink to the remaining headroom instead of rejecting. The old
            #   if notional > cap: return EXPOSURE_EXCEEDED
            # made the cap a *minimum* size requirement: with risk_per_trade_pct=1% and a 2.45%
            # stop the risk-sized notional is 40.9% of equity against a 25% cap, so on 2026-12-15
            # TESTNET every signal was rejected forever (34 in one hour). A smaller position still
            # respects both budgets — it just risks less than the allowed risk budget.
            qty = (
                max(headroom, Decimal("0")) / (entry_price * contract_multiplier) / qty_step
            ).to_integral_value(rounding=ROUND_DOWN) * qty_step
            notional = qty * entry_price * contract_multiplier
            if qty < min_qty:
                return RiskDecision(
                    False,
                    "EXPOSURE_EXCEEDED",
                    details={
                        "limit": "POSITION_CAP",
                        "raw_qty": str(raw_qty),
                        "clamped_qty": str(qty),
                        "position_cap": str(pos_cap),
                        "held_notional": str(held_notional),
                    },
                )

        min_notional = Decimal(getattr(settings, "min_notional_usdt", None) or "5")
        if notional < min_notional:
            return RiskDecision(False, "PRICE_INVALID", details={"notional": str(notional)})

        # 11) Total notional across all open positions (existing + this order)
        total_cap = equity * Decimal(str(getattr(settings, "max_total_notional_pct", None) or 0))
        if total_cap > 0 and open_notional + notional > total_cap:
            return RiskDecision(
                False,
                "EXPOSURE_EXCEEDED",
                details={
                    "limit": "TOTAL_CAP",
                    "total_notional": str(open_notional + notional),
                    "max_total_notional": str(total_cap),
                },
            )

        # 12) Funding cost budget: adverse funding about to be charged vs risk budget
        if funding_rate is not None and funding_next_apply is not None:
            fr = Decimal(str(funding_rate))
            adverse = (side == "LONG" and fr > 0) or (side == "SHORT" and fr < 0)
            window_s = int(getattr(settings, "funding_adverse_window_minutes", None) or 0) * 60
            secs_to_apply = float(funding_next_apply) - time.time()
            if adverse and window_s > 0 and 0 < secs_to_apply <= window_s:
                expected_cost = notional * abs(fr)
                budget_pct = Decimal(
                    str(getattr(settings, "max_expected_funding_cost_pct_of_risk_budget", None) or 0)
                )
                if budget_pct > 0 and expected_cost > risk_budget * budget_pct:
                    return RiskDecision(
                        False,
                        "FUNDING_TOO_HIGH",
                        details={
                            "expected_funding_cost": str(expected_cost),
                            "risk_budget": str(risk_budget),
                            "secs_to_apply": round(secs_to_apply),
                        },
                    )

        return RiskDecision(
            True,
            "OK",
            quantity=qty,
            details={
                "notional": str(notional),
                "risk_budget": str(risk_budget),
                **({"leverage_lowered_to": str(eff_leverage), "leverage_requested": str(target_leverage)}
                   if eff_leverage is not None else {}),
            },
            leverage=eff_leverage,
        )


risk_guard = RiskGuard()
