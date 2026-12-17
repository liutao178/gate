from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import select

from app.core.clock import utcnow
from app.core.gate_client import gate_client
from app.core.notifier import notifier
from app.core.pnl import compute_pnl
from app.core.position_closer import finalize_close, resolve_multiplier, retire_position
from app.core.shared_bus import HardStop, bus
from app.database import SessionLocal, get_system_settings
from app.models import OrderIntent, Position, PositionStop, ReconciliationRun, Strategy, TradeOrder

logger = logging.getLogger(__name__)

TERMINAL_INTENT = {"FILLED", "FAILED", "CANCELED"}
# An UNKNOWN intent blocks every open (RECONCILE_REQUIRED). Give the exchange-side truth this long to
# show up before deciding it never landed — a fill can surface through the private WS a few seconds late.
UNKNOWN_INTENT_RELEASE_SEC = 300


def _order_matches_intent(order: dict[str, Any], intent: OrderIntent) -> bool:
    """Gate order -> intent, by client order text suffix or exchange id."""
    text = str(order.get("text") or "")
    oid = str(order.get("id") or "")
    if text and text.endswith(intent.client_order_id[-12:]):
        return True
    return bool(oid) and oid == str(intent.exchange_order_id or "")



class Reconciler:
    """Boot / event / periodic three-way reconcile of intents, local positions, exchange."""

    def __init__(self) -> None:
        self.last_ok: bool = False
        self.last_summary: str = ""
        self.last_run_at: Optional[float] = None

    async def run(
        self,
        *,
        trigger: str = "PERIODIC",
        symbol: str | None = None,
    ) -> dict[str, Any]:
        async with notifier.defer_until_commit(), bus.entry_reconcile_lock:
            return await self._reconcile(trigger, symbol)

    async def _reconcile(self, trigger: str, symbol: str | None) -> dict[str, Any]:
        actions: list[dict[str, Any]] = []
        drift = 0
        async with SessionLocal() as session:
            settings = await get_system_settings(session)
            if settings.execution_mode == "DRY_RUN":
                # Dry-Run: mark ok, sync hard_stops from local positions
                local = (
                    await session.scalars(
                        select(Position).where(Position.status.in_(["OPEN", "OPENING"]))
                    )
                ).all()
                for pos in local:
                    if pos.stop_loss_price is not None:
                        bus.hard_stops[pos.id] = HardStop(
                            position_id=pos.id,
                            symbol=pos.symbol,
                            side=pos.side,
                            stop_price=pos.stop_loss_price,
                            price_type=pos.stop_trigger_price_type or "MARK",
                            quantity=pos.quantity,
                            version=getattr(pos, "stop_version", 1) or 1,
                            take_profit=pos.take_profit_price,
                        )
                        await self._ensure_position_stop(session, pos)
                        actions.append({"action": "SYNC_LOCAL_STOP", "position_id": pos.id})
                settings.reconcile_ok = True
                session.add(
                    ReconciliationRun(
                        trigger=trigger,
                        symbol=symbol,
                        ok=True,
                        drift_count=0,
                        actions_json={"actions": actions},
                        summary="DRY_RUN ok",
                    )
                )
                await session.commit()
                self.last_ok = True
                self.last_summary = "DRY_RUN ok"
                bus.touch_reconcile()
                return {"ok": True, "trigger": trigger, "drift_count": 0, "actions": actions}

            remote_positions = await gate_client.get_positions(settings)
            remote_orders = await gate_client.list_open_orders(settings, symbol=symbol)
            remote_by_key = {(p["symbol"], p["side"]): p for p in remote_positions}

            # 1) Non-terminal intents
            intent_q = select(OrderIntent).where(OrderIntent.status.notin_(list(TERMINAL_INTENT)))
            if symbol:
                intent_q = intent_q.where(OrderIntent.symbol == symbol)
            intents = (await session.scalars(intent_q)).all()
            for intent in intents:
                if intent.reduce_only and intent.status == "SENT":
                    closing_ids = await session.scalars(select(Position.id).where(
                        Position.symbol == intent.symbol, Position.status == "CLOSING"
                    ))
                    if any(bus.close_intent_locks[pid].locked() for pid in closing_ids):
                        continue
                # Best-effort: if exchange has matching open order, mark ACKED; else UNKNOWN
                matched = next((o for o in remote_orders if _order_matches_intent(o, intent)), None)
                if matched:
                    intent.status = "ACKED"
                    intent.exchange_order_id = str(matched.get("id") or intent.exchange_order_id)
                elif intent.status in {"SENT", "PENDING"} and intent.attempts > 0:
                    intent.status = "UNKNOWN"
                    drift += 1
                    actions.append(
                        {
                            "action": "INTENT_UNKNOWN",
                            "client_order_id": intent.client_order_id,
                            "symbol": intent.symbol,
                        }
                    )

            unknown_intents = [i for i in intents if i.status == "UNKNOWN"]
            # An UNKNOWN intent that can never be matched would block ALL opens forever. Resolve the
            # two decidable cases here; anything ambiguous keeps the block.
            unknown_intents = await self._release_unknown_intents(
                session, settings, unknown_intents, remote_positions, actions
            )
            block_open = len(unknown_intents) > 0

            # 2) Local vs remote positions
            local_q = select(Position).where(
                Position.status.in_(["OPEN", "OPENING", "CLOSING", "RECONCILIATION_REQUIRED"])
            )
            if symbol:
                local_q = local_q.where(Position.symbol == symbol)
            local_positions = (await session.scalars(local_q)).all()
            local_keys = {(p.symbol, p.side) for p in local_positions}
            occupied = {pos.symbol for pos in local_positions}

            for pos in local_positions:
                if bus.close_intent_locks[pos.id].locked():
                    continue
                if symbol and pos.symbol != symbol:
                    continue
                key = (pos.symbol, pos.side)
                remote = remote_by_key.get(key)
                opened = int(((remote or {}).get("raw") or {}).get("open_time") or 0)
                identity = f"gate-open:{opened}" if opened else None
                ambiguous = (
                    sum(other.symbol == pos.symbol for other in local_positions) > 1
                    or (identity and pos.exchange_position_id and pos.exchange_position_id != identity)
                    or (opened and opened > pos.opened_at.replace(tzinfo=timezone.utc).timestamp() + 5)
                    or (remote is not None and pos.close_reason == "OWNERSHIP_UNVERIFIED")
                )
                if ambiguous:
                    drift += 1
                    actions.append({"action": "OWNERSHIP_UNVERIFIED", "symbol": pos.symbol, "position_id": pos.id})
                    bus.hard_stops.pop(pos.id, None)
                    pos.status = "RECONCILIATION_REQUIRED"
                    pos.close_reason = "OWNERSHIP_UNVERIFIED"
                    await notifier.emit(
                        event_key="RECONCILE_DRIFT", level="P0", title="仓位归属冲突",
                        message=f"{pos.symbol} #{pos.id} 无法确认归属，禁止绑定与自动平仓，请核查交易所保护单",
                        dedupe_key=f"ownership:{pos.id}",
                    )
                    continue
                if remote is None:
                    # Exchange-side SL/TP (or liquidation / manual close) may have closed it: book it, do NOT
                    # treat as drift and do NOT pause the strategy.
                    resolved = await self._resolve_exchange_close(session, settings, pos)
                    if resolved is not None:
                        actions.append(resolved)
                        continue
                if remote is None:
                    bus.hard_stops.pop(pos.id, None)
                    pos.status = "RECONCILIATION_REQUIRED"
                    pos.close_reason = "OWNERSHIP_UNVERIFIED"
                    drift += 1
                    actions.append({"action": "LOCAL_WITHOUT_REMOTE", "symbol": pos.symbol, "side": pos.side})
                    if pos.strategy_id:
                        st = await session.get(Strategy, pos.strategy_id)
                        if st:
                            st.status = "PAUSED"
                    await notifier.emit(
                        event_key="RECONCILE_DRIFT",
                        level="P0",
                        title="对账漂移",
                        message=f"本地有仓交易所无仓且无法确认平仓原因 {pos.symbol} {pos.side}",
                        dedupe_key=f"drift-local:{pos.symbol}:{pos.side}",
                    )
                    if settings.auto_flatten_on_drift:
                        # nothing to flatten: the exchange already has no position
                        actions.append({"action": "AUTO_FLATTEN_SKIPPED_NO_REMOTE", "symbol": pos.symbol})
                elif remote is not None:
                    if identity:
                        pos.exchange_position_id = identity
                    remote_qty = Decimal(str(remote.get("quantity") or 0))
                    if remote_qty != pos.quantity:
                        pos.quantity = remote_qty
                        pos.stop_version = int(getattr(pos, "stop_version", 1) or 1) + 1
                        drift += 1
                        actions.append(
                            {
                                "action": "QTY_SYNC",
                                "symbol": pos.symbol,
                                "qty": str(remote_qty),
                                "stop_version": pos.stop_version,
                            }
                        )
                    pos.last_reconciled_at = utcnow()
                    if pos.status in {"RECONCILIATION_REQUIRED", "CLOSING"}:
                        pos.status = "OPEN"

                    # Has position but no protection → re-arm
                    if await self._rearm_stop_if_missing(session, settings, pos, actions):
                        drift += 1

                    bus.hard_stops[pos.id] = HardStop(
                        position_id=pos.id,
                        symbol=pos.symbol,
                        side=pos.side,
                        stop_price=pos.stop_loss_price or Decimal("0"),
                        price_type=pos.stop_trigger_price_type or "MARK",
                        quantity=pos.quantity,
                        version=int(getattr(pos, "stop_version", 1) or 1),
                        take_profit=pos.take_profit_price,
                    )
                    await self._ensure_position_stop(session, pos)
            # 3) Orphan: exchange has position, local does not
            for key, remote in remote_by_key.items():
                if symbol and key[0] != symbol:
                    continue
                if key not in local_keys:
                    if key[0] in occupied:
                        drift += 1
                        actions.append({"action": "OWNERSHIP_UNVERIFIED", "symbol": key[0]})
                        continue
                    adopted = await self._try_adopt_orphan(session, settings, key[0], key[1], remote)
                    if adopted is not None:
                        actions.append(
                            {
                                "action": "ORPHAN_ADOPTED",
                                "symbol": key[0],
                                "side": key[1],
                                "qty": remote.get("quantity"),
                                "position_id": adopted.id,
                            }
                        )
                        continue
                    drift += 1
                    action: dict[str, Any] = {
                        "action": "ORPHAN_POSITION",
                        "symbol": key[0],
                        "side": key[1],
                        "qty": remote.get("quantity"),
                    }
                    actions.append(action)
                    flattened = False
                    if settings.auto_flatten_on_drift:
                        flattened = await self._auto_flatten_orphan(session, settings, key[0], key[1], remote)
                        action["auto_flatten"] = "OK" if flattened else "FAILED"
                    await notifier.emit(
                        event_key="ORPHAN_POSITION",
                        level="P0",
                        title="孤儿仓位" + ("（已自动市价平仓）" if flattened else ""),
                        message=(
                            f"交易所存在持仓但本地无记录且无法匹配系统订单 {key[0]} {key[1]} "
                            f"qty={remote.get('quantity')}"
                            + ("；auto_flatten_on_drift 已触发平仓" if flattened else "")
                        ),
                        dedupe_key=f"orphan:{key[0]}:{key[1]}",
                    )

            # Protection on exchange without local position → cancel best-effort skipped (needs order id map)

            ok = drift == 0 and not block_open
            if block_open:
                ok = False
                bus.trading_ready = False
                actions.append({"action": "BLOCK_OPEN_UNKNOWN_INTENT", "count": len(unknown_intents)})

            settings.reconcile_ok = ok
            run = ReconciliationRun(
                trigger=trigger,
                symbol=symbol,
                ok=ok,
                drift_count=drift,
                actions_json={"actions": actions},
                summary=f"drift={drift} block_open={block_open}",
            )
            session.add(run)
            await session.commit()

        self.last_ok = ok
        self.last_summary = f"drift={drift}"
        self.last_run_at = utcnow().timestamp()
        bus.touch_reconcile()
        if not ok and trigger == "BOOT":
            bus.trading_ready = False
        return {"ok": ok, "trigger": trigger, "drift_count": drift, "actions": actions, "block_open": block_open}

    # ------------------------------------------------------------------ G-02: exchange-side close
    async def _resolve_exchange_close(self, session, settings, pos: Position) -> Optional[dict[str, Any]]:
        """Remote shows no position: find out *why* from conditional-order status / close history.

        Returns an action dict when the close was explained and booked, else None (=> real drift).
        Needs Testnet verification of Gate `price_orders/{id}` and `position_close` payloads.
        """
        if settings.execution_mode == "DRY_RUN":
            return None
        # A close WE just booked (manual / local stop / TP / NewsIntel) also shows up in the
        # exchange's close history. Booking it again would double-count realised PnL: on
        # 2026-12-14 the same close was written twice four seconds apart (`t-man-…`, then
        # `t-xc-…`), which doubled the loss and then tripped the 4-consecutive-loss pause.
        # `text` on the exchange's close row is the client order id we sent, so a local order with
        # that id means "already accounted". Query it lazily per candidate instead of loading
        # every order id.
        triggered: Optional[tuple[str, str, Optional[Decimal]]] = None
        for reason, oid, px in (
            ("STOP_LOSS_EXCHANGE", pos.protection_order_id, pos.stop_loss_price),
            ("TAKE_PROFIT_EXCHANGE", pos.take_profit_order_id, pos.take_profit_price),
        ):
            if not oid or str(oid).startswith(("dry-", "prot-", "prov-")):
                continue
            po = await gate_client.get_price_order(settings, str(oid))
            if po and str(po.get("status")) == "finished" and str(po.get("finish_as")) == "succeeded":
                triggered = (reason, str(oid), px)
                break

        opened_ts = (pos.opened_at or utcnow()).replace(tzinfo=timezone.utc).timestamp() - 5
        want_side = "long" if pos.side == "LONG" else "short"
        match: Optional[dict[str, Any]] = None
        interrupted: TradeOrder | None = None
        already_booked: Optional[dict[str, Any]] = None
        for row in await gate_client.get_position_close(settings, pos.symbol):
            try:
                t = float(row.get("time") or 0)
            except (TypeError, ValueError):
                continue
            if t < opened_ts or str(row.get("side") or "").lower() != want_side:
                continue
            first_open = int(row.get("first_open_time") or 0)
            if first_open and pos.exchange_position_id and pos.exchange_position_id != f"gate-open:{first_open}":
                continue
            if first_open and first_open > opened_ts + 10:
                continue
            # The exchange's close row echoes the client order id of the close we sent. If we
            # already have that order, this fill is booked; taking it again is a double count.
            row_text = str(row.get("text") or "")
            local_order = await session.scalar(
                select(TradeOrder).where(TradeOrder.client_order_id == row_text)
            ) if row_text else None
            if local_order is not None:
                await session.refresh(pos)
                if (
                    pos.status == "CLOSING"
                    and local_order.symbol == pos.symbol
                    and local_order.execution_mode == pos.execution_mode
                    and local_order.side == ("SELL" if pos.side == "LONG" else "BUY")
                    and local_order.quantity == pos.quantity
                    and local_order.created_at >= pos.opened_at
                ):
                    interrupted = local_order
                    match = row
                    break
                already_booked = row
                continue
            match = row
            break

        if triggered is None and match is None:
            if already_booked is not None:
                # The close we booked locally already covers the exchange row. Do NOT book it
                # again, but make sure a race that left the position OPEN doesn't turn into a
                # drift alarm: mark it closed without touching any PnL.
                pos.close_reason = "EXCHANGE_CLOSED"
                await retire_position(session, settings, pos)
                return {
                    "action": "CLOSE_ALREADY_BOOKED",
                    "symbol": pos.symbol,
                    "side": pos.side,
                    "client_order_id": str(already_booked.get("text") or ""),
                }
            return None

        reason = triggered[0] if triggered else "EXCHANGE_CLOSED"
        text = str((match or {}).get("text") or "").lower()
        if "liq" in text:
            reason = "LIQUIDATION"
        elif "adl" in text or "deleverag" in text:
            reason = "ADL"

        exit_price: Optional[Decimal] = None
        pnl_override: Optional[Decimal] = None
        if match:
            # Gate: for side=long, short_price is the closing price; for side=short, long_price is.
            raw_px = match.get("short_price") if pos.side == "LONG" else match.get("long_price")
            try:
                if raw_px not in (None, "", "0"):
                    exit_price = Decimal(str(raw_px))
            except Exception:  # noqa: BLE001
                exit_price = None
            try:
                if match.get("pnl") not in (None, ""):
                    pnl_override = Decimal(str(match["pnl"]))
            except Exception:  # noqa: BLE001
                pnl_override = None
        if exit_price is None and triggered and triggered[2] is not None:
            exit_price = Decimal(str(triggered[2]))
        if exit_price is None:
            mk = bus.latest_marks.get(pos.symbol) or bus.latest_prices.get(pos.symbol)
            exit_price = Decimal(str(mk)) if mk else Decimal(str(pos.entry_price))

        if interrupted is not None:
            interrupted.status = "FILLED"
            interrupted.finished_at = interrupted.finished_at or utcnow()
            intent = await session.scalar(select(OrderIntent).where(
                OrderIntent.client_order_id == interrupted.client_order_id
            ))
            if intent is not None:
                intent.status = "FILLED"
        pnl = await finalize_close(
            session,
            settings,
            pos,
            exit_price=exit_price,
            reason=reason,
            order=interrupted,
            channel=interrupted.exec_channel if interrupted else "EXCHANGE_PROTECTION",
            fee=Decimal(str(interrupted.fee_amount or 0)) if interrupted else Decimal("0"),
            pnl_override=pnl_override,
            skip_cancel_ids=[triggered[1]] if triggered else [],
        )
        if reason in {"LIQUIDATION", "ADL"}:
            await notifier.emit(
                event_key="POSITION_LIQUIDATED",
                level="P0",
                title="仓位被强平/减仓" if reason == "LIQUIDATION" else "仓位被自动减仓(ADL)",
                message=f"{pos.symbol} {pos.side} pnl={pnl}",
                dedupe_key=f"liq:{pos.id}",
            )
        return {
            "action": "CLOSED_BY_EXCHANGE",
            "reason": reason,
            "symbol": pos.symbol,
            "side": pos.side,
            "position_id": pos.id,
            "exit_price": str(exit_price),
            "pnl": str(pnl),
        }

    # ------------------------------------------------------------------ G-05: adopt filled-late entry
    async def _try_adopt_orphan(
        self, session, settings, symbol: str, side: str, remote: dict[str, Any]
    ) -> Optional[Position]:
        """Exchange has a position we have no row for. If it matches a system entry order (late LIMIT
        fill / ack-only path / partial fill before timeout-cancel), create the Position from that order
        so SL/TP, PnL and risk accounting apply. Otherwise return None (genuine foreign position)."""
        order_side = "BUY" if side == "LONG" else "SELL"
        now = utcnow()
        since = now - timedelta(hours=24)
        cands = (
            await session.scalars(
                select(TradeOrder)
                .where(
                    TradeOrder.symbol == symbol,
                    TradeOrder.side == order_side,
                    TradeOrder.execution_mode == settings.execution_mode,
                    TradeOrder.exec_channel == "GATE_API",
                    TradeOrder.created_at >= since,
                    TradeOrder.stop_loss.isnot(None),
                    TradeOrder.status.in_(
                        ["SUBMITTING", "ACKNOWLEDGED", "OPEN", "NEW", "PARTIALLY_FILLED", "CANCELED", "UNKNOWN", "FILLED"]
                    ),
                )
                .order_by(TradeOrder.created_at.desc())
            )
        ).all()
        chosen: Optional[TradeOrder] = None
        for o in cands:
            opened = int((remote.get("raw") or {}).get("open_time") or 0)
            submitted = (o.submitted_at or o.created_at).replace(tzinfo=timezone.utc).timestamp()
            if opened and (opened < submitted - 5 or opened > submitted + max(60, settings.open_limit_timeout_seconds or 15) + 5):
                continue
            if o.status == "SUBMITTING" and o.submitted_at and (now - o.submitted_at).total_seconds() < 60:
                continue  # orchestrator is still processing this order's response
            linked = await session.scalar(
                select(Position.id).where(
                    Position.symbol == symbol,
                    Position.side == side,
                    Position.opened_at >= (o.submitted_at or o.created_at) - timedelta(seconds=2),
                )
            )
            if linked is not None:
                continue
            chosen = o
            break
        if chosen is None:
            return None

        prot = chosen.protection_json or {}
        stop_id = prot.get("stop_order_id")
        tp_id = prot.get("tp_order_id")
        if stop_id:
            po = await gate_client.get_price_order(settings, str(stop_id))
            if po is not None and str(po.get("status")) in {"finished", "invalid"}:
                stop_id = None  # no longer live => the re-arm step below will place a fresh one
        if tp_id:
            po = await gate_client.get_price_order(settings, str(tp_id))
            if po is not None and str(po.get("status")) in {"finished", "invalid"}:
                tp_id = None

        st = await session.get(Strategy, chosen.strategy_id) if chosen.strategy_id else None
        qty = Decimal(str(remote.get("quantity") or 0))
        entry = Decimal(str(remote.get("entry_price") or chosen.price or 0))
        pos = Position(
            strategy_id=chosen.strategy_id,
            symbol=symbol,
            market_type=(st.market_type if st else "futures"),
            side=side,
            quantity=qty,
            entry_price=entry,
            stop_loss_price=chosen.stop_loss,
            take_profit_price=chosen.take_profit,
            position_mode=str(remote.get("position_mode") or "single"),
            pos_margin_mode=str(remote.get("pos_margin_mode") or "cross"),
            leverage=Decimal(str(remote.get("leverage") or (st.target_leverage if st else 1))),
            execution_mode=settings.execution_mode,
            status="OPEN",
            stop_trigger_price_type=(prot.get("stop_price_type") or (st.stop_trigger_price_type if st else "MARK")),
            take_profit_trigger_price_type=(prot.get("tp_price_type") or (st.take_profit_trigger_price_type if st else "MARK")),
            protection_expiration=(st.protection_expiration_seconds if st else 604800),
            protection_order_id=str(stop_id) if stop_id else None,
            take_profit_order_id=str(tp_id) if tp_id else None,
            entry_order_id=chosen.client_order_id,
            exchange_position_id=f"gate-open:{opened}" if opened else None,
            contract_multiplier=Decimal(str(prot.get("contract_multiplier") or "1")),
            stop_version=1,
            last_reconciled_at=now,
        )
        session.add(pos)
        await session.flush()

        chosen.status = "FILLED"
        chosen.filled_quantity = qty
        chosen.average_fill_price = entry
        chosen.finished_at = chosen.finished_at or now
        intent = await session.scalar(
            select(OrderIntent).where(OrderIntent.client_order_id == chosen.client_order_id)
        )
        if intent is not None:
            intent.status = "FILLED"
        # drop the provisional (hash-keyed) local stop registered at order time
        bus.hard_stops.pop(hash(chosen.client_order_id) & 0x7FFFFFFF, None)

        actions: list[dict[str, Any]] = []
        await self._rearm_stop_if_missing(session, settings, pos, actions)
        # Unconditional: `_rearm_stop_if_missing` may have downgraded the status to
        # RECONCILIATION_REQUIRED, and a position must never be unprotected on the local side just
        # because the *exchange* order could not be placed.
        self._register_local_stop(pos)
        await self._ensure_position_stop(session, pos)
        await notifier.emit(
            event_key="ORPHAN_ADOPTED",
            level="P1",
            title="延迟成交仓位已接管",
            message=(
                f"{symbol} {side} qty={qty} 匹配订单 {chosen.client_order_id}，"
                f"已建立本地仓位 #{pos.id} 并挂载止损/止盈"
            ),
            dedupe_key=f"adopt:{pos.id}",
        )
        return pos

    def _register_local_stop(self, pos: Position) -> None:
        """Arm the in-process stop (stop_monitor) for a position, whatever the exchange state is.

        This is the last line of defence and it must never depend on `status`: on 2026-12-14 an
        adopted position ended up `RECONCILIATION_REQUIRED` (protection placement failed) and the
        old `if pos.status == "OPEN"` guard skipped the local stop too — a real position with zero
        protection, locally and on the exchange. `bus.hard_stops` is what `stop_monitor` scans every
        200ms, so filling it is cheap and always correct.
        """
        if pos.id is None or pos.stop_loss_price is None:
            return
        bus.hard_stops[pos.id] = HardStop(
            position_id=pos.id,
            symbol=pos.symbol,
            side=pos.side,
            stop_price=pos.stop_loss_price,
            price_type=pos.stop_trigger_price_type or "MARK",
            quantity=pos.quantity,
            version=int(getattr(pos, "stop_version", 1) or 1),
            take_profit=pos.take_profit_price,
        )

    async def _rearm_stop_if_missing(self, session, settings, pos: Position, actions: list) -> bool:
        """Exchange has the position; make sure a stop conditional order exists. Returns True when drift remains."""
        if pos.protection_order_id or pos.stop_loss_price is None:
            return False
        try:
            prot = await gate_client.place_price_order(
                settings,
                symbol=pos.symbol,
                side=pos.side,
                quantity=pos.quantity,
                trigger_price=pos.stop_loss_price,
                price_type=pos.stop_trigger_price_type or "MARK",
                rule=2 if pos.side == "LONG" else 1,
                expiration=int(pos.protection_expiration or 604800),
                reduce_only=True,
                auto_size=True,
                text=f"t-rsl-{pos.id}",
            )
        except Exception as exc:  # noqa: BLE001 - a raise here used to abort the whole reconcile run
            prot = {"ok": False, "message": f"{type(exc).__name__}: {exc}"}
        if prot.get("ok"):
            pos.protection_order_id = str(prot.get("id") or "")
            actions.append({"action": "REARM_STOP", "symbol": pos.symbol, "id": pos.protection_order_id})
            await notifier.emit(
                event_key="MISSING_STOP",
                level="P0",
                title="有仓无止损已补挂",
                message=f"{pos.symbol} {pos.side} 补挂保护单 {pos.protection_order_id}",
                dedupe_key=f"missing-stop:{pos.symbol}:{pos.side}",
            )
            self._register_local_stop(pos)
            return False
        # Could not place it: keep the position locally protected, block new opens, and say why.
        self._register_local_stop(pos)
        pos.status = "RECONCILIATION_REQUIRED"
        actions.append({"action": "REARM_STOP_FAILED", "symbol": pos.symbol, "error": str(prot.get("message") or "")})
        await notifier.emit(
            event_key="MISSING_STOP",
            level="P0",
            title="有仓无止损且补挂失败",
            message=f"{pos.symbol} {pos.side} qty={pos.quantity} 交易所保护单补挂失败："
            f"{str(prot.get('message') or prot.get('error_code') or 'unknown')[:200]}；"
            "已启用本地止损并转 RECONCILIATION_REQUIRED，请人工确认",
            dedupe_key=f"missing-stop-failed:{pos.symbol}:{pos.side}",
        )
        return True

    # ------------------------------------------------------------------ G-08: auto_flatten_on_drift (orphans)
    async def _auto_flatten_orphan(self, session, settings, symbol: str, side: str, remote: dict[str, Any]) -> bool:
        qty = Decimal(str(remote.get("quantity") or 0))
        if qty <= 0:
            return False
        import uuid

        cid = f"t-af-{uuid.uuid4().hex[:16]}"
        try:
            res = await gate_client.close_position(
                settings, symbol=symbol, side=side, quantity=qty, client_order_id=cid, protective=True
            )
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "message": str(exc)}
        if not res.get("ok"):
            return False
        mk = bus.latest_marks.get(symbol) or bus.latest_prices.get(symbol)
        entry = Decimal(str(remote.get("entry_price") or 0))
        exit_px = Decimal(str(res.get("average_fill_price") or mk or entry))
        probe = Position(symbol=symbol, side=side, contract_multiplier=Decimal("1"))
        mult = await resolve_multiplier(settings, probe)
        pnl = compute_pnl(side, entry, exit_px, qty, mult)
        now = utcnow()
        session.add(
            TradeOrder(
                client_order_id=cid,
                symbol=symbol,
                side="SELL" if side == "LONG" else "BUY",
                exec_channel="AUTO_FLATTEN",
                quantity=qty,
                requested_quantity=qty,
                price=exit_px,
                average_fill_price=exit_px,
                filled_quantity=qty,
                realized_pnl=pnl,
                execution_mode=settings.execution_mode,
                status="FILLED",
                order_type="MARKET",
                time_in_force="IOC",
                exchange_order_id=res.get("exchange_order_id"),
                submitted_at=now,
                finished_at=now,
            )
        )
        return True

    async def _release_unknown_intents(
        self,
        session: Any,
        settings: Any,
        unknown: list[OrderIntent],
        remote_positions: list[dict[str, Any]],
        actions: list[dict[str, Any]],
    ) -> list[OrderIntent]:
        """Decide the fate of intents that matched no *open* order; return the ones still blocking.

        `UNKNOWN` means "we sent it, but we cannot see it in the open orders". Two very different
        situations hide there, and only order history can tell them apart:

        * the order did reach Gate and filled while we were down -> present in
          `/orders?status=finished` -> mark FILLED/CANCELED, and let the position side adopt it;
        * the send never landed -> nothing anywhere -> after `UNKNOWN_INTENT_RELEASE_SEC`, with the
          symbol's local and remote positions in agreement, mark FAILED.

        Everything else keeps the block (fail-closed): too recent, history unreachable, or a position
        mismatch that could be our own fill. Without this pass an unplaceable intent blocks **every**
        new open for the life of the database (docs/Gate-v1.0.10 §2.6).
        """
        if not unknown:
            return unknown
        history: dict[str, list[dict[str, Any]]] = {}
        # A lookup that FAILED must not be cached as "there is no such order": the next intent of the
        # same symbol would then be released without ever confirming anything.
        unreachable: set[str] = set()
        still: list[OrderIntent] = []
        for intent in unknown:
            created = intent.created_at or datetime.now(timezone.utc).replace(tzinfo=None)
            age = (datetime.now(timezone.utc).replace(tzinfo=None) - created).total_seconds()
            if age < UNKNOWN_INTENT_RELEASE_SEC:
                still.append(intent)
                continue
            if intent.symbol in unreachable:
                still.append(intent)
                continue
            if intent.symbol not in history:
                try:
                    history[intent.symbol] = await gate_client.list_finished_orders(
                        settings, intent.symbol
                    )
                except Exception as exc:  # noqa: BLE001 - no history means no decision
                    logger.warning("finished-order lookup failed for %s: %s", intent.symbol, exc)
                    unreachable.add(intent.symbol)
                    still.append(intent)
                    continue
            hit = next(
                (o for o in history.get(intent.symbol, []) if _order_matches_intent(o, intent)), None
            )
            if hit is not None:
                filled = abs(Decimal(str(hit.get("size") or 0))) - abs(
                    Decimal(str(hit.get("left") or 0))
                )
                intent.status = "FILLED" if filled > 0 else "CANCELED"
                intent.exchange_order_id = str(hit.get("id") or intent.exchange_order_id)
                actions.append(
                    {
                        "action": "INTENT_RESOLVED_FROM_HISTORY",
                        "client_order_id": intent.client_order_id,
                        "status": intent.status,
                    }
                )
                await notifier.emit(
                    event_key="INTENT_RESOLVED_FROM_HISTORY",
                    level="P1",
                    title="未知意图已从交易所历史核实",
                    message=f"{intent.symbol} {intent.client_order_id} 已确定为 {intent.status}"
                    f"（交易所订单 {intent.exchange_order_id}）；持仓差异由对账接管",
                    dedupe_key=f"intent-history:{intent.client_order_id}",
                )
                continue
            if not await self._positions_agree(session, intent.symbol, remote_positions):
                # A position we cannot account for could be this very fill: never release into that.
                still.append(intent)
                continue
            intent.status = "FAILED"
            intent.last_error = "released by reconciler: no order or fill on the exchange"
            actions.append(
                {"action": "INTENT_RELEASED", "client_order_id": intent.client_order_id}
            )
            await notifier.emit(
                event_key="INTENT_RELEASED",
                level="P1",
                title="未知意图已释放（当时并未到达交易所）",
                message=f"{intent.symbol} {intent.client_order_id} 已置 FAILED：交易所既无此单也无对应成交，"
                f"本地与交易所持仓一致；开仓限制解除",
                dedupe_key=f"intent-release:{intent.client_order_id}",
            )
        return still

    async def _positions_agree(
        self, session: Any, symbol: str, remote_positions: list[dict[str, Any]]
    ) -> bool:
        """True when local OPEN positions and the exchange agree for `symbol`, side by side."""
        rows = (
            await session.scalars(
                select(Position).where(
                    Position.symbol == symbol,
                    Position.status.in_(["OPEN", "OPENING", "CLOSING", "RECONCILIATION_REQUIRED"]),
                )
            )
        ).all()
        local: dict[str, Decimal] = {}
        for p in rows:
            qty = abs(Decimal(str(p.quantity or 0)))
            if qty > 0:
                local[p.side] = local.get(p.side, Decimal("0")) + qty
        remote: dict[str, Decimal] = {}
        for r in remote_positions:
            if str(r.get("symbol")) != symbol:
                continue
            qty = abs(Decimal(str(r.get("quantity") or 0)))
            if qty > 0:
                side = str(r.get("side"))
                remote[side] = remote.get(side, Decimal("0")) + qty
        return local == remote

    async def _ensure_position_stop(self, session, pos: Position) -> None:
        if pos.stop_loss_price is None:
            return
        existing = await session.scalar(
            select(PositionStop).where(
                PositionStop.position_id == pos.id,
                PositionStop.status == "ACTIVE",
            )
        )
        version = int(getattr(pos, "stop_version", 1) or 1)
        if existing:
            existing.stop_price = pos.stop_loss_price
            existing.qty = pos.quantity
            existing.version = version
            existing.protection_order_id = pos.protection_order_id
        else:
            session.add(
                PositionStop(
                    position_id=pos.id,
                    symbol=pos.symbol,
                    side=pos.side,
                    stop_price=pos.stop_loss_price,
                    qty=pos.quantity,
                    version=version,
                    protection_order_id=pos.protection_order_id,
                    price_type=pos.stop_trigger_price_type or "MARK",
                    status="ACTIVE",
                )
            )


reconciler = Reconciler()
