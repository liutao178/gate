from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from decimal import ROUND_DOWN, Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.gate_client import gate_client
from app.core.indicators import atr as atr_series
from app.core.indicators import candles_to_df
from app.core.notifier import notifier
from app.core.position_closer import finalize_close
from app.core.shared_bus import HardStop, bus
from app.models import (
    AuditLog,
    NiReduceProgress,
    OrderIntent,
    Position,
    PositionStop,
    SystemSetting,
    TradeOrder,
)

logger = logging.getLogger(__name__)


def _quantize(qty: Decimal, step: Decimal = Decimal("0.0001")) -> Decimal:
    if step <= 0:
        step = Decimal("0.0001")
    return (qty / step).to_integral_value(rounding=ROUND_DOWN) * step


def _latest_atr(symbol: str, timeframe: str, period: int) -> Decimal | None:
    candles = bus.get_klines(symbol, timeframe)
    if len(candles) < period + 2:
        # fallback timeframe
        if timeframe != "15m":
            return _latest_atr(symbol, "15m", period)
        return None
    # drop forming candle if present — prefer last closed
    closed = candles[:-1] if len(candles) > period + 2 else candles
    df = candles_to_df(closed)
    if len(df) < period + 1:
        return None
    series = atr_series(df, period)
    val = series.iloc[-1]
    if val is None or (isinstance(val, float) and (val != val)):  # NaN
        return None
    try:
        out = Decimal(str(float(val)))
    except Exception:
        return None
    return out if out > 0 else None


def compute_tight_stop(
    *,
    side: str,
    entry: Decimal,
    current_stop: Decimal | None,
    atr_value: Decimal,
    atr_mult: float,
    mark: Decimal,
    min_stop_distance_pct: Decimal,
) -> Decimal | None:
    """Only tighten. LONG raises stop; SHORT lowers stop. Keep valid vs mark."""
    mult = Decimal(str(atr_mult))
    if side == "LONG":
        candidate = entry - mult * atr_value
        if current_stop is not None and current_stop > 0:
            new_sl = max(current_stop, candidate)
        else:
            new_sl = candidate
        ceiling = mark * (Decimal("1") - min_stop_distance_pct)
        if ceiling <= 0:
            return None
        new_sl = min(new_sl, ceiling)
        if current_stop is not None and current_stop > 0 and new_sl <= current_stop:
            return None  # not tighter
        if new_sl >= mark:
            return None
        return new_sl

    # SHORT
    candidate = entry + mult * atr_value
    if current_stop is not None and current_stop > 0:
        new_sl = min(current_stop, candidate)
    else:
        new_sl = candidate
    floor = mark * (Decimal("1") + min_stop_distance_pct)
    new_sl = max(new_sl, floor)
    if current_stop is not None and current_stop > 0 and new_sl >= current_stop:
        return None
    if new_sl <= mark:
        return None
    return new_sl


