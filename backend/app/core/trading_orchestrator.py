from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import func, select, update

from app.core import liq_guard
from app.core.clock import utcnow
from app.core.gate_client import align_trigger_price, gate_client
from app.core.notifier import notifier
from app.core.openai_agent import openai_agent
from app.core.pnl import evaluate_margin, update_equity_peak
from app.core.position_closer import cancel_entry_protection, close_position_market
from app.core.reconciler import reconciler
from app.core.risk_guard import RiskDecision, risk_guard
from app.core.risk_profiles import entry_budget
from app.core.shared_bus import HardStop, MarketEvent, bus
from app.core.strategy_engine import suggest_stops
from app.core.time_sync import time_sync
from app.database import SessionLocal, get_system_settings
from app.models import (
    AuditLog,
    OrderIntent,
    Position,
    PositionStop,
    Strategy,
    StrategyRun,
    TradeFill,
    TradeOrder,
)


@dataclass
class _EntryDraft:
    """State handed to `_execute_entry` once a signal has cleared every gate.

    Explicit fields instead of a dozen parameters: the stage methods unpack them back
    into locals so the moved code stays readable and reviewable.
    """

    session: Any
    settings: Any
    event: MarketEvent
    strategy: Strategy
    run: Optional[StrategyRun]
    stage: dict[str, Any]
    direction: str
    indicators: dict[str, Any]
    ai_approved: bool
    ai_result: Any
    meta: dict[str, Any]
    risk: Any
    order: TradeOrder
    intent: OrderIntent
    side: str
    entry: Decimal
    stop_loss: Decimal
    take_profit: Decimal
    client_order_id: str
    eff_leverage: Decimal


