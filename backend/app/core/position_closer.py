"""Single place that turns "a position went away" into bookkeeping.

Every close path (local SL/TP, manual close, reverse-signal exit, unprotected-timeout flatten,
news-intel reduce, exchange-side SL/TP discovered by the Reconciler) funnels through
`finalize_close`, which:
  * computes realised PnL (price diff * qty * contract multiplier - fee),
  * writes it to TradeOrder.realized_pnl (RiskGuard's daily-loss / consecutive-loss source),
    Position.realized_pnl and Strategy.realized_pnl / win_trades,
  * (DRY_RUN) moves the simulated equity and ratchets the equity peak,
  * drops the local hard stop, retires PositionStop rows,
  * cancels residual exchange conditional orders (live/testnet) so they cannot fire against
    a later position on the same contract.
`close_position_market` is the shared "send a reduce-only market close" routine.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Iterable, Optional

from sqlalchemy import select

from app.core.gate_client import gate_client
from app.core.notifier import notifier
from app.core.pnl import compute_pnl, update_equity_peak
from app.core.shared_bus import bus
from app.models import AuditLog, OrderIntent, Position, PositionStop, Strategy, TradeOrder

log = logging.getLogger(__name__)
ZERO = Decimal("0")

# exec_channel values that represent system-initiated closes (used by fill ingestion for fee adjust)
CLOSE_CHANNELS = {
    "LOCAL_STOP",
    "LOCAL_TP",
    "MANUAL_CLOSE",
    "SIGNAL_EXIT",
    "UNPROTECTED_TIMEOUT",
    "NEWS_INTEL",
    "EXCHANGE_PROTECTION",
    "KILL_SWITCH",
    "MARGIN_REDUCE",
}

_FAKE_ID_PREFIXES = ("dry-", "prot-", "prov-")


async def resolve_multiplier(settings: Any, pos: Position) -> Decimal:
    try:
        meta = await gate_client.get_market_meta(pos.symbol, settings=settings)
        mult = Decimal(str(meta.get("contract_multiplier") or "1"))
        if mult > 0:
            return mult
    except Exception:  # noqa: BLE001
        log.warning("contract multiplier lookup failed for %s", pos.symbol, exc_info=True)
    mult = Decimal(str(pos.contract_multiplier or 1))
    return mult if mult > 0 else Decimal("1")


def _is_real_id(order_id: Optional[str]) -> bool:
    return bool(order_id) and not str(order_id).startswith(_FAKE_ID_PREFIXES)


async def cancel_residual_protection(
    settings: Any, pos: Position, skip_ids: Iterable[str] = ()
) -> list[str]:
    """Cancel SL/TP conditional orders still attached to `pos`. Returns ids that could not be cancelled."""
    if settings.execution_mode == "DRY_RUN":
        return []
    skip = {str(s) for s in skip_ids if s}
    failed: list[str] = []
    for oid in (pos.protection_order_id, pos.take_profit_order_id):
        if not _is_real_id(oid) or str(oid) in skip:
            continue
        try:
            res = await gate_client.cancel_price_order(settings, str(oid))
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "message": str(exc)}
        if res.get("ok"):
            continue
        msg = str(res.get("message") or "").lower()
        if "not_found" in msg or "not found" in msg or "order_not_exist" in msg:
            continue  # already finished/cancelled on the exchange
        failed.append(str(oid))
    if failed:
        await notifier.emit(
            event_key="RESIDUAL_PROTECTION_ORDER",
            level="P1",
            title="平仓后条件单撤销失败",
            message=f"{pos.symbol} 仓位 #{pos.id} 的条件单 {failed} 未能撤销，请手动检查 Gate 条件单列表",
            dedupe_key=f"residual:{pos.id}",
            payload={"position_id": pos.id, "order_ids": failed},
        )
    return failed


async def finalize_close(
    session: Any,
    settings: Any,
    pos: Position,
    *,
    exit_price: Decimal,
    reason: str,
    order: Optional[TradeOrder] = None,
    channel: str = "EXCHANGE_PROTECTION",
    quantity: Optional[Decimal] = None,
    full: bool = True,
    pnl_override: Optional[Decimal] = None,
    fee: Decimal = ZERO,
    skip_cancel_ids: Iterable[str] = (),
) -> Decimal:
    """Book a (full or partial) close. Caller commits. Returns the realised PnL of this close."""
    qty = Decimal(str(quantity if quantity is not None else pos.quantity))
    exit_d = Decimal(str(exit_price))
    mult = await resolve_multiplier(settings, pos)
    pos.contract_multiplier = mult
    entry_fee = ZERO
    funding = ZERO
    if pnl_override is not None:
        pnl = Decimal(str(pnl_override))  # exchange `position_close.pnl` already nets fees + funding
    else:
        pnl = compute_pnl(pos.side, Decimal(str(pos.entry_price)), exit_d, qty, mult, fee)
        if settings.execution_mode != "DRY_RUN":
            entry_fee = await _entry_fee_share(session, pos, qty)
            if full and pos.opened_at is not None:
                since = pos.opened_at.replace(tzinfo=timezone.utc).timestamp() - 1
                try:
                    funding = await gate_client.get_funding_paid(settings, pos.symbol, since)
                except Exception:  # noqa: BLE001
                    funding = ZERO
            pnl = pnl - entry_fee + funding

    close_side = "SELL" if pos.side == "LONG" else "BUY"
    now = datetime.utcnow()
    if order is not None:
        order.realized_pnl = Decimal(str(order.realized_pnl or 0)) + pnl
        if order.average_fill_price is None:
            order.average_fill_price = exit_d
        if not order.filled_quantity:
            order.filled_quantity = qty
    else:
        order = TradeOrder(
            client_order_id=f"t-xc-{uuid.uuid4().hex[:20]}",
            strategy_id=pos.strategy_id,
            symbol=pos.symbol,
            side=close_side,
            exec_channel=channel,
            quantity=qty,
            requested_quantity=qty,
            price=exit_d,
            average_fill_price=exit_d,
            filled_quantity=qty,
            realized_pnl=pnl,
            execution_mode=settings.execution_mode,
            status="FILLED",
            order_type="MARKET",
            time_in_force="IOC",
            submitted_at=now,
            acknowledged_at=now,
            finished_at=now,
        )
        session.add(order)

    pos.realized_pnl = Decimal(str(pos.realized_pnl or 0)) + pnl

    st = await session.get(Strategy, pos.strategy_id) if pos.strategy_id else None
    if st is not None:
        st.realized_pnl = Decimal(str(st.realized_pnl or 0)) + pnl
        if full and Decimal(str(pos.realized_pnl)) > 0:
            st.win_trades = int(st.win_trades or 0) + 1

    if settings.execution_mode == "DRY_RUN":
        settings.account_equity_usdt = Decimal(str(settings.account_equity_usdt or 0)) + pnl
        update_equity_peak(settings)

    if full:
        pos.status = "CLOSED"
        pos.exit_price = exit_d
        pos.close_reason = reason[:48]
        pos.closed_at = now
        bus.hard_stops.pop(pos.id, None)
        stops = (
            await session.scalars(
                select(PositionStop).where(
                    PositionStop.position_id == pos.id, PositionStop.status == "ACTIVE"
                )
            )
        ).all()
        for ps in stops:
            ps.status = "CLOSED"
        await cancel_residual_protection(settings, pos, skip_cancel_ids)

    session.add(
        AuditLog(
            strategy_id=pos.strategy_id,
            symbol=pos.symbol,
            trigger_source=channel,
            signal_direction=pos.side,
            final_action="POSITION_CLOSED" if full else "POSITION_REDUCED",
            risk_approved=True,
            risk_reason=f"{reason} pnl={pnl:.4f}"[:256],
            indicators_snapshot={
                "position_id": pos.id,
                "entry_price": str(pos.entry_price),
                "exit_price": str(exit_d),
                "quantity": str(qty),
                "multiplier": str(mult),
                "entry_fee": str(entry_fee),
                "funding": str(funding),
                "pnl": str(pnl),
            },
        )
    )
    return pnl


async def _entry_fee_share(session: Any, pos: Position, qty: Decimal) -> Decimal:
    """Entry-order fee (from WS usertrades) attributable to `qty` of this position."""
    if not pos.entry_order_id:
        return ZERO
    eo = await session.scalar(select(TradeOrder).where(TradeOrder.client_order_id == pos.entry_order_id))
    if eo is None:
        return ZERO
    fee = Decimal(str(eo.fee_amount or 0))
    if fee <= 0:
        return ZERO
    base = Decimal(str(eo.filled_quantity or eo.quantity or 0))
    if base <= 0:
        return fee
    return fee * min(Decimal("1"), qty / base)


async def _check_close_slippage(settings: Any, pos: Position, exit_price: Decimal, ref: Optional[Decimal]) -> None:
    """`max_slippage_pct` is a monitor for market closes (opens are LIMIT so cannot slip): alert, never block a stop."""
    if not ref or ref <= 0:
        return
    limit = Decimal(str(getattr(settings, "max_slippage_pct", None) or 0))
    if limit <= 0:
        return
    slip = abs(exit_price - ref) / ref
    if slip > limit:
        await notifier.emit(
            event_key="SLIPPAGE_EXCEEDED",
            level="P1",
            title="平仓滑点超限",
            message=f"{pos.symbol} #{pos.id} 参考价 {ref} 成交价 {exit_price} 滑点 {slip:.4%} > {limit:.4%}",
            dedupe_key=f"slip:{pos.id}",
        )


def _fallback_price(pos: Position) -> Decimal:
    px = bus.latest_marks.get(pos.symbol) or bus.latest_prices.get(pos.symbol)
    return Decimal(str(px)) if px else Decimal(str(pos.entry_price))


async def close_position_market(
    session: Any,
    settings: Any,
    pos: Position,
    *,
    reason: str,
    channel: str,
    exit_hint: Optional[Decimal] = None,
    id_prefix: str = "t-cl",
) -> dict[str, Any]:
    """Reduce-only market close of the whole position + bookkeeping. Caller holds the close lock & commits."""
    qty = Decimal(str(pos.quantity))
    close_side = "SELL" if pos.side == "LONG" else "BUY"
    cid = f"{id_prefix}-{uuid.uuid4().hex[:16]}"
    pos.status = "CLOSING"
    intent = OrderIntent(
        client_order_id=cid,
        strategy_id=pos.strategy_id,
        symbol=pos.symbol,
        side=close_side,
        order_type="MARKET",
        quantity=qty,
        price=None,
        reduce_only=True,
        status="SENT",
        attempts=1,
    )
    order = TradeOrder(
        client_order_id=cid,
        strategy_id=pos.strategy_id,
        symbol=pos.symbol,
        side=close_side,
        exec_channel=channel,
        quantity=qty,
        requested_quantity=qty,
        price=bus.latest_prices.get(pos.symbol),
        execution_mode=settings.execution_mode,
        status="SUBMITTING",
        order_type="MARKET",
        time_in_force="IOC",
        submitted_at=datetime.utcnow(),
    )
    session.add(intent)
    session.add(order)
    await session.flush()

    try:
        result = await gate_client.close_position(
            settings,
            symbol=pos.symbol,
            side=pos.side,
            quantity=qty,
            client_order_id=cid,
            protective=True,
        )
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "message": str(exc), "error_code": "CLOSE_EXCEPTION"}

    if result.get("ok"):
        fp = result.get("average_fill_price")
        exit_price = Decimal(str(fp)) if fp else (Decimal(str(exit_hint)) if exit_hint else _fallback_price(pos))
        if fp:
            await _check_close_slippage(
                settings, pos, exit_price, Decimal(str(exit_hint)) if exit_hint else _fallback_price(pos)
            )
        order.status = "FILLED"
        order.finished_at = datetime.utcnow()
        order.exchange_order_id = result.get("exchange_order_id")
        order.average_fill_price = exit_price
        order.filled_quantity = qty
        intent.status = "FILLED"
        intent.exchange_order_id = order.exchange_order_id
        pnl = await finalize_close(
            session, settings, pos, exit_price=exit_price, reason=reason, order=order, channel=channel
        )
        return {"ok": True, "pnl": pnl, "exit_price": exit_price, "order": order, "result": result}

    order.status = "UNKNOWN"
    order.last_error_code = result.get("error_code")
    order.last_error_message = result.get("message")
    intent.status = "FAILED"
    intent.last_error = result.get("message")
    pos.status = "RECONCILIATION_REQUIRED"
    return {"ok": False, "pnl": ZERO, "order": order, "result": result}


_last_margin_reduce_ts: float = 0.0
MARGIN_REDUCE_COOLDOWN_S = 60.0


async def reduce_for_margin(session: Any, settings: Any) -> Optional[dict[str, Any]]:
    """Margin ratio is in REDUCE state: market-reduce the largest-notional open position by
    `margin_reduce_ratio` (opt-in via `margin_auto_reduce`, TESTNET/LIVE only, 60s cooldown).
    Caller commits. Returns an action dict or None when nothing was done."""
    import time

    global _last_margin_reduce_ts
    if not getattr(settings, "margin_auto_reduce", False) or settings.execution_mode == "DRY_RUN":
        return None
    now = time.time()
    if now - _last_margin_reduce_ts < MARGIN_REDUCE_COOLDOWN_S:
        return None
    positions = (await session.scalars(select(Position).where(Position.status == "OPEN"))).all()
    if not positions:
        return None

    def notional(p: Position) -> Decimal:
        px = bus.latest_marks.get(p.symbol) or bus.latest_prices.get(p.symbol) or p.entry_price
        return abs(Decimal(str(px)) * Decimal(str(p.quantity)) * Decimal(str(p.contract_multiplier or 1)))

    pos = max(positions, key=notional)
    async with bus.close_intent_locks[pos.id]:
        await session.refresh(pos)
        if pos.status != "OPEN":
            return None
        qty = Decimal(str(pos.quantity))
        ratio = Decimal(str(getattr(settings, "margin_reduce_ratio", None) or "0.5"))
        meta = await gate_client.get_market_meta(pos.symbol, settings=settings)
        step = Decimal(str(meta.get("qty_step") or "1"))
        min_qty = Decimal(str(meta.get("min_qty") or step))
        cut = (qty * ratio / step).to_integral_value(rounding="ROUND_DOWN") * step
        full = cut >= qty or (qty - cut) < min_qty
        if full:
            cut = qty
        if cut < min_qty:
            return None
        _last_margin_reduce_ts = now
        if full:
            res = await close_position_market(
                session, settings, pos, reason="MARGIN_REDUCE", channel="MARGIN_REDUCE", id_prefix="t-mg"
            )
            ok = bool(res.get("ok"))
        else:
            cid = f"t-mg-{uuid.uuid4().hex[:16]}"
            close_side = "SELL" if pos.side == "LONG" else "BUY"
            order = TradeOrder(
                client_order_id=cid, strategy_id=pos.strategy_id, symbol=pos.symbol, side=close_side,
                exec_channel="MARGIN_REDUCE", quantity=cut, requested_quantity=cut,
                price=bus.latest_prices.get(pos.symbol), execution_mode=settings.execution_mode,
                status="SUBMITTING", order_type="MARKET", time_in_force="IOC", submitted_at=datetime.utcnow(),
            )
            session.add(order)
            await session.flush()
            try:
                result = await gate_client.close_position(
                    settings, symbol=pos.symbol, side=pos.side, quantity=cut, client_order_id=cid, protective=True
                )
            except Exception as exc:  # noqa: BLE001
                result = {"ok": False, "message": str(exc)}
            ok = bool(result.get("ok"))
            if ok:
                fp = result.get("average_fill_price")
                px = Decimal(str(fp)) if fp else _fallback_price(pos)
                order.status = "FILLED"
                order.finished_at = datetime.utcnow()
                order.exchange_order_id = result.get("exchange_order_id")
                order.average_fill_price = px
                order.filled_quantity = cut
                await finalize_close(
                    session, settings, pos, exit_price=px, reason="MARGIN_REDUCE", order=order,
                    channel="MARGIN_REDUCE", quantity=cut, full=False,
                )
                pos.quantity = qty - cut
                pos.stop_version = int(pos.stop_version or 1) + 1
                hs = bus.hard_stops.get(pos.id)
                if hs is not None:
                    hs.quantity = pos.quantity
            else:
                order.status = "UNKNOWN"
                order.last_error_message = str(result.get("message") or "")
        await notifier.emit(
            event_key="MARGIN_AUTO_REDUCE",
            level="P0",
            title="保证金不足：已自动降仓" if ok else "保证金不足：自动降仓失败",
            message=f"{pos.symbol} {pos.side} 减仓 {cut}/{qty}（{'全平' if full else '部分'}）",
            dedupe_key=f"margin-reduce:{pos.id}:{int(now // 60)}",
        )
        return {"action": "MARGIN_REDUCE", "position_id": pos.id, "cut": str(cut), "full": full, "ok": ok}
