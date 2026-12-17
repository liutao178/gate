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
from datetime import timezone
from decimal import Decimal
from typing import Any, Iterable, Optional

from sqlalchemy import select

from app.core.clock import utcnow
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


def _position_order_prefixes(pos: Position) -> tuple[str, ...]:
    """Client-order-id prefixes of every conditional order this position may have spawned.

    Recorded ids (`protection_order_id` / `take_profit_order_id`) only cover the *first* pair. The
    re-arm path (`t-rsl-<pos.id>`) and NewsIntel tighten (`t-nt-` / `t-rb-`) create more, and those
    were left behind on the exchange after a close: on 2026-12-14 three `auto_size=close_long`
    conditionals survived `position #8`, ready to flatten the *next* long entry.
    """
    prefixes = [f"t-rsl-{pos.id}"]
    entry = str(getattr(pos, "entry_order_id", "") or "")
    if entry:
        short = entry[:12]
        prefixes += [f"t-sl-{short}", f"t-tp-{short}"]
    return tuple(prefixes)


async def _open_conditional_orders(settings: Any, symbol: str) -> list[tuple[str, str]] | None:
    try:
        rows = await gate_client.list_open_conditionals(settings, symbol)
    except Exception as exc:  # noqa: BLE001 - a listing failure must not break the close path
        log.warning("conditional order listing failed for %s: %s", symbol, exc)
        return None
    out: list[tuple[str, str]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        initial = row.get("initial") if isinstance(row.get("initial"), dict) else {}
        out.append((str(row.get("id") or ""), str(initial.get("text") or "")))
    return out


async def cancel_residual_protection(
    settings: Any, pos: Position, skip_ids: Iterable[str] = ()
) -> list[str]:
    """Cancel SL/TP conditional orders still attached to `pos`. Returns ids that could not be cancelled."""
    if settings.execution_mode == "DRY_RUN":
        return []
    skip = {str(s) for s in skip_ids if s}
    targets: list[str] = []
    for oid in (pos.protection_order_id, pos.take_profit_order_id):
        if _is_real_id(oid) and str(oid) not in skip:
            targets.append(str(oid))
    # Plus anything on the exchange that carries this position's text prefix but was never recorded.
    prefixes = _position_order_prefixes(pos)
    for oid, text in await _open_conditional_orders(settings, pos.symbol) or []:
        if not oid or oid in skip or oid in targets:
            continue
        if text in prefixes:
            log.info("cancelling unrecorded conditional %s (%s) for position #%s", oid, text, pos.id)
            targets.append(oid)

    failed = await _cancel_conditionals(settings, targets)
    remaining = await _open_conditional_orders(settings, pos.symbol)
    if remaining is None:
        failed.append("UNVERIFIED")
    else:
        failed = [oid for oid, text in remaining if oid not in skip and (oid in targets or text in prefixes)]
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


async def _cancel_conditionals(settings: Any, ids: Iterable[str]) -> list[str]:
    """Cancel conditional-order ids; 'not found' means already finished → not a failure."""
    failed: list[str] = []
    for oid in ids:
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
    return failed


async def cancel_entry_protection(settings: Any, order: Any) -> list[str]:
    """Cancel the SL/TP conditionals placed together with an entry order that ended unfilled.

    Protections are placed at entry time (the unprotected-window design), so a cancelled entry used
    to leave them behind: on 2026-12-15 order #17 (CANCELED, 0 filled) kept
    `t-sl-/t-tp-t-gat-6cba86` on the exchange with `auto_size=close_short`. Those can later close an
    unrelated position. A *partially* filled entry keeps its conditionals — they protect the
    resulting position.
    """
    if settings.execution_mode == "DRY_RUN":
        return []
    if Decimal(str(getattr(order, "filled_quantity", 0) or 0)) > 0:
        return []
    targets: list[str] = []
    prot = getattr(order, "protection_json", None)
    if isinstance(prot, dict):
        for key in ("stop_order_id", "tp_order_id"):
            oid = str(prot.get(key) or "")
            if _is_real_id(oid) and oid not in targets:
                targets.append(oid)
    cid = str(getattr(order, "client_order_id", "") or "")
    if cid:
        prefixes = (f"t-sl-{cid[:12]}", f"t-tp-{cid[:12]}")
        for oid, text in await _open_conditional_orders(settings, str(order.symbol)) or []:
            if oid and oid not in targets and text in prefixes:
                targets.append(oid)
    if not targets:
        return []
    failed = await _cancel_conditionals(settings, targets)
    if failed:
        await notifier.emit(
            event_key="RESIDUAL_PROTECTION_ORDER",
            level="P1",
            title="撤单后条件单撤销失败",
            message=f"{order.symbol} 入场单 {order.client_order_id} 已撤单，但保护单 {failed} 未能撤销，请手动检查 Gate 条件单列表",
            dedupe_key=f"entry-residual:{order.client_order_id}",
            payload={"client_order_id": order.client_order_id, "order_ids": failed},
        )
    return failed


async def retire_position(session, settings, pos: Position, skip_ids: Iterable[str] = ()) -> None:
    pos.status = "CLOSED"
    pos.closed_at = pos.closed_at or utcnow()
    bus.hard_stops.pop(pos.id, None)
    stops = await session.scalars(select(PositionStop).where(
        PositionStop.position_id == pos.id, PositionStop.status == "ACTIVE",
    ))
    for stop in stops:
        stop.status = "CLOSED"
    await cancel_residual_protection(settings, pos, skip_ids)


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
    now = utcnow()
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
        if full:
            st.total_trades = int(st.total_trades or 0) + 1
            if Decimal(str(pos.realized_pnl)) > 0:
                st.win_trades = int(st.win_trades or 0) + 1

    if settings.execution_mode == "DRY_RUN":
        settings.account_equity_usdt = Decimal(str(settings.account_equity_usdt or 0)) + pnl
        update_equity_peak(settings)

    if full:
        pos.exit_price = exit_d
        pos.close_reason = reason[:48]
        pos.closed_at = now
        await retire_position(session, settings, pos, skip_cancel_ids)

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
                "close_client_order_id": order.client_order_id,
                "close_fee": str(fee),
                "exchange_net_pnl": pnl_override is not None,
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


async def _confirmed_net(settings, pos: Position, client_id: str, exchange_id: str | None) -> Decimal | None:
    if settings.execution_mode == "DRY_RUN" or not exchange_id or pos.realized_pnl:
        return None
    try:
        for row in await gate_client.get_position_close(settings, pos.symbol):
            if (row.get("text") != client_id or str(row.get("order_id")) != str(exchange_id)
                    or row.get("contract") != pos.symbol or row.get("side") != pos.side.lower()):
                continue
            if pos.exchange_position_id and f"gate-open:{row.get('first_open_time')}" != pos.exchange_position_id:
                continue
            if abs(Decimal(str(row["max_size"]))) != pos.quantity:
                continue
            net = Decimal(str(row["pnl"]))
            if net.is_finite():
                return net
    except (KeyError, ValueError, TypeError, ArithmeticError):
        return None
    return None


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
    """Persist the close before sending, then commit settlement under the caller's close lock."""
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
        submitted_at=utcnow(),
    )
    session.add(intent)
    session.add(order)
    await session.commit()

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
        net = await _confirmed_net(settings, pos, cid, result.get("exchange_order_id"))
        async with bus.fill_ingest_lock:
            await session.refresh(order)
            await session.refresh(intent)
            with session.no_autoflush:
                order.status = "FILLED"
                order.finished_at = order.finished_at or utcnow()
                order.exchange_order_id = result.get("exchange_order_id") or order.exchange_order_id
                order.average_fill_price = exit_price
                order.filled_quantity = qty
                intent.status = "FILLED"
                intent.exchange_order_id = order.exchange_order_id
                pnl = await finalize_close(
                    session, settings, pos, exit_price=exit_price, reason=reason, order=order,
                    channel=channel, fee=Decimal(str(order.fee_amount or 0)), pnl_override=net,
                )
            await session.commit()
        return {"ok": True, "pnl": pnl, "exit_price": exit_price, "order": order, "result": result}

    order.status = "UNKNOWN"
    order.last_error_code = result.get("error_code")
    order.last_error_message = result.get("message")
    intent.status = "FAILED"
    intent.last_error = result.get("message")
    pos.status = "RECONCILIATION_REQUIRED"
    return {"ok": False, "pnl": ZERO, "order": order, "result": result}