async def reduce_open_positions(
    session: AsyncSession,
    settings: SystemSetting,
    *,
    symbols: list[str],
    reduce_ratio: float,
    window_id: str,
    reduce_retry_max: int = 5,
) -> dict[str, Any]:
    """Partial reduceOnly flatten — target-qty idempotent (v1.0.8 P1-1).

    Progress keyed by (window_id, position_key, target_qty). Partial fills resume
    on later ticks until current qty <= target or REDUCE_STUCK.
    """
    ratio = float(reduce_ratio or 0)
    if ratio <= 0:
        return {"reduced": 0, "skipped": 0, "errors": ["reduce_ratio<=0"]}
    if ratio > 1:
        ratio = 1.0

    positions = (
        await session.scalars(
            select(Position).where(
                Position.status.in_(["OPEN", "OPENING"]),
                Position.symbol.in_(symbols),
            )
        )
    ).all()

    reduced = 0
    skipped = 0
    errors: list[str] = []

    for pos in positions:
        qty = Decimal(str(pos.quantity or 0))
        if qty <= 0:
            skipped += 1
            continue
        position_key = f"{pos.id}"
        # Initial target = floor(qty0 * (1-ratio)); once written, never raise target
        progress = await session.scalar(
            select(NiReduceProgress).where(
                NiReduceProgress.window_id == window_id,
                NiReduceProgress.position_key == position_key,
            )
        )
        if progress is None:
            target = _quantize(qty * (Decimal("1") - Decimal(str(ratio))))
            if target < 0:
                target = Decimal("0")
            if target >= qty:
                skipped += 1
                continue
            progress = NiReduceProgress(
                window_id=window_id,
                position_key=position_key,
                target_qty=target,
                filled_qty=Decimal("0"),
                status="PENDING",
                retry_count=0,
            )
            session.add(progress)
            await session.flush()
        elif progress.status == "DONE":
            skipped += 1
            continue
        elif progress.status == "REDUCE_STUCK":
            skipped += 1
            continue

        target = Decimal(str(progress.target_qty))
        cut = _quantize(qty - target)
        if cut <= 0:
            progress.status = "DONE"
            skipped += 1
            continue

        close_side = "SELL" if pos.side == "LONG" else "BUY"
        attempt = int(progress.retry_count or 0) + 1
        coid = f"ni-rd-{window_id[-10:]}-{pos.id}-a{attempt}"[:64]
        async with bus.symbol_locks[pos.symbol]:
            intent = OrderIntent(
                client_order_id=coid,
                strategy_id=pos.strategy_id,
                symbol=pos.symbol,
                side=close_side,
                order_type="MARKET",
                quantity=cut,
                price=None,
                reduce_only=True,
                status="PENDING",
            )
            session.add(intent)
            order = TradeOrder(
                client_order_id=coid,
                strategy_id=pos.strategy_id,
                symbol=pos.symbol,
                side=close_side,
                exec_channel="NEWS_INTEL",
                quantity=cut,
                requested_quantity=cut,
                price=bus.latest_prices.get(pos.symbol),
                execution_mode=settings.execution_mode,
                status="SUBMITTING",
                order_type="MARKET",
                time_in_force="IOC",
                submitted_at=datetime.utcnow(),
            )
            session.add(order)
            await session.flush()

            try:
                result = await gate_client.close_position(
                    settings,
                    symbol=pos.symbol,
                    side=pos.side,
                    quantity=cut,
                    client_order_id=coid,
                    protective=True,
                )
            except Exception as exc:  # noqa: BLE001
                intent.status = "FAILED"
                intent.last_error = str(exc)
                order.status = "UNKNOWN"
                order.last_error_message = str(exc)
                progress.retry_count = attempt
                if attempt >= int(reduce_retry_max or 5):
                    await _mark_reduce_stuck(progress, pos, window_id, str(exc))
                errors.append(f"{pos.symbol}:{exc}")
                continue

            # Book what the exchange actually filled (docs §23.14.3 E5): an IOC close can fill only part of `cut`
            # (status PARTIAL / ok=False). Missing `filled_quantity` (DRY_RUN) means the whole request.
            done = cut
            raw_fill = result.get("filled_quantity")
            if raw_fill not in (None, ""):
                try:
                    done = max(Decimal("0"), min(cut, Decimal(str(raw_fill))))
                except Exception:  # noqa: BLE001
                    done = cut if result.get("ok") else Decimal("0")
            partial = (not result.get("ok")) and result.get("status") == "PARTIAL" and done > 0
            if (result.get("ok") or partial) and done > 0:
                intent.status = "FILLED" if done >= cut else "PARTIAL"
                order.status = "FILLED" if done >= cut else "PARTIALLY_FILLED"
                order.filled_quantity = done
                order.finished_at = datetime.utcnow()
                progress.filled_qty = Decimal(str(progress.filled_qty or 0)) + done
                progress.retry_count = attempt
                if partial:
                    errors.append(f"{pos.symbol}:{result.get('message') or 'CLOSE_PARTIAL'}")
                cut = done
                remain = qty - cut
                fp = result.get("average_fill_price")
                mk = bus.latest_marks.get(pos.symbol) or bus.latest_prices.get(pos.symbol)
                exit_px = Decimal(str(fp)) if fp else (Decimal(str(mk)) if mk else Decimal(str(pos.entry_price)))
                order.average_fill_price = exit_px
                await finalize_close(
                    session,
                    settings,
                    pos,
                    exit_price=exit_px,
                    reason="NEWS_REDUCE",
                    order=order,
                    channel="NEWS_INTEL",
                    quantity=cut,
                    full=remain <= 0,
                )
                if remain <= 0:
                    pos.quantity = Decimal("0")
                    progress.status = "DONE"
                else:
                    pos.quantity = remain
                    if remain <= target:
                        progress.status = "DONE"
                reduced += 1
                session.add(
                    AuditLog(
                        strategy_id=pos.strategy_id,
                        symbol=pos.symbol,
                        trigger_source="NEWS_INTEL",
                        signal_direction=pos.side,
                        final_action="NEWS_WINDOW_REDUCE",
                        risk_approved=True,
                        risk_reason=f"reduce_ratio={ratio}",
                        indicators_snapshot={
                            "window_id": window_id,
                            "cut": str(cut),
                            "remain": str(pos.quantity),
                            "target_qty": str(target),
                            "client_order_id": coid,
                            "attempt": attempt,
                        },
                    )
                )
            else:
                intent.status = "FAILED"
                intent.last_error = str(result.get("message") or result.get("error_code"))
                order.status = "UNKNOWN"
                progress.retry_count = attempt
                if attempt >= int(reduce_retry_max or 5):
                    await _mark_reduce_stuck(
                        progress, pos, window_id, str(result.get("message") or result.get("error_code"))
                    )
                order.last_error_code = str(result.get("error_code") or "")
                order.last_error_message = str(result.get("message") or "")
                errors.append(f"{pos.symbol}:{intent.last_error}")

    return {"reduced": reduced, "skipped": skipped, "errors": errors}


