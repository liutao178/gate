"""Ingest Gate private-WS `futures.orders` / `futures.usertrades` into TradeOrder / TradeFill / OrderIntent.

The Reconciler only compares positions; without this module a LIMIT order that fills (or is cancelled /
partially filled) *after* the REST ack would stay ACKNOWLEDGED/UNKNOWN forever. Only exchange trade IDs
identify individual fills; REST supplies cumulative order totals, not additional executions.

Payload field names follow Gate v4 WS (orders: id,text,contract,size,left,fill_price,status,finish_as;
usertrades: id,order_id,contract,size,price,fee,create_time_ms). They are read defensively — unknown/missing
fields are skipped, never guessed. Verify once on Testnet.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from decimal import Decimal
from typing import Any, Iterable, Optional

from sqlalchemy import or_, select

from app.core.clock import utcfromtimestamp, utcnow
from app.core.gate_client import GateClient
from app.core.position_closer import CLOSE_CHANNELS
from app.core.shared_bus import bus
from app.database import SessionLocal
from app.models import AuditLog, OrderIntent, Position, Strategy, TradeFill, TradeOrder

logger = logging.getLogger(__name__)
ZERO = Decimal("0")
NON_TERMINAL = {"SUBMITTING", "ACKNOWLEDGED", "OPEN", "NEW", "UNKNOWN", "PARTIALLY_FILLED", "CREATED"}


def _to_dict(item: Any) -> Optional[dict[str, Any]]:
    if isinstance(item, dict):
        return item
    for attr in ("to_dict", "model_dump", "dict"):
        fn = getattr(item, attr, None)
        if callable(fn):
            try:
                out = fn()
                if isinstance(out, dict):
                    return out
            except Exception:  # noqa: BLE001
                pass
    d = getattr(item, "__dict__", None)
    return dict(d) if isinstance(d, dict) else None


def normalize_rows(result: Any) -> list[dict[str, Any]]:
    if result is None:
        return []
    items: Iterable[Any] = result if isinstance(result, (list, tuple)) else [result]
    out: list[dict[str, Any]] = []
    for it in items:
        d = _to_dict(it)
        if d:
            out.append(d)
    return out


def _dec(v: Any, default: Decimal = ZERO) -> Decimal:
    try:
        if v in (None, ""):
            return default
        return Decimal(str(v))
    except Exception:  # noqa: BLE001
        return default


async def _find_order(session: Any, symbol: Optional[str], oid: Optional[str], text: Optional[str]) -> Optional[TradeOrder]:
    if oid:
        o = await session.scalar(select(TradeOrder).where(TradeOrder.exchange_order_id == str(oid)))
        if o is not None:
            return o
    if text and str(text).startswith("t-") and symbol:
        since = utcnow() - timedelta(days=2)
        cands = (
            await session.scalars(
                select(TradeOrder).where(TradeOrder.symbol == symbol, TradeOrder.created_at >= since)
            )
        ).all()
        for c in cands:
            if GateClient._gate_text(c.client_order_id) == str(text):
                return c
    return None


async def ingest_orders(rows: Any) -> int:
    """Apply order-state updates. Returns number of local orders touched."""
    touched = 0
    data = normalize_rows(rows)
    if not data:
        return 0
    async with bus.fill_ingest_lock, SessionLocal() as session:
        for row in data:
            symbol = row.get("contract") or row.get("symbol")
            oid = row.get("id") or row.get("order_id")
            order = await _find_order(session, symbol, str(oid) if oid else None, row.get("text"))
            if order is None:
                continue
            size = abs(_dec(row.get("size")))
            left = abs(_dec(row.get("left")))
            filled = max(ZERO, size - left) if size > 0 else ZERO
            fill_price = _dec(row.get("fill_price") or row.get("fill_px"))
            status_ex = str(row.get("status") or "").lower()
            finish_as = str(row.get("finish_as") or "").lower()
            now = utcnow()

            if oid and not order.exchange_order_id:
                order.exchange_order_id = str(oid)
            if size > 0 and filled >= _dec(order.filled_quantity):
                order.filled_quantity = filled
                if fill_price > 0 and filled > 0:
                    order.average_fill_price = fill_price

            intent = await session.scalar(
                select(OrderIntent).where(OrderIntent.client_order_id == order.client_order_id)
            )
            if status_ex == "finished":
                fully = finish_as == "filled" or (size > 0 and left == 0)
                if fully:
                    order.status = "FILLED"
                    new_intent = "FILLED"
                else:
                    order.status = "CANCELED"
                    order.cancel_reason = (finish_as or "finished")[:64]
                    new_intent = "FILLED" if filled > 0 else "CANCELED"
                order.finished_at = order.finished_at or now
                if intent is not None:
                    intent.status = new_intent
                    intent.exchange_order_id = intent.exchange_order_id or order.exchange_order_id
            elif status_ex == "open" and order.status in NON_TERMINAL:
                if filled > 0:
                    order.status = "PARTIALLY_FILLED"
                elif order.status in {"SUBMITTING", "UNKNOWN", "CREATED"}:
                    order.status = "ACKNOWLEDGED"
                if intent is not None and intent.status in {"PENDING", "SENT", "UNKNOWN"}:
                    intent.status = "ACKED"
                    intent.exchange_order_id = intent.exchange_order_id or order.exchange_order_id
            touched += 1
        await session.commit()
    return touched


async def sync_order_from_fills(session: Any, order: TradeOrder) -> Decimal:
    """Bring `TradeOrder.filled_quantity/status` in line with the fills we have for it.

    `ingest_orders` (the orders channel) is the only other writer of filled_quantity, and it can
    miss the final state: on 2026-12-15 order #19 filled 56 via three partials while a timeout
    cancel raced and returned ORDER_NOT_FOUND, leaving the order UNKNOWN with filled_quantity 13.
    """
    fills = (
        await session.scalars(select(TradeFill).where(TradeFill.order_id == order.id))
    ).all()
    total = sum((_dec(f.quantity) for f in fills), ZERO)
    if total <= 0 or total < _dec(order.filled_quantity):
        return total
    notional = sum((_dec(f.price) * _dec(f.quantity) for f in fills), ZERO)
    order.filled_quantity = total
    if notional > 0:
        order.average_fill_price = notional / total
    ordered = _dec(order.quantity)
    if ordered > 0 and total >= ordered and order.status in NON_TERMINAL:
        order.status = "FILLED"
        order.finished_at = order.finished_at or utcnow()
        intent = await session.scalar(
            select(OrderIntent).where(OrderIntent.client_order_id == order.client_order_id)
        )
        if intent is not None:
            intent.status = "FILLED"
    elif order.status in NON_TERMINAL:
        order.status = "PARTIALLY_FILLED"
    return total


async def sync_position_entry_price(session: Any, order: TradeOrder) -> None:
    """Re-average `Position.entry_price` when another entry order fills into the same position.

    On 2026-12-15 position #9 was opened by #18 @44259.8 and #19 added 56 @44300.8; the exchange
    showed the weighted 44280.3 while the local position kept #18's single-order price. Entry orders
    are the `t-gat-*` ones; close orders (t-fst-/t-man-/...) must never move the entry price.
    """
    if not str(getattr(order, "client_order_id", "") or "").startswith("t-gat-"):
        return
    side = "LONG" if str(order.side).upper() == "BUY" else "SHORT"
    pos = await session.scalar(
        select(Position).where(
            Position.symbol == order.symbol,
            Position.side == side,
            Position.status.in_(["OPEN", "OPENING"]),
            Position.execution_mode == order.execution_mode,
        )
    )
    if pos is None:
        return
    entry_orders = (
        await session.scalars(
            select(TradeOrder).where(
                TradeOrder.symbol == order.symbol,
                TradeOrder.side == order.side,
                TradeOrder.client_order_id.startswith("t-gat-"),
                TradeOrder.execution_mode == order.execution_mode,
                or_(
                    TradeOrder.created_at >= (pos.opened_at or order.created_at),
                    TradeOrder.client_order_id == (pos.entry_order_id or ""),
                ),
            )
        )
    ).all()
    filled = [item for item in entry_orders if _dec(item.average_fill_price) > 0]
    total = sum((_dec(item.filled_quantity) for item in filled), ZERO)
    notional = sum((_dec(item.average_fill_price) * _dec(item.filled_quantity) for item in filled), ZERO)
    if total > 0 and notional > 0:
        pos.entry_price = notional / total


async def ingest_user_trades(rows: Any) -> int:
    """Insert new fills (deduped by exchange fill id). Returns number of new fills."""
    inserted = 0
    data = normalize_rows(rows)
    if not data:
        return 0
    async with bus.fill_ingest_lock, SessionLocal() as session:
        for row in data:
            tid = row.get("id") or row.get("trade_id")
            if tid in (None, ""):
                continue
            fill_key = f"gt-{tid}"
            exists = await session.scalar(select(TradeFill.id).where(TradeFill.exchange_fill_id == fill_key))
            if exists is not None:
                continue
            symbol = row.get("contract") or row.get("symbol")
            oid = row.get("order_id")
            order = await _find_order(session, symbol, str(oid) if oid else None, row.get("text"))
            if order is None:
                continue
            qty = abs(_dec(row.get("size")))
            price = _dec(row.get("price"))
            fee = abs(_dec(row.get("fee")))
            ms = row.get("create_time_ms") or row.get("create_time")
            try:
                ts = float(ms)
                filled_at = utcfromtimestamp(ts / 1000.0 if ts > 1e11 else ts)
            except (TypeError, ValueError):
                filled_at = utcnow()
            session.add(
                TradeFill(
                    exchange_fill_id=fill_key,
                    order_id=order.id,
                    quantity=qty,
                    price=price,
                    fee_amount=fee,
                    fee_currency="USDT",
                    filled_at=filled_at,
                    raw_event_summary={"source": "ws.usertrades", "role": row.get("role")},
                )
            )
            order.fee_amount = _dec(order.fee_amount) + fee
            order.fee_currency = order.fee_currency or "USDT"
            # The orders channel may never deliver the final state of a partial-filled order
            # (see the docstring of sync_order_from_fills).
            await sync_order_from_fills(session, order)
            await sync_position_entry_price(session, order)
            if fee > 0 and order.exec_channel in CLOSE_CHANNELS:
                await _apply_late_close_fee(session, order, fee)
            inserted += 1
        await session.commit()
    return inserted


async def _apply_late_close_fee(session: Any, order: TradeOrder, fee: Decimal) -> None:
    audit = await session.scalar(select(AuditLog).where(
        AuditLog.final_action == "POSITION_CLOSED",
        AuditLog.indicators_snapshot["close_client_order_id"].as_string() == order.client_order_id,
    ))
    if audit is None and not _dec(order.realized_pnl):
        return
    if audit is not None and audit.indicators_snapshot.get("exchange_net_pnl"):
        return
    order.realized_pnl = _dec(order.realized_pnl) - fee
    lost_win = False
    if audit is not None:
        snapshot = audit.indicators_snapshot
        position = await session.get(Position, snapshot["position_id"])
        if position is not None:
            before = _dec(position.realized_pnl)
            position.realized_pnl = before - fee
            lost_win = before > 0 and position.realized_pnl <= 0
        audit.indicators_snapshot = {
            **snapshot, "close_fee": str(_dec(snapshot.get("close_fee")) + fee),
            "pnl": str(order.realized_pnl),
        }
        audit.risk_reason = f"{(audit.risk_reason or '').split(' pnl=')[0]} pnl={order.realized_pnl:.4f}"
    if order.strategy_id:
        strategy = await session.get(Strategy, order.strategy_id)
        if strategy is not None:
            strategy.realized_pnl = _dec(strategy.realized_pnl) - fee
            if lost_win:
                strategy.win_trades = max(0, strategy.win_trades - 1)