class TradingOrchestrator:
    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._reconcile_task: Optional[asyncio.Task] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._liq_task: Optional[asyncio.Task] = None
        self._running = False
        self._ai_last_by_symbol: dict[str, float] = {}
        self._ai_inflight = 0
        # One-shot startup check: can a single minimum-size contract fit inside the per-position
        # notional cap at all? See `_check_min_size_reachable`.
        self._min_size_checked = False

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._running = True
        await gate_client.ensure_worker()
        self._task = asyncio.create_task(self._loop(), name="trading_orchestrator")
        self._reconcile_task = asyncio.create_task(self._reconcile_loop(), name="reconcile")
        self._heartbeat_task = asyncio.create_task(self._watchdog_heartbeat(), name="watchdog_hb")
        self._liq_task = asyncio.create_task(self._liq_loop(), name="liq_guard")

    async def stop(self) -> None:
        self._running = False
        for t in (self._task, self._reconcile_task, self._heartbeat_task, self._liq_task):
            if t:
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass

    async def _watchdog_heartbeat(self) -> None:
        from app.config import get_settings

        while self._running:
            bus.touch_watchdog()
            try:
                path = get_settings().resolve_app_data_dir() / "watchdog.heartbeat"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(str(int(time.time() * 1000)), encoding="utf-8")
            except Exception:
                pass
            try:
                from app.core.news_intel.runtime import news_intel_runtime

                await news_intel_runtime.watchdog_check()
            except Exception:  # noqa: BLE001 - the watchdog itself must never die
                import logging

                logging.getLogger(__name__).exception("news_intel watchdog check failed")
            if time_sync.needs_refresh():
                await time_sync.sync()
                bus.time_offset_ms = time_sync.offset_ms
            await asyncio.sleep(15)

    async def _loop(self) -> None:
        while self._running:
            bus.touch_orchestrator()
            try:
                event = await asyncio.wait_for(bus.event_queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            try:
                async with bus.symbol_locks[event.symbol]:
                    await self._handle_event(event)
            except Exception as exc:  # noqa: BLE001
                async with SessionLocal() as session:
                    session.add(
                        AuditLog(
                            strategy_id=event.strategy_id,
                            symbol=event.symbol,
                            trigger_source=event.source,
                            signal_direction="NONE",
                            final_action="NO_SIGNAL",
                            risk_reason=f"ORCH_ERROR:{type(exc).__name__}",
                            run_id=event.run_id,
                        )
                    )
                    await session.commit()

    async def _liq_loop(self) -> None:
        """Liquidation-distance monitor (docs §23.4): separate from the 30-300s reconcile cycle."""
        while self._running:
            interval = await self._liq_tick()
            await asyncio.sleep(interval)

    LIQ_FAIL_ALERT_AFTER = 3  # consecutive failed passes before the monitor is declared blind

    async def _liq_tick(self) -> int:
        """One monitor pass. Returns the sleep interval. Never raises (except cancellation).

        A monitor that keeps failing is a monitor that cannot see liquidation risk: after
        LIQ_FAIL_ALERT_AFTER consecutive failures raise a P0 `MARGIN_MONITOR_ERROR` and fail safe by blocking new
        opens (liq level WARN, `LIQ_LIMIT`); the first good pass clears both.
        """
        import logging

        interval = 5
        try:
            async with SessionLocal() as session:
                settings = await get_system_settings(session)
                interval = max(1, min(60, int(getattr(settings, "liq_monitor_interval_sec", None) or 5)))
                if (
                    settings.execution_mode != "DRY_RUN"
                    and not settings.mock_market
                    and gate_client.status == "VERIFIED"
                ):
                    await liq_guard.evaluate(session, settings)
                    await session.commit()
                else:
                    bus.liq_level, bus.liq_min_room, bus.liq_positions = "NORMAL", None, {}
            self._liq_fail = 0
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the monitor must never die
            logging.getLogger(__name__).exception("liq guard pass failed")
            self._liq_fail = getattr(self, "_liq_fail", 0) + 1
            if self._liq_fail >= self.LIQ_FAIL_ALERT_AFTER:
                bus.liq_level, bus.liq_min_room = "WARN", None
                await notifier.emit(
                    event_key="MARGIN_MONITOR_ERROR",
                    level="P0",
                    title="强平监控连续失败",
                    message=f"强平距离监控连续 {self._liq_fail} 次失败（{type(exc).__name__}: {exc}），"
                    "当前无法确认强平风险，已禁止新开仓，请人工检查持仓",
                    dedupe_key="liq-monitor-error",
                )
        return interval

    async def _check_min_size_reachable(self, settings: Any) -> None:
        """Warn once when the *smallest* possible contract already exceeds the position cap.

        A 48 USDT testnet account, `max_position_notional_pct=0.25` and ETH_USDT's 1-contract
        minimum (0.01 ETH ≈ 14.8 USDT) cannot satisfy both `>= min_notional` and `<= cap`, so
        every entry fails as EXPOSURE_EXCEEDED with nothing in the log explaining why. This is a
        configuration deadlock, not a market condition.
        """
        equity = Decimal(str(settings.account_equity_usdt or 0))
        if equity <= 0:
            return
        cap = equity * Decimal(str(settings.max_position_notional_pct or 0))
        if cap <= 0:
            return
        unreachable: list[str] = []
        for symbol in list(settings.allowed_symbols_json or [])[:4]:
            meta = await gate_client.get_market_meta(symbol, settings=settings)
            multiplier = Decimal(str(meta.get("contract_multiplier") or 1))
            min_qty = Decimal(str(meta.get("min_qty") or 1))
            mark = bus.latest_marks.get(symbol) or bus.latest_prices.get(symbol)
            if not mark:
                continue
            min_notional = min_qty * multiplier * Decimal(str(mark))
            if min_notional > cap:
                unreachable.append(f"{symbol} 1 张={min_notional:.2f} USDT > 上限 {cap:.2f} USDT")
        if not unreachable:
            return
        await notifier.emit(
            event_key="SIZE_UNREACHABLE",
            level="P1",
            title="最小下单量已超过每仓上限",
            message="；".join(unreachable)
            + f"（权益 {equity:.2f}，max_position_notional_pct={settings.max_position_notional_pct}）"
            "；任何开仓都会以 EXPOSURE_EXCEEDED 被拒，请调高上限或换更小的合约",
            dedupe_key="size-unreachable",
        )

    async def _reconcile_loop(self) -> None:
        while self._running:
            interval = 60
            try:
                async with SessionLocal() as session:
                    settings = await get_system_settings(session)
                    interval = max(30, min(300, settings.reconcile_interval_seconds or 60))
                    # `reconcile_alive` is judged against this, not a fixed 30s window.
                    bus.reconcile_interval_sec = interval
                    if settings.execution_mode != "DRY_RUN" and not self._min_size_checked:
                        self._min_size_checked = True
                        try:
                            await self._check_min_size_reachable(settings)
                        except Exception as exc:  # noqa: BLE001 - a check must not break reconcile
                            logging.getLogger(__name__).warning("min-size reachability check failed: %s", exc)
                    if settings.execution_mode != "DRY_RUN":
                        hc = await gate_client.health_check(settings)
                        settings.gate_status = gate_client.status
                        bus.gate_status = gate_client.status
                        if not hc.get("ok"):
                            bus.trading_ready = False
                            settings.boot_stage = "GATE_UNVERIFIED"
                            await session.commit()
                            bus.touch_reconcile()
                            await asyncio.sleep(min(interval, 30))
                            continue

                    # Cancel timed-out open limit orders
                    timeout_sec = int(settings.open_limit_timeout_seconds or 15)
                    pending = (
                        await session.scalars(
                            select(TradeOrder).where(
                                TradeOrder.status.in_(["SUBMITTING", "ACKNOWLEDGED", "OPEN", "NEW"]),
                                TradeOrder.order_type == "LIMIT",
                            )
                        )
                    ).all()
                    now = utcnow()
                    for order in pending:
                        if not order.submitted_at:
                            continue
                        age = (now - order.submitted_at).total_seconds()
                        if age < timeout_sec:
                            continue
                        try:
                            cancel_res = await gate_client.cancel_order(
                                settings,
                                order.client_order_id,
                                exchange_order_id=order.exchange_order_id,
                            )
                            if cancel_res.get("ok"):
                                order.status = "CANCELED"
                                order.finished_at = utcnow()
                                # A cancelled-unfilled entry keeps its t-sl/t-tp conditionals unless
                                # we remove them here (2026-12-15 #17).
                                await cancel_entry_protection(settings, order)
                            else:
                                order.status = "UNKNOWN"
                                order.last_error_code = cancel_res.get("error_code")
                                order.last_error_message = cancel_res.get("message")
                        except Exception as exc:  # noqa: BLE001
                            order.status = "UNKNOWN"
                            order.last_error_message = str(exc)

                    if settings.execution_mode != "DRY_RUN":
                        try:
                            # true equity (wallet + unrealised), NOT free margin: sizing and the
                            # drawdown guard must not see "available" shrink just because margin is in use.
                            acct = await gate_client.get_account(settings)
                            eq = acct.get("equity")
                            avail = acct.get("available")
                            if eq is not None and eq > 0:
                                settings.account_equity_usdt = eq
                                update_equity_peak(settings, eq)
                            elif (
                                eq is not None
                                and avail is not None
                                and avail > 0
                                and not getattr(self, "_equity_unreliable_warned", False)
                            ):
                                # LIVE on 2026-12-14: `total`=7.4e-9 while `available`=10640.11
                                # (single_currency / hedge account shape). equity = total + upnl
                                # therefore ≈0 → every open sizes to 0 and is rejected. Surface it
                                # instead of looking like "no signal".
                                self._equity_unreliable_warned = True
                                await notifier.emit(
                                    event_key="ACCOUNT_EQUITY_UNRELIABLE",
                                    level="P1",
                                    title="账户权益读取异常（total≈0，available>0）",
                                    message=(
                                        f"equity={eq} available={avail}：账户可能处于非 classic 模式"
                                        "（single_currency / 双向持仓）或资金不在合约账户；"
                                        "开仓会因权益≈0 被拒，请到 Gate 核对账户模式与资金"
                                    ),
                                    dedupe_key="equity-unreliable",
                                )
                            if eq is not None and eq > 0:
                                self._equity_unreliable_warned = False
                            state, ratio = evaluate_margin(settings, acct)
                            prev_state = bus.margin_state
                            bus.margin_state, bus.margin_ratio = state, ratio
                            if state != prev_state and state in {"WARN", "REDUCE", "LOW_AVAILABLE"}:
                                await notifier.emit(
                                    event_key="MARGIN_RISK",
                                    level="P0" if state in {"REDUCE", "LOW_AVAILABLE"} else "P1",
                                    title=f"保证金风险 {state}",
                                    message=(
                                        f"margin_ratio={ratio} state={state}；"
                                        + ("已禁止新开仓，请人工降低仓位/补充保证金" if state != "WARN" else "接近预警线")
                                    ),
                                    dedupe_key=f"margin:{state}",
                                )
                            # The account margin ratio only alerts / blocks opens. Reduce / flatten decisions are
                            # driven by the per-position liquidation distance in `_liq_loop` (docs §23.3.2).
                        except Exception:
                            pass
                    await session.commit()

                result = await reconciler.run(trigger="PERIODIC")
                bus.reconcile_ok = bool(result.get("ok"))
                async with SessionLocal() as session:
                    settings = await get_system_settings(session)
                    if bus.reconcile_ok and gate_client.status in {"VERIFIED", "MOCK"}:
                        settings.boot_stage = "READY"
                        bus.boot_stage = "READY"
                        bus.trading_ready = not settings.kill_switch
                    else:
                        bus.trading_ready = settings.execution_mode == "DRY_RUN"
                    await session.commit()
                bus.gate_status = gate_client.status
                # Don't claim "REST only" while the private feed is actually streaming: this line
                # used to overwrite `CONNECTED` on every pass, so the dashboard could never show a
                # healthy private WS (and nothing else re-set it).
                if bus.private_ws_status != "CONNECTED":
                    bus.private_ws_status = "REST_RECONCILE"
            except Exception as exc:  # noqa: BLE001
                # Fail closed *and* say so. This used to be a bare `except: trading_ready = False`:
                # on 2026-12-14 the loop spun for ~40 minutes (no reconcile, opens blocked, an
                # orphan position left unmanaged) and wrote nothing to the log.
                bus.trading_ready = False
                self._reconcile_errors = getattr(self, "_reconcile_errors", 0) + 1
                if self._reconcile_errors <= 3 or self._reconcile_errors % 10 == 0:
                    logging.getLogger(__name__).warning(
                        "periodic reconcile loop failed (consecutive=%s): %s",
                        self._reconcile_errors,
                        exc,
                        exc_info=self._reconcile_errors <= 3,
                    )
            else:
                self._reconcile_errors = 0
            await asyncio.sleep(5 if bus.private_ws_status == "DEGRADED" else interval)

    @staticmethod
    async def _drain_task(task: asyncio.Task) -> None:
        """Cancel a background task and wait for it to actually finish.

        A bare `task.cancel()` only *requests* cancellation; the task stays pending until the
        loop gets a chance to schedule it. Left in that state, it outlives `_handle_event` and
        upsets loop teardown (on Windows it can abort the process outright). Waiting here also
        means a late `UNPROTECTED_TIMEOUT` flatten can't race a freshly-created position.
        """
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001 - watchdog failures must never break order handling
            import logging

            logging.getLogger(__name__).exception("unprotected watchdog failed")

    async def _unprotected_watchdog(
        self,
        *,
        client_order_id: str,
        symbol: str,
        side: str,
        quantity: Decimal,
        timeout_ms: int,
    ) -> None:
        """If exchange protection is not confirmed within max_unprotected_ms → market flatten."""
        try:
            await asyncio.sleep(max(0.1, timeout_ms / 1000.0))
        except asyncio.CancelledError:
            return
        async with SessionLocal() as session:
            settings = await get_system_settings(session)
            pos = await session.scalar(
                select(Position).where(
                    Position.symbol == symbol,
                    Position.side == side,
                    Position.entry_order_id == client_order_id,
                    Position.status.in_(["OPEN", "OPENING"]),
                )
            )
            if pos is None:
                return
            if pos.protection_order_id:
                return
            await notifier.emit(
                event_key="UNPROTECTED_TIMEOUT",
                level="P0",
                title="无保护窗口超时",
                message=f"{symbol} {side} 保护单未在 {timeout_ms}ms 内确认，执行市价平仓",
                dedupe_key=f"unprot:{client_order_id}",
                payload={"client_order_id": client_order_id},
            )
            async with bus.close_intent_locks[pos.id]:
                await session.refresh(pos)
                if pos.status not in {"OPEN", "OPENING"}:
                    return
                await close_position_market(
                    session,
                    settings,
                    pos,
                    reason="UNPROTECTED_TIMEOUT",
                    channel="UNPROTECTED_TIMEOUT",
                    id_prefix="t-up",
                )
                await session.commit()

    async def _schedule_open_timeout(
        self,
        client_order_id: str,
        exchange_order_id: Optional[str],
        timeout_seconds: int,
    ) -> None:
        await asyncio.sleep(max(1, timeout_seconds))
        async with SessionLocal() as session:
            settings = await get_system_settings(session)
            order = await session.scalar(
                select(TradeOrder).where(TradeOrder.client_order_id == client_order_id)
            )
            if not order or order.status in {"FILLED", "CANCELED", "REJECTED"}:
                return
            try:
                cancel_res = await gate_client.cancel_order(
                    settings,
                    client_order_id,
                    exchange_order_id=exchange_order_id or order.exchange_order_id,
                )
                if cancel_res.get("ok"):
                    order.status = "CANCELED"
                    order.finished_at = utcnow()
                    await cancel_entry_protection(settings, order)
                else:
                    order.status = "UNKNOWN"
                    order.last_error_code = cancel_res.get("error_code")
                    order.last_error_message = cancel_res.get("message")
                await session.commit()
            except Exception as exc:  # noqa: BLE001
                order.status = "UNKNOWN"
                order.last_error_message = str(exc)
                await session.commit()

    async def enqueue_manual_run(self, strategy_id: int, run_id: str) -> None:
        async with SessionLocal() as session:
            st = await session.get(Strategy, strategy_id)
            if not st:
                return
            event = MarketEvent(
                event_id=uuid.uuid4().hex,
                event_type="MANUAL_TEST",
                symbol=st.symbol,
                market_type=st.market_type,
                timeframe=st.timeframe,
                strategy_id=st.id,
                strategy_version=st.version,
                exchange_event_time=time.time(),
                received_at=time.time(),
                snapshot={},
                source="MANUAL_TEST",
                run_id=run_id,
            )
            bus.push_event(event)

    async def _handle_event(self, event: MarketEvent) -> None:
        async with SessionLocal() as session:
            settings = await get_system_settings(session)
            if event.event_type == "STOP":
                await self._handle_fast_stop(session, settings, event)
                return

            st: Optional[Strategy] = None
            if event.strategy_id:
                st = await session.get(Strategy, event.strategy_id)
            if st is None:
                return

            run = None
            if event.run_id:
                run = await session.scalar(select(StrategyRun).where(StrategyRun.run_id == event.run_id))
                if run:
                    run.status = "RUNNING"
                    run.started_at = utcnow()

            from app.core.strategy_engine import evaluate_strategy

            signal = event.snapshot if event.snapshot.get("signal") else evaluate_strategy(
                st.strategy_type, st.params_json or {}, bus.get_klines(st.symbol, st.timeframe), st.market_type
            )
            direction = signal.get("signal", "NONE")
            indicators = signal.get("indicators") or {}
            stage: dict[str, Any] = {"signal": signal}

            if direction == "NONE" and event.event_type != "MANUAL_TEST":
                if run:
                    run.status = "SUCCEEDED"
                    run.stage_summary_json = stage
                    run.finished_at = utcnow()
                session.add(
                    AuditLog(
                        strategy_id=st.id,
                        symbol=st.symbol,
                        trigger_source=event.source,
                        signal_direction="NONE",
                        indicators_snapshot=indicators,
                        final_action="NO_SIGNAL",
                        run_id=event.run_id,
                    )
                )
                await session.commit()
                return

            if event.event_type != "MANUAL_TEST" and bus.resume_blocked(event.received_at):
                await self._reject_precheck(
                    session, st, run, event, direction, indicators, stage, RiskDecision(False, "RESUME_REQUIRED")
                )
                return

            # Opt-in reverse-signal exit (strategy param `exit_on_reverse_signal`, default False — matches backtest).
            # Closing is a protective/discretionary exit: goes through evaluate_close (kill switch only, never News).
            if (
                direction in {"LONG", "SHORT"}
                and event.event_type != "MANUAL_TEST"
                and bool((st.params_json or {}).get("exit_on_reverse_signal", False))
            ):
                opposite = (
                    await session.scalars(
                        select(Position).where(
                            Position.strategy_id == st.id,
                            Position.symbol == st.symbol,
                            Position.status == "OPEN",
                            Position.side != direction,
                        )
                    )
                ).all()
                if opposite:
                    closed_any = False
                    for opp in opposite:
                        decision = await risk_guard.evaluate_close(session, settings, symbol=opp.symbol)
                        if not decision.approved:
                            continue
                        async with bus.close_intent_locks[opp.id]:
                            await session.refresh(opp)
                            if opp.status != "OPEN":
                                continue
                            res = await close_position_market(
                                session,
                                settings,
                                opp,
                                reason="REVERSE_SIGNAL",
                                channel="SIGNAL_EXIT",
                                id_prefix="t-rv",
                            )
                            closed_any = closed_any or bool(res.get("ok"))
                            session.add(
                                AuditLog(
                                    strategy_id=st.id,
                                    symbol=st.symbol,
                                    trigger_source=event.source,
                                    signal_direction=direction,
                                    indicators_snapshot=indicators,
                                    risk_approved=bool(res.get("ok")),
                                    risk_reason="REVERSE_SIGNAL_EXIT",
                                    final_action="REVERSE_EXIT" if res.get("ok") else "RISK_REJECTED",
                                    run_id=event.run_id,
                                )
                            )
                    if run:
                        run.status = "SUCCEEDED"
                        run.stage_summary_json = {**stage, "reverse_exit": closed_any}
                        run.finished_at = utcnow()
                    await session.commit()
                    return  # do not flip into a new position on the same event

            if event.event_type != "MANUAL_TEST" and not settings.kill_switch and settings.execution_mode != "DRY_RUN":
                conflict, position_id = await self._entry_conflict(session, st.symbol)
                if position_id is not None:
                    await self._reject_occupied(session, st, run, event, direction, indicators, stage, position_id)
                    return
                if conflict:
                    await self._reject_precheck(
                        session, st, run, event, direction, indicators, stage, RiskDecision(False, conflict)
                    )
                    return

            # AI filter
            proceed, ai_approved, ai_result = await self._apply_ai_filter(
                session, settings, st, run, event, direction, indicators, stage
            )
            if not proceed:
                return

            # MANUAL_TEST never places real exchange orders
            place_orders = event.event_type != "MANUAL_TEST" and not settings.kill_switch
            if (
                place_orders
                and settings.execution_mode in {"TESTNET", "LIVE"}
                and settings.mock_market
            ):
                session.add(
                    AuditLog(
                        strategy_id=st.id,
                        symbol=st.symbol,
                        trigger_source=event.source,
                        signal_direction=direction,
                        indicators_snapshot=indicators,
                        risk_approved=False,
                        risk_reason="TRADE_REJECTED_MOCK_MARKET",
                        final_action="RISK_REJECTED",
                        run_id=event.run_id,
                    )
                )
                if run:
                    run.status = "SUCCEEDED"
                    run.stage_summary_json = {**stage, "risk": "TRADE_REJECTED_MOCK_MARKET"}
                    run.finished_at = utcnow()
                await session.commit()
                return

            if st.enable_ai_filter and not ai_approved:
                if ai_result and ai_result.error_code:
                    indicators = {**indicators, "ai_failure": {
                        "code": ai_result.error_code, "latency_ms": round(ai_result.latency_ms),
                    }}
                session.add(
                    AuditLog(
                        strategy_id=st.id,
                        symbol=st.symbol,
                        trigger_source=event.source,
                        signal_direction=direction,
                        indicators_snapshot=indicators,
                        ai_approved=False,
                        ai_confidence=getattr(ai_result.decision, "confidence", None) if ai_result else None,
                        ai_reasoning=getattr(ai_result.decision, "reasoning", None) if ai_result else None,
                        ai_source=ai_result.ai_source if ai_result else None,
                        ai_provider=ai_result.ai_provider if ai_result else None,
                        ai_model=ai_result.ai_model if ai_result else None,
                        ai_status=ai_result.ai_status if ai_result else "AI_UNAVAILABLE",
                        prompt_tokens=ai_result.prompt_tokens if ai_result else None,
                        completion_tokens=ai_result.completion_tokens if ai_result else None,
                        estimated_cost_usd=ai_result.estimated_cost_usd if ai_result else None,
                        risk_approved=False,
                        final_action="AI_REJECTED",
                        run_id=event.run_id,
                    )
                )
                if run:
                    run.status = "SUCCEEDED"
                    run.stage_summary_json = stage
                    run.finished_at = utcnow()
                await session.commit()
                return

            entry = Decimal(str(indicators.get("close") or bus.latest_prices.get(st.symbol) or 0))
            atr_v = float(indicators.get("atr") or 0)
            sl_mult = float((st.params_json or {}).get("sl_atr_mult", 1.5))
            tp_mult = float((st.params_json or {}).get("tp_atr_mult", 2.5))
            if ai_result and ai_result.decision:
                sl_mult = ai_result.decision.adjusted_sl_atr
                tp_mult = ai_result.decision.adjusted_tp_atr
            side = "LONG" if direction == "LONG" else "SHORT"
            if direction == "NONE":
                # manual test with no signal: still succeed analysis
                session.add(
                    AuditLog(
                        strategy_id=st.id,
                        symbol=st.symbol,
                        trigger_source=event.source,
                        signal_direction="NONE",
                        indicators_snapshot=indicators,
                        ai_approved=ai_approved,
                        ai_confidence=getattr(ai_result.decision, "confidence", None) if ai_result else None,
                        ai_reasoning=getattr(ai_result.decision, "reasoning", None) if ai_result else None,
                        ai_source=ai_result.ai_source if ai_result else "模拟",
                        ai_provider=ai_result.ai_provider if ai_result else settings.ai_provider,
                        ai_model=ai_result.ai_model if ai_result else settings.openai_model,
                        ai_status=ai_result.ai_status if ai_result else "MOCK",
                        final_action="NO_SIGNAL",
                        run_id=event.run_id,
                    )
                )
                if run:
                    run.status = "SUCCEEDED"
                    run.stage_summary_json = stage
                    run.finished_at = utcnow()
                await session.commit()
                return

            sl, tp = suggest_stops(side, float(entry), atr_v, sl_mult, tp_mult)
            stop_loss = Decimal(str(round(sl, 4)))
            take_profit = Decimal(str(round(tp, 4)))
            client_order_id = f"t-gat-{uuid.uuid4().hex[:18]}"

            meta = await gate_client.get_market_meta(st.symbol, settings=settings)
            # Align BEFORE anything stores or sends them: Gate rejects an off-tick trigger
            # (AUTO_INVALID_PARAM_TRIGGER_PRICE), and the local Position/hard stop must use exactly
            # the price the exchange was given. Away from the market: a LONG stop floors, a LONG
            # take-profit ceils (mirrored for SHORT).
            tick = Decimal(str(meta.get("price_tick") or "0"))
            stop_loss = align_trigger_price(stop_loss, tick, up=(side == "SHORT"))
            take_profit = align_trigger_price(take_profit, tick, up=(side == "LONG"))
            pos_mode = str(meta.get("position_mode") or "unknown")
            # Fail closed on ANY non-single account mode. The old check was `== "dual_plus"` against
            # a value `get_market_meta` hard-coded to "single", so it could never fire; on 2026-12-14
            # the LIVE account turned out to be hedge mode (`position_mode: "dual"`).
            if pos_mode != "single":
                session.add(
                    AuditLog(
                        strategy_id=st.id,
                        symbol=st.symbol,
                        trigger_source=event.source,
                        signal_direction=direction,
                        indicators_snapshot=indicators,
                        risk_approved=False,
                        risk_reason="POSITION_MODE_UNSUPPORTED",
                        final_action="RISK_REJECTED",
                        position_mode_snapshot=pos_mode,
                        run_id=event.run_id,
                    )
                )
                if run:
                    run.status = "SUCCEEDED"
                    run.stage_summary_json = {**stage, "risk": "POSITION_MODE_UNSUPPORTED"}
                    run.finished_at = utcnow()
                await session.commit()
                return

            funding_info = await gate_client.get_funding(settings, st.symbol)
            mark = bus.latest_marks.get(st.symbol) or bus.latest_prices.get(st.symbol) or entry
            risk = await risk_guard.evaluate_open(
                session,
                settings,
                symbol=st.symbol,
                side=side,
                entry_price=entry,
                stop_loss=stop_loss,
                client_order_id=client_order_id,
                market_type=st.market_type,
                position_mode=str(meta.get("position_mode", "single")),
                target_leverage=Decimal(st.target_leverage),
                risk_per_trade_pct=Decimal(st.risk_per_trade_pct),
                contract_multiplier=Decimal(str(meta.get("contract_multiplier", "1"))),
                qty_step=Decimal(str(meta.get("qty_step", "0.001"))),
                min_qty=Decimal(str(meta.get("min_qty", "0.001"))),
                mark_price=Decimal(str(mark)),
                funding_rate=Decimal(str(funding_info.get("funding_rate") or 0)),
                funding_next_apply=funding_info.get("funding_next_apply"),
                funding_fetched_at=funding_info.get("fetched_at"),
                strategy_id=st.id,
            )
            stage["risk"] = {"approved": risk.approved, "reason": risk.reason, "qty": str(risk.quantity)}

            if not risk.approved:
                if risk.reason == "EXPOSURE_EXCEEDED":
                    stage["risk"]["details"] = risk.details
                    indicators = {**indicators, "capacity_check": risk.details}
                if risk.reason == "STOP_INVALID":
                    stop_check = {
                        "entry_price": str(entry),
                        "stop_loss": str(stop_loss),
                        "price_tick": str(tick),
                        "sl_atr_mult": sl_mult,
                        "min_stop_distance_pct": str(settings.min_stop_distance_pct),
                        "max_stop_distance_pct": str(settings.max_stop_distance_pct),
                        **(risk.details or {}),
                    }
                    stage["risk"]["stop_check"] = stop_check
                    indicators = {**indicators, "stop_check": stop_check}
                session.add(
                    AuditLog(
                        strategy_id=st.id,
                        symbol=st.symbol,
                        trigger_source=event.source,
                        signal_direction=direction,
                        indicators_snapshot=indicators,
                        ai_approved=True if not st.enable_ai_filter else ai_approved,
                        ai_confidence=getattr(ai_result.decision, "confidence", None) if ai_result else None,
                        ai_reasoning=getattr(ai_result.decision, "reasoning", None) if ai_result else None,
                        ai_source=ai_result.ai_source if ai_result else None,
                        ai_provider=ai_result.ai_provider if ai_result else None,
                        ai_model=ai_result.ai_model if ai_result else None,
                        ai_status=ai_result.ai_status if ai_result else None,
                        prompt_tokens=ai_result.prompt_tokens if ai_result else None,
                        completion_tokens=ai_result.completion_tokens if ai_result else None,
                        estimated_cost_usd=ai_result.estimated_cost_usd if ai_result else None,
                        risk_approved=False,
                        risk_reason=risk.reason,
                        final_action="RISK_REJECTED",
                        position_mode_snapshot=str(meta.get("position_mode")),
                        run_id=event.run_id,
                    )
                )
                if run:
                    run.status = "SUCCEEDED"
                    run.stage_summary_json = stage
                    run.finished_at = utcnow()
                await session.commit()
                return

            if not place_orders:
                session.add(
                    AuditLog(
                        strategy_id=st.id,
                        symbol=st.symbol,
                        trigger_source=event.source,
                        signal_direction=direction,
                        indicators_snapshot=indicators,
                        ai_approved=True if not st.enable_ai_filter else ai_approved,
                        ai_confidence=getattr(ai_result.decision, "confidence", None) if ai_result else None,
                        ai_reasoning=getattr(ai_result.decision, "reasoning", None) if ai_result else None,
                        ai_source=ai_result.ai_source if ai_result else "模拟",
                        ai_provider=ai_result.ai_provider if ai_result else settings.ai_provider,
                        ai_model=ai_result.ai_model if ai_result else settings.openai_model,
                        ai_status=ai_result.ai_status if ai_result else "MOCK",
                        risk_approved=True,
                        risk_reason="OK_ANALYSIS_ONLY",
                        final_action="NO_SIGNAL",
                        run_id=event.run_id,
                    )
                )
                if run:
                    run.status = "SUCCEEDED"
                    run.stage_summary_json = stage
                    run.finished_at = utcnow()
                st.last_run_at = utcnow()
                await session.commit()
                return

            # set leverage then place
            # RiskGuard may have lowered the leverage so the liquidation price stays beyond the stop (docs §23.5)
            eff_leverage = risk.leverage or Decimal(st.target_leverage)
            if risk.leverage is not None and risk.leverage != Decimal(st.target_leverage):
                stage["leverage_lowered"] = {"from": str(st.target_leverage), "to": str(eff_leverage)}
            # Intent-first: persist before any exchange write
            intent = OrderIntent(
                client_order_id=client_order_id,
                strategy_id=st.id,
                symbol=st.symbol,
                side="BUY" if side == "LONG" else "SELL",
                order_type="LIMIT",
                quantity=risk.quantity,
                price=entry,
                reduce_only=False,
                status="PENDING",
                attempts=0,
            )
            session.add(intent)
            await session.flush()

            order = TradeOrder(
                client_order_id=client_order_id,
                strategy_id=st.id,
                symbol=st.symbol,
                side="BUY" if side == "LONG" else "SELL",
                exec_channel="GATE_API",
                quantity=risk.quantity,
                requested_quantity=risk.quantity,
                price=entry,
                stop_loss=stop_loss,
                take_profit=take_profit,
                execution_mode=settings.execution_mode,
                status="SUBMITTING",
                order_type="LIMIT",
                time_in_force="GTC",
                run_id=event.run_id,
                submitted_at=utcnow(),
            )
            session.add(order)
            await session.commit()
            await session.refresh(order)

            await self._execute_entry(
                _EntryDraft(
                    session=session,
                    settings=settings,
                    event=event,
                    strategy=st,
                    run=run,
                    stage=stage,
                    direction=direction,
                    indicators=indicators,
                    ai_approved=ai_approved,
                    ai_result=ai_result,
                    meta=meta,
                    risk=risk,
                    order=order,
                    intent=intent,
                    side=side,
                    entry=entry,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                    client_order_id=client_order_id,
                    eff_leverage=eff_leverage,
                )
            )
    async def _reject_occupied(self, session, st, run, event, direction, indicators, stage, position_id):
        decision = RiskDecision(False, "SYMBOL_OCCUPIED")
        bar_ts = event.snapshot.get("bar_ts")
        if event.event_type != "SIGNAL" or event.source != "STRATEGY_SIGNAL" or event.run_id or bar_ts is None:
            await self._reject_precheck(session, st, run, event, direction, indicators, stage, decision)
            return

        key = (st.id, direction)
        received_ms = int(event.received_at * 1000)
        group = {
            "bar_ts": bar_ts, "timeframe": event.timeframe, "strategy_version": event.strategy_version,
            "position_id": position_id, "symbol": st.symbol,
        }
        previous = bus.occupied_audits.get(key)
        if previous and previous[0] == group:
            snapshot = AuditLog.indicators_snapshot
            updated = await session.scalar(
                update(AuditLog).where(
                    AuditLog.id == previous[1], AuditLog.strategy_id == st.id, AuditLog.symbol == st.symbol,
                    AuditLog.signal_direction == direction, AuditLog.risk_reason == decision.reason,
                ).values(indicators_snapshot=func.json_set(
                    snapshot, "$.repeat_count", func.json_extract(snapshot, "$.repeat_count") + 1,
                    "$.last_received_ms", received_ms,
                )).returning(AuditLog.id)
            )
            if updated is not None:
                await session.commit()
                return

        first = {**indicators, "occupancy": group, "repeat_count": 0, "last_received_ms": received_ms}
        audit = await self._reject_precheck(session, st, run, event, direction, first, stage, decision)
        bus.occupied_audits[key] = (group, audit.id)

    async def _reject_precheck(self, session, st, run, event, direction, indicators, stage, decision: RiskDecision):
        audit = AuditLog(
            strategy_id=st.id, symbol=st.symbol, trigger_source=event.source, signal_direction=direction,
            indicators_snapshot={**indicators, "capacity_check": decision.details}, ai_status="SKIPPED_PRECHECK",
            risk_approved=False, risk_reason=decision.reason, final_action="RISK_REJECTED", run_id=event.run_id,
        )
        session.add(audit)
        if run:
            run.status = "SUCCEEDED"
            run.stage_summary_json = {**stage, "risk": {
                "approved": False, "reason": decision.reason, "details": decision.details, "precheck": True,
            }}
            run.finished_at = utcnow()
        await session.commit()
        return audit

    async def _apply_ai_filter(
        self, session, settings, st, run, event, direction, indicators, stage
    ) -> tuple[bool, bool, Any]:
        """Run the AI gate for an entry signal.

        Returns `(proceed, ai_approved, ai_result)`. `proceed is False` means the event is
        already fully handled (budget exhausted / throttled / concurrency cap) and the caller
        must return without placing an order.
        """
        # AI filter
        ai_approved = True
        ai_result = None
        allow_mock = settings.execution_mode == "DRY_RUN"
        if st.enable_ai_filter:
            if not self._ai_budget_ok(settings):
                bus.ai_budget_exhausted = True
                session.add(
                    AuditLog(
                        strategy_id=st.id,
                        symbol=st.symbol,
                        trigger_source=event.source,
                        signal_direction=direction,
                        indicators_snapshot=indicators,
                        ai_approved=False,
                        ai_status="AI_BUDGET_EXHAUSTED",
                        final_action="AI_REJECTED",
                        run_id=event.run_id,
                    )
                )
                if run:
                    run.status = "SUCCEEDED"
                    run.stage_summary_json = {**stage, "ai": "BUDGET_EXHAUSTED"}
                    run.finished_at = utcnow()
                await session.commit()
                return False, ai_approved, ai_result

            now = time.time()
            last = self._ai_last_by_symbol.get(st.symbol, 0)
            min_iv = max(settings.ai_min_interval_seconds, st.ai_min_interval_seconds or 0)
            if now - last < min_iv and event.event_type != "MANUAL_TEST":
                if run:
                    run.status = "SUCCEEDED"
                    run.stage_summary_json = {**stage, "ai": "THROTTLED"}
                    run.finished_at = utcnow()
                    await session.commit()
                return False, ai_approved, ai_result
            if self._ai_inflight >= settings.ai_max_concurrency:
                return False, ai_approved, ai_result

            self._ai_inflight += 1
            try:
                held = list((await session.scalars(
                    select(Position).where(Position.status.in_(["OPEN", "OPENING"]))
                )).all())
                if event.event_type != "MANUAL_TEST" and not settings.kill_switch:
                    meta = await gate_client.get_market_meta(st.symbol, settings=settings)
                    blocked = await risk_guard.precheck_capacity(
                        session, settings, positions=held, symbol=st.symbol, meta=meta,
                        entry=Decimal(str(indicators.get("close") or bus.latest_prices.get(st.symbol) or 0)),
                        target_leverage=Decimal(st.target_leverage),
                    )
                    if blocked:
                        self._ai_last_by_symbol[st.symbol] = time.time()
                        await self._reject_precheck(session, st, run, event, direction, indicators, stage, blocked)
                        return False, False, None
                funding = await gate_client.get_funding(settings, st.symbol)
                positions = [
                    {
                        "symbol": p.symbol,
                        "side": p.side,
                        "qty": str(p.quantity),
                    }
                    for p in held
                ]
                ai_result = await openai_agent.judge(
                    settings,
                    indicators=indicators,
                    positions_overview=positions,
                    funding=funding,
                    custom_prompt=st.custom_prompt,
                    allow_mock=allow_mock,
                    # Without this the model judged "overbought, do not chase" — the exact opposite
                    # of what an RSI_REVERSAL SHORT is for.
                    signal_context={
                        "symbol": st.symbol,
                        "timeframe": st.timeframe,
                        "strategy_type": st.strategy_type,
                        "signal": direction,
                        "signal_reason": (event.snapshot or {}).get("reason"),
                    },
                )
                self._ai_last_by_symbol[st.symbol] = time.time()
                self._consume_ai_budget(settings, ai_result)
            finally:
                self._ai_inflight -= 1

            stage["ai"] = {
                "status": ai_result.ai_status,
                "error_code": ai_result.error_code,
                "latency_ms": round(ai_result.latency_ms),
                "source": ai_result.ai_source,
                "provider": ai_result.ai_provider,
                "model": ai_result.ai_model,
            }
            if ai_result.decision is None:
                ai_approved = False
            else:
                ai_approved = bool(ai_result.decision.approve)

        return True, ai_approved, ai_result

    async def _entry_conflict(self, session, symbol: str, own_id: str = "") -> tuple[str | None, int | None]:
        position_id = await session.scalar(select(Position.id).where(
            Position.symbol == symbol, Position.status != "CLOSED",
        ).limit(1))
        if position_id is not None:
            return "SYMBOL_OCCUPIED", position_id
        if await session.scalar(select(OrderIntent.id).where(
            OrderIntent.symbol == symbol, OrderIntent.client_order_id != own_id,
            OrderIntent.status.notin_(["FILLED", "FAILED", "CANCELED"]),
        ).limit(1)) is not None:
            return "SYMBOL_PENDING", None
        if await session.scalar(select(TradeOrder.id).where(
            TradeOrder.symbol == symbol, TradeOrder.client_order_id != own_id,
            TradeOrder.exec_channel == "GATE_API",
            TradeOrder.status.notin_(["FILLED", "FAILED", "CANCELED", "REJECTED", "EXPIRED"]),
        ).limit(1)) is not None:
            return "SYMBOL_PENDING", None
        return None, None

    async def _exchange_conflict(self, settings, symbol: str) -> str | None:
        try:
            if await gate_client.list_open_orders(settings, symbol=symbol):
                return "SYMBOL_PENDING"
            if await gate_client.list_open_conditionals(settings, symbol):
                return "RESIDUAL_PROTECTION_ORDER"
            if any(row["symbol"] == symbol for row in await gate_client.get_positions(settings)):
                return "SYMBOL_OCCUPIED"
        except Exception:
            return "OWNERSHIP_UNVERIFIED"
        return None

    async def _execute_entry(self, d: _EntryDraft) -> None:
        """Keep exchange snapshots out of the gap between a fill and its protection commit."""
        async with bus.entry_reconcile_lock:
            profile = d.settings.risk_profile
            fields = ["execution_mode", "mock_market", "kill_switch", "risk_profile", "account_equity_usdt", "max_leverage"]
            await d.session.refresh(d.settings, fields)
            reason = None
            if d.settings.kill_switch:
                reason = "KILL_SWITCH"
            elif bus.resume_blocked(d.event.received_at):
                reason = "RESUME_REQUIRED"
            elif d.settings.execution_mode != d.order.execution_mode:
                reason = "EXECUTION_MODE_CHANGED"
            elif profile != d.settings.risk_profile or d.eff_leverage > d.settings.max_leverage:
                reason = "RISK_PROFILE_CHANGED"
            elif d.settings.execution_mode != "DRY_RUN":
                if d.settings.mock_market:
                    reason = "TRADE_REJECTED_MOCK_MARKET"
                elif not bus.reconcile_ok:
                    reason = "RECONCILE_REQUIRED"
            if not reason and profile != "CUSTOM":
                required = abs(d.entry - d.stop_loss) * d.risk.quantity * Decimal(str(d.meta.get("contract_multiplier", 1)))
                if required <= 0 or required > await entry_budget(d.session, d.settings, required, d.client_order_id):
                    reason = "PORTFOLIO_RISK"
            if not reason and d.settings.execution_mode != "DRY_RUN":
                reason, _ = await self._entry_conflict(d.session, d.strategy.symbol, d.client_order_id)
            if not reason and d.settings.execution_mode != "DRY_RUN":
                reason = await self._exchange_conflict(d.settings, d.strategy.symbol)
            if not reason:
                try:
                    leverage = await gate_client.set_leverage(d.settings, d.strategy.symbol, d.eff_leverage)
                except Exception:
                    leverage = {}
                if not leverage.get("ok"):
                    reason = "LEVERAGE_SET_FAILED"
            if not reason:
                await d.session.refresh(d.settings, fields)
                if d.settings.kill_switch:
                    reason = "KILL_SWITCH"
                elif d.settings.execution_mode != d.order.execution_mode:
                    reason = "EXECUTION_MODE_CHANGED"
                elif profile != d.settings.risk_profile or d.eff_leverage > d.settings.max_leverage:
                    reason = "RISK_PROFILE_CHANGED"
                elif bus.resume_blocked(d.event.received_at):
                    reason = "RESUME_REQUIRED"
                elif d.settings.execution_mode != "DRY_RUN" and (not bus.reconcile_ok or d.settings.mock_market):
                    reason = "RECONCILE_REQUIRED"
                elif bus.open_blocked_stale_market:
                    reason = "MARKET_STALE"
                elif profile != "CUSTOM" and required > await entry_budget(d.session, d.settings, required, d.client_order_id):
                    reason = "PORTFOLIO_RISK"
            if reason:
                d.intent.status = "FAILED"
                d.intent.last_error = reason
                d.order.status = "REJECTED"
                d.order.last_error_code = reason
                d.order.finished_at = utcnow()
                d.session.add(AuditLog(
                    strategy_id=d.strategy.id, symbol=d.strategy.symbol, trigger_source=d.event.source,
                    signal_direction=d.direction, risk_approved=False, risk_reason=reason,
                    final_action="RISK_REJECTED", run_id=d.event.run_id,
                ))
                await d.session.commit()
                return
            d.intent.status = "SENT"
            d.intent.attempts = 1
            await d.session.commit()
            result, watchdog = await self._submit_entry(d)
            async with bus.fill_ingest_lock:
                await self._settle_entry(d, result, watchdog)
        if d.order.status == "FILLED":
            await reconciler.run(trigger="EVENT", symbol=d.strategy.symbol)

    async def _submit_entry(self, d: _EntryDraft) -> tuple[dict[str, Any], asyncio.Task]:
        settings = d.settings
        st = d.strategy
        risk = d.risk
        order = d.order
        side = d.side
        entry = d.entry
        stop_loss = d.stop_loss
        take_profit = d.take_profit
        client_order_id = d.client_order_id

        # Register a local stop BEFORE exchange protection confirms, so a fill is never
        # unprotected. It uses the planned stop price: `max_slippage_pct` only feeds
        # `_check_close_slippage` on the closing path, not the entry stop.
        bus.hard_stops[hash(client_order_id) & 0x7FFFFFFF] = HardStop(
            position_id=hash(client_order_id) & 0x7FFFFFFF,
            symbol=st.symbol,
            side=side,
            stop_price=stop_loss,
            price_type=st.stop_trigger_price_type,
            quantity=risk.quantity,
            version=1,
            take_profit=take_profit,
        )
        max_unprot_ms = int(getattr(settings, "max_unprotected_ms", None) or 3000)
        unprot_task = asyncio.create_task(
            self._unprotected_watchdog(
                client_order_id=client_order_id,
                symbol=st.symbol,
                side=side,
                quantity=risk.quantity,
                timeout_ms=max_unprot_ms,
            )
        )

        result = await gate_client.place_order(
            settings,
            symbol=st.symbol,
            side=order.side,
            quantity=risk.quantity,
            price=entry,
            client_order_id=client_order_id,
            order_type="LIMIT",
            time_in_force="GTC",
            stop_loss=stop_loss,
            take_profit=take_profit,
            stop_price_type=st.stop_trigger_price_type,
            protection_expiration=st.protection_expiration_seconds,
            reduce_only=False,
        )
        return result, unprot_task

    async def _settle_entry(self, d: _EntryDraft, result: dict[str, Any], unprot_task: asyncio.Task) -> None:
        session = d.session
        settings = d.settings
        event = d.event
        st = d.strategy
        run = d.run
        stage = d.stage
        direction = d.direction
        indicators = d.indicators
        ai_approved = d.ai_approved
        ai_result = d.ai_result
        meta = d.meta
        risk = d.risk
        order = d.order
        intent = d.intent
        side = d.side
        entry = d.entry
        stop_loss = d.stop_loss
        take_profit = d.take_profit
        client_order_id = d.client_order_id
        eff_leverage = d.eff_leverage
        protection_ids = result.get("protection_ids") or []
        stop_order_id = result.get("stop_order_id") or (str(protection_ids[0]) if protection_ids else None)
        tp_order_id = result.get("tp_order_id")
        if result.get("tp_error"):
            await notifier.emit(
                event_key="TP_ORDER_FAILED",
                level="P1",
                title="止盈条件单下单失败",
                message=f"{st.symbol} 止盈条件单未挂上（{result.get('tp_error')}），将仅由本地止盈监控执行",
                dedupe_key=f"tpfail:{client_order_id}",
            )
        await session.refresh(order)
        await session.refresh(intent)
        if result.get("ok") and result.get("status") in {"FILLED", "ACKNOWLEDGED"}:
            order.exchange_order_id = result.get("exchange_order_id")
            order.acknowledged_at = utcnow()
            # persist conditional-order ids so the Reconciler can adopt the position if the
            # entry fills later (G-05) without losing track of the exchange-side SL/TP.
            order.protection_json = {
                "stop_order_id": stop_order_id,
                "tp_order_id": tp_order_id,
                "contract_multiplier": str(meta.get("contract_multiplier", "1")),
                "stop_price_type": st.stop_trigger_price_type,
                "tp_price_type": st.take_profit_trigger_price_type,
                "leverage": str(eff_leverage),
            }
            if intent:
                intent.status = "ACKED"
                intent.exchange_order_id = order.exchange_order_id
            if order.status == "FILLED" or result.get("status") == "FILLED" or settings.execution_mode == "DRY_RUN":
                if order.status != "FILLED" or not order.filled_quantity or not order.average_fill_price:
                    order.filled_quantity = Decimal(str(result.get("filled_quantity", risk.quantity)))
                    order.average_fill_price = Decimal(str(result.get("average_fill_price", entry)))
                order.status = "FILLED"
                order.finished_at = order.finished_at or utcnow()
                if intent:
                    intent.status = "FILLED"
                if settings.execution_mode == "DRY_RUN":
                    session.add(TradeFill(
                        exchange_fill_id=f"fill-{uuid.uuid4().hex[:16]}",
                        order_id=order.id,
                        quantity=order.filled_quantity,
                        price=order.average_fill_price or entry,
                        fee_amount=Decimal(str(result.get("fee_amount", "0"))),
                        fee_currency=result.get("fee_currency"),
                        filled_at=utcnow(),
                        raw_event_summary={"mode": settings.execution_mode},
                    ))
                prot_id = None
                if stop_order_id:
                    prot_id = stop_order_id
                    await self._drain_task(unprot_task)
                elif settings.execution_mode == "DRY_RUN":
                    prot_id = f"prot-{uuid.uuid4().hex[:10]}"
                    await self._drain_task(unprot_task)
                pos = Position(
                    strategy_id=st.id,
                    symbol=st.symbol,
                    market_type=st.market_type,
                    side=side,
                    quantity=order.filled_quantity,
                    entry_price=order.average_fill_price or entry,
                    stop_loss_price=stop_loss,
                    take_profit_price=take_profit,
                    position_mode=str(meta.get("position_mode", "single")),
                    # orders are opened with `set_leverage` (leverage only) => ISOLATED on Gate
                    pos_margin_mode="isolated",
                    leverage=eff_leverage,
                    execution_mode=settings.execution_mode,
                    status="OPEN",
                    stop_trigger_price_type=st.stop_trigger_price_type,
                    take_profit_trigger_price_type=st.take_profit_trigger_price_type,
                    protection_expiration=st.protection_expiration_seconds,
                    protection_order_id=prot_id,
                    take_profit_order_id=tp_order_id,
                    entry_order_id=client_order_id,
                    contract_multiplier=Decimal(str(meta.get("contract_multiplier", "1"))),
                    stop_version=1,
                )
                session.add(pos)
                await session.flush()
                # Replace provisional hard stop with real position id
                bus.hard_stops.pop(hash(client_order_id) & 0x7FFFFFFF, None)
                bus.hard_stops[pos.id] = HardStop(
                    position_id=pos.id,
                    symbol=pos.symbol,
                    side=pos.side,
                    stop_price=stop_loss,
                    price_type=st.stop_trigger_price_type,
                    quantity=pos.quantity,
                    version=1,
                    take_profit=take_profit,
                )
                session.add(
                    PositionStop(
                        position_id=pos.id,
                        symbol=pos.symbol,
                        side=pos.side,
                        stop_price=stop_loss,
                        qty=pos.quantity,
                        version=1,
                        protection_order_id=prot_id,
                        price_type=st.stop_trigger_price_type,
                        status="ACTIVE",
                    )
                )
                final_action = "ORDER_PLACED"
            else:
                if order.status == "SUBMITTING":
                    order.status = "ACKNOWLEDGED"
                final_action = "ORDER_PLACED"
                asyncio.create_task(
                    self._schedule_open_timeout(
                        client_order_id,
                        result.get("exchange_order_id"),
                        int(settings.open_limit_timeout_seconds or 15),
                    )
                )
        else:
            order.status = result.get("status", "UNKNOWN")
            order.last_error_code = result.get("error_code")
            order.last_error_message = result.get("message")
            if intent:
                intent.status = "FAILED" if order.status == "REJECTED" else "UNKNOWN"
                intent.last_error = order.last_error_message
            await self._drain_task(unprot_task)
            bus.hard_stops.pop(hash(client_order_id) & 0x7FFFFFFF, None)
            final_action = "RISK_REJECTED"

        session.add(
            AuditLog(
                strategy_id=st.id,
                symbol=st.symbol,
                trigger_source=event.source,
                signal_direction=direction,
                indicators_snapshot=indicators,
                ai_approved=True if not st.enable_ai_filter else ai_approved,
                ai_confidence=getattr(ai_result.decision, "confidence", None) if ai_result else None,
                ai_reasoning=getattr(ai_result.decision, "reasoning", None) if ai_result else None,
                ai_source=ai_result.ai_source if ai_result else "模拟",
                ai_provider=ai_result.ai_provider if ai_result else settings.ai_provider,
                ai_model=ai_result.ai_model if ai_result else settings.openai_model,
                ai_status=ai_result.ai_status if ai_result else "MOCK",
                prompt_tokens=ai_result.prompt_tokens if ai_result else None,
                completion_tokens=ai_result.completion_tokens if ai_result else None,
                estimated_cost_usd=ai_result.estimated_cost_usd if ai_result else None,
                risk_approved=True,
                risk_reason=risk.reason,
                final_action=final_action,
                position_mode_snapshot=str(meta.get("position_mode")),
                run_id=event.run_id,
            )
        )
        st.last_run_at = utcnow()
        if run:
            run.status = "SUCCEEDED"
            run.stage_summary_json = stage
            run.finished_at = utcnow()
        await session.commit()


    async def _handle_fast_stop(self, session, settings, event: MarketEvent) -> None:
        position_id = (event.snapshot or {}).get("position_id")
        if not position_id:
            return
        async with bus.close_intent_locks[int(position_id)]:
            pos = await session.get(Position, int(position_id))
            if not pos or pos.status not in {"OPEN", "OPENING"}:
                return
            snap = event.snapshot or {}
            if event.symbol != pos.symbol or (snap.get("version") is not None and snap["version"] != pos.stop_version):
                return
            if await session.scalar(select(Position.id).where(
                Position.symbol == pos.symbol, Position.id != pos.id, Position.status != "CLOSED",
            ).limit(1)) is not None:
                bus.reconcile_ok = False
                return
            is_tp = str(snap.get("reason") or "STOP_LOSS").upper() == "TAKE_PROFIT"
            hint = snap.get("mark")
            res = await close_position_market(
                session,
                settings,
                pos,
                reason="TAKE_PROFIT_LOCAL" if is_tp else "STOP_LOSS_LOCAL",
                channel="LOCAL_TP" if is_tp else "LOCAL_STOP",
                exit_hint=Decimal(str(hint)) if hint else None,
                id_prefix="t-ftp" if is_tp else "t-fst",
            )
            session.add(
                AuditLog(
                    strategy_id=pos.strategy_id,
                    symbol=pos.symbol,
                    trigger_source="LOCAL_TP" if is_tp else "LOCAL_STOP",
                    signal_direction=pos.side,
                    final_action="LOCAL_TP_TRIGGERED" if is_tp else "LOCAL_STOP_TRIGGERED",
                    risk_approved=True,
                    risk_reason=("LOCAL_TP" if is_tp else "LOCAL_STOP")
                    + (f" pnl={res.get('pnl')}" if res.get("ok") else " CLOSE_FAILED"),
                )
            )
            await session.commit()

    def _ai_budget_ok(self, settings) -> bool:
        day = utcnow().strftime("%Y-%m-%d")
        if settings.ai_budget_day != day:
            settings.ai_budget_day = day
            settings.ai_calls_used_today = 0
            settings.ai_tokens_used_today = 0
            settings.ai_cost_used_today_usd = Decimal("0")
            bus.ai_budget_exhausted = False
        if settings.ai_calls_used_today >= settings.ai_daily_call_limit:
            return False
        if settings.ai_tokens_used_today >= settings.ai_daily_token_limit:
            return False
        if Decimal(settings.ai_cost_used_today_usd) >= Decimal(settings.ai_daily_cost_limit_usd):
            return False
        return True

    def _consume_ai_budget(self, settings, ai_result) -> None:
        settings.ai_calls_used_today = int(settings.ai_calls_used_today or 0) + 1
        settings.ai_tokens_used_today = int(settings.ai_tokens_used_today or 0) + int(
            (ai_result.prompt_tokens or 0) + (ai_result.completion_tokens or 0)
        )
        settings.ai_cost_used_today_usd = Decimal(settings.ai_cost_used_today_usd or 0) + Decimal(
            ai_result.estimated_cost_usd or 0
        )


trading_orchestrator = TradingOrchestrator()