TAKEOVER_ATR_MULT = Decimal("1.0")


async def _mark_reduce_stuck(progress: Any, pos: Any, window_id: str, reason: str) -> None:
    """Single place for REDUCE_STUCK: state + metric + P0 (v1.0.8 §9.1 news_intel.reduce_stuck)."""
    progress.status = "REDUCE_STUCK"
    metrics = bus.news_intel.setdefault("metrics", {})
    metrics["reduce_stuck_total"] = int(metrics.get("reduce_stuck_total") or 0) + 1
    await notifier.emit(
        event_key="news_intel.reduce_stuck",
        level="P0",
        title="事件窗减仓卡住（需人工）",
        message=f"{pos.symbol} pos={pos.id} target={progress.target_qty} reason={reason}",
        dedupe_key=f"ni-reduce-stuck-{window_id}-{pos.id}",
    )


async def local_stop_takeover(
    session: AsyncSession,
    *,
    symbol: str,
    source_order_id: str,
    atr_timeframe: str = "5m",
    atr_period: int = 14,
) -> dict[str, Any]:
    """v1.0.8 §5.4 UNKNOWN: never cancel the order. Ensure every open position on `symbol`
    has a local hard stop (StopMonitor), so an unclassified entry that fills is not left
    unprotected locally. Only fills gaps: positions with an existing hard stop are untouched.
    """
    positions = (
        await session.scalars(
            select(Position).where(
                Position.status.in_(["OPEN", "OPENING"]),
                Position.symbol == symbol,
            )
        )
    ).all()
    armed = 0
    no_stop: list[int] = []
    for pos in positions:
        if pos.id in bus.hard_stops:
            continue
        stop = Decimal(str(pos.stop_loss_price)) if pos.stop_loss_price is not None else None
        if stop is None or stop <= 0:
            atr_v = _latest_atr(symbol, atr_timeframe, int(atr_period))
            if atr_v is None:
                no_stop.append(pos.id)
                continue
            entry = Decimal(str(pos.entry_price))
            if pos.side == "LONG":
                stop = entry - TAKEOVER_ATR_MULT * atr_v
            else:
                stop = entry + TAKEOVER_ATR_MULT * atr_v
            pos.stop_loss_price = stop
            # a locally-generated stop with no exchange protection behind it is unprotected on Gate
            await notifier.emit(
                event_key="UNPROTECTED_ORDERS",
                level="P0",
                title="UNKNOWN 挂单接管：仅本地止损",
                message=f"{symbol} pos={pos.id} local_stop={stop} source={source_order_id}",
                dedupe_key=f"ni-takeover-{pos.id}-{stop}",
            )
        bus.hard_stops[pos.id] = HardStop(
            position_id=pos.id,
            symbol=symbol,
            side=pos.side,
            stop_price=stop,
            price_type=pos.stop_trigger_price_type or "MARK",
            quantity=pos.quantity,
            version=int(pos.stop_version or 1),
            take_profit=pos.take_profit_price,
        )
        armed += 1
    if no_stop:
        await notifier.emit(
            event_key="news_intel.takeover_no_stop",
            level="P0",
            title="UNKNOWN 挂单接管失败：无止损价且无 ATR",
            message=f"{symbol} positions={no_stop}",
            dedupe_key=f"ni-takeover-nostop-{symbol}",
        )
    return {"armed": armed, "no_stop": no_stop}