async def reduce_position_market(
    session: Any,
    settings: Any,
    pos: Position,
    cut: Decimal,
    *,
    reason: str,
    channel: str,
    id_prefix: str = "t-rd",
) -> dict[str, Any]:
    """Reduce-only market PARTIAL close of `cut` contracts (0 < cut < pos.quantity) + bookkeeping.

    Books what the exchange actually executed (`filled_quantity`), not what was requested: an IOC close that
    only partly fills (`CLOSE_PARTIAL`) books the filled part, keeps the position OPEN with the remainder and
    reports ok=False so the caller retries/escalates. Caller holds the close lock & commits.
    """
    qty = Decimal(str(pos.quantity))
    cut = Decimal(str(cut))
    cid = f"{id_prefix}-{uuid.uuid4().hex[:16]}"
    close_side = "SELL" if pos.side == "LONG" else "BUY"
    order = TradeOrder(
        client_order_id=cid, strategy_id=pos.strategy_id, symbol=pos.symbol, side=close_side,
        exec_channel=channel, quantity=cut, requested_quantity=cut,
        price=bus.latest_prices.get(pos.symbol), execution_mode=settings.execution_mode,
        status="SUBMITTING", order_type="MARKET", time_in_force="IOC", submitted_at=utcnow(),
    )
    session.add(order)
    await session.flush()
    try:
        result = await gate_client.close_position(
            settings, symbol=pos.symbol, side=pos.side, quantity=cut, client_order_id=cid, protective=True
        )
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "message": str(exc), "error_code": "CLOSE_EXCEPTION"}

    if result.get("ok"):
        filled = Decimal(str(result.get("filled_quantity") or cut))
    elif result.get("error_code") == "CLOSE_PARTIAL":
        filled = Decimal(str(result.get("filled_quantity") or 0))
    else:
        filled = ZERO
    filled = max(ZERO, min(filled, cut))

    if filled > 0:
        fp = result.get("average_fill_price")
        px = Decimal(str(fp)) if fp else _fallback_price(pos)
        order.status = "FILLED" if filled == cut else "PARTIALLY_FILLED"
        order.finished_at = utcnow()
        order.exchange_order_id = result.get("exchange_order_id")
        order.average_fill_price = px
        order.filled_quantity = filled
        await finalize_close(
            session, settings, pos, exit_price=px, reason=reason, order=order,
            channel=channel, quantity=filled, full=False,
        )
        pos.quantity = qty - filled
        pos.stop_version = int(pos.stop_version or 1) + 1
        hs = bus.hard_stops.get(pos.id)
        if hs is not None:
            hs.quantity = pos.quantity
    else:
        order.status = "UNKNOWN"
        order.last_error_code = result.get("error_code")
        order.last_error_message = str(result.get("message") or "")
    return {
        "ok": bool(result.get("ok")) and filled == cut,
        "filled": filled,
        "requested": cut,
        "order": order,
        "result": result,
    }

