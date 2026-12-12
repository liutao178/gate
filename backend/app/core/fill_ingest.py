"""Ingest Gate private-WS `futures.orders` / `futures.usertrades` into TradeOrder / TradeFill / OrderIntent.

The Reconciler only compares positions; without this module a LIMIT order that fills (or is cancelled /
partially filled) *after* the REST ack would stay ACKNOWLEDGED/UNKNOWN forever and `trade_fills` would only
ever contain the synthetic fill written at placement time.

Payload field names follow Gate v4 WS (orders: id,text,contract,size,left,fill_price,status,finish_as;
usertrades: id,order_id,contract,size,price,fee,create_time_ms). They are read defensively — unknown/missing
fields are skipped, never guessed. Verify once on Testnet.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from decimal import Decimal
from typing import Any, Iterable, Optional

from sqlalchemy import select

from app.core.clock import utcfromtimestamp, utcnow
from app.core.gate_client import GateClient
from app.core.position_closer import CLOSE_CHANNELS
from app.database import SessionLocal
from app.models import OrderIntent, Strategy, TradeFill, TradeOrder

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
    async with SessionLocal() as session:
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
            if size > 0:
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


async def ingest_user_trades(rows: Any) -> int:
    """Insert new fills (deduped by exchange fill id). Returns number of new fills."""
    inserted = 0
    data = normalize_rows(rows)
    if not data:
        return 0
    async with SessionLocal() as session:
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
            # PnL for system close orders was booked at close time without a fee (REST ack has none):
            # deduct the real fee now so daily-loss accounting matches the exchange.
            if fee > 0 and order.exec_channel in CLOSE_CHANNELS and _dec(order.realized_pnl) != 0:
                order.realized_pnl = _dec(order.realized_pnl) - fee
                if order.strategy_id:
                    st = await session.get(Strategy, order.strategy_id)
                    if st is not None:
                        st.realized_pnl = _dec(st.realized_pnl) - fee
            inserted += 1
        await session.commit()
    return inserted