class _TightenAbort(Exception):
    """Internal: skip placing the new stop (old one could not be cancelled)."""


async def tighten_stops(
    session: AsyncSession,
    settings: SystemSetting,
    *,
    symbols: list[str],
    window_id: str,
    atr_timeframe: str = "5m",
    atr_period: int = 14,
    atr_mult: float = 1.0,
) -> dict[str, Any]:
    """Tighten protective stops using ATR. Never loosens. Idempotent if already tight."""
    positions = (
        await session.scalars(
            select(Position).where(
                Position.status.in_(["OPEN", "OPENING"]),
                Position.symbol.in_(symbols),
            )
        )
    ).all()

    tightened = 0
    skipped = 0
    errors: list[str] = []
    min_dist = Decimal(str(getattr(settings, "min_stop_distance_pct", None) or "0.003"))

    for pos in positions:
        atr_v = _latest_atr(pos.symbol, atr_timeframe, int(atr_period))
        if atr_v is None:
            skipped += 1
            errors.append(f"{pos.symbol}:atr_unavailable")
            continue

        mark = bus.latest_marks.get(pos.symbol) or bus.latest_prices.get(pos.symbol) or pos.entry_price
        mark = Decimal(str(mark))
        entry = Decimal(str(pos.entry_price))
        cur = Decimal(str(pos.stop_loss_price)) if pos.stop_loss_price is not None else None
        new_sl = compute_tight_stop(
            side=pos.side,
            entry=entry,
            current_stop=cur,
            atr_value=atr_v,
            atr_mult=atr_mult,
            mark=mark,
            min_stop_distance_pct=min_dist,
        )
        if new_sl is None:
            skipped += 1
            continue

        async with bus.symbol_locks[pos.symbol]:
            old_prot = pos.protection_order_id
            old_ver = int(getattr(pos, "stop_version", 1) or 1)
            new_ver = old_ver + 1

            # v1.0.8 §5.5: StopMonitor takes over locally with the TIGHTER stop first,
            # so the cancel→place gap is never unprotected (we only tighten).
            bus.hard_stops[pos.id] = HardStop(
                position_id=pos.id,
                symbol=pos.symbol,
                side=pos.side,
                stop_price=new_sl,
                price_type=pos.stop_trigger_price_type or "MARK",
                quantity=pos.quantity,
                version=new_ver,
                take_profit=pos.take_profit_price,
            )
            pos.stop_loss_price = new_sl
            pos.stop_version = new_ver

            t_start = datetime.utcnow()
            place_ok = True
            old_cancelled = False
            prot: dict[str, Any] = {"ok": True, "id": None}
            if settings.execution_mode != "DRY_RUN":
                if old_prot:
                    try:
                        cancel_res = await gate_client.cancel_price_order(settings, str(old_prot))
                    except Exception as exc:  # noqa: BLE001
                        cancel_res = {"ok": False, "message": str(exc)}
                    if cancel_res.get("ok"):
                        old_cancelled = True
                    else:
                        # old stop is still live on the exchange: abort this tighten, keep it
                        place_ok = False
                        prot = {"ok": False, "message": f"cancel_old_failed:{cancel_res.get('message')}"}
                try:
                    if not place_ok:
                        raise _TightenAbort()
                    prot = await asyncio.wait_for(
                        gate_client.place_price_order(
                            settings,
                            symbol=pos.symbol,
                            side=pos.side,
                            quantity=pos.quantity,
                            trigger_price=new_sl,
                            price_type=pos.stop_trigger_price_type or "MARK",
                            rule=2 if pos.side == "LONG" else 1,
                            expiration=int(pos.protection_expiration or 604800),
                            reduce_only=True,
                            auto_size=True,
                            text=f"t-nt-{window_id[-6:]}-{pos.id}"[:28],
                        ),
                        timeout=3.0,
                    )
                    place_ok = bool(prot.get("ok"))
                except _TightenAbort:
                    pass
                except asyncio.TimeoutError:
                    place_ok = False
                    prot = {"ok": False, "message": "place_timeout_3s"}
                except Exception as exc:  # noqa: BLE001
                    place_ok = False
                    prot = {"ok": False, "message": str(exc)}
            else:
                # Dry-Run: simulate local protection id
                prot = {"ok": True, "id": f"dry-nt-{pos.id}-{new_ver}"}

            elapsed_ms = (datetime.utcnow() - t_start).total_seconds() * 1000
            if not place_ok:
                # ROLLBACK: restore old stop + re-arm old protection (best effort), P0
                pos.stop_loss_price = cur
                pos.stop_version = old_ver
                if cur is not None:
                    bus.hard_stops[pos.id] = HardStop(
                        position_id=pos.id,
                        symbol=pos.symbol,
                        side=pos.side,
                        stop_price=cur,
                        price_type=pos.stop_trigger_price_type or "MARK",
                        quantity=pos.quantity,
                        version=old_ver,
                        take_profit=pos.take_profit_price,
                    )
                    # only re-arm the old stop if it is no longer live on the exchange
                    if settings.execution_mode != "DRY_RUN" and not old_cancelled and old_prot:
                        pos.protection_order_id = old_prot
                    elif settings.execution_mode != "DRY_RUN":
                        try:
                            rb = await gate_client.place_price_order(
                                settings,
                                symbol=pos.symbol,
                                side=pos.side,
                                quantity=pos.quantity,
                                trigger_price=cur,
                                price_type=pos.stop_trigger_price_type or "MARK",
                                rule=2 if pos.side == "LONG" else 1,
                                expiration=int(pos.protection_expiration or 604800),
                                reduce_only=True,
                                auto_size=True,
                                text=f"t-rb-{window_id[-6:]}-{pos.id}"[:28],
                            )
                            pos.protection_order_id = str(rb.get("id") or "") if rb.get("ok") else None
                            if not rb.get("ok"):
                                errors.append(f"{pos.symbol}:rollback_place_failed:{rb.get('message')}")
                        except Exception as exc:  # noqa: BLE001
                            pos.protection_order_id = None
                            errors.append(f"{pos.symbol}:rollback_place_failed:{exc}")
                    if not pos.protection_order_id and settings.execution_mode != "DRY_RUN":
                        pos.status = "RECONCILIATION_REQUIRED"
                errors.append(f"{pos.symbol}:tighten_rolled_back:{prot.get('message')}")
                from app.core.notifier import notifier

                await notifier.emit(
                    event_key="UNPROTECTED_ORDERS",
                    level="P0",
                    title="tighten 回滚（3s 内新保护单未确认）",
                    message=f"{pos.symbol} elapsed={elapsed_ms:.0f}ms {prot.get('message')}",
                    dedupe_key=f"ni-tighten-rb-{pos.id}-{new_ver}",
                )
                metrics = bus.news_intel.setdefault("metrics", {})
                metrics["tighten_rollback_total"] = int(metrics.get("tighten_rollback_total") or 0) + 1
                skipped += 1
                continue
            pos.protection_order_id = str(prot.get("id") or "") or pos.protection_order_id

            # deactivate old position_stops rows
            old_stops = (
                await session.scalars(
                    select(PositionStop).where(
                        PositionStop.position_id == pos.id,
                        PositionStop.status == "ACTIVE",
                    )
                )
            ).all()
            for ps in old_stops:
                ps.status = "REPLACED"

            session.add(
                PositionStop(
                    position_id=pos.id,
                    symbol=pos.symbol,
                    side=pos.side,
                    stop_price=new_sl,
                    qty=pos.quantity,
                    version=new_ver,
                    protection_order_id=pos.protection_order_id,
                    price_type=pos.stop_trigger_price_type or "MARK",
                    status="ACTIVE",
                )
            )
            bus.hard_stops[pos.id] = HardStop(
                position_id=pos.id,
                symbol=pos.symbol,
                side=pos.side,
                stop_price=new_sl,
                price_type=pos.stop_trigger_price_type or "MARK",
                quantity=pos.quantity,
                version=new_ver,
                take_profit=pos.take_profit_price,
            )
            session.add(
                AuditLog(
                    strategy_id=pos.strategy_id,
                    symbol=pos.symbol,
                    trigger_source="NEWS_INTEL",
                    signal_direction=pos.side,
                    final_action="NEWS_WINDOW_TIGHTEN",
                    risk_approved=True,
                    risk_reason=f"atr={atr_v} mult={atr_mult}",
                    indicators_snapshot={
                        "window_id": window_id,
                        "old_stop": str(cur) if cur is not None else None,
                        "new_stop": str(new_sl),
                        "atr": str(atr_v),
                        "mark": str(mark),
                        "stop_version": new_ver,
                    },
                )
            )
            tightened += 1

    return {
        "tightened": tightened,
        "skipped": skipped,
        "errors": errors,
        "atr_timeframe": atr_timeframe,
        "atr_period": atr_period,
        "atr_mult": atr_mult,
    }
