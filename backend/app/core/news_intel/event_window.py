from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import utcnow
from app.core.gate_client import gate_client
from app.core.news_intel.constraint_merge import merge_constraints, slice_from_rules
from app.core.news_intel.defaults import SEVERITY_RANK
from app.core.news_intel.order_classify import classify_order_class
from app.core.news_intel.position_actions import (
    _latest_atr,
    local_stop_takeover,
    reduce_open_positions,
    tighten_stops,
)
from app.core.news_intel.taxonomy import resolve_scope
from app.core.news_intel.window_merge import plan_merges
from app.core.notifier import notifier
from app.core.position_closer import cancel_entry_protection
from app.core.shared_bus import bus
from app.models import (
    AuditLog,
    NiCalendarEvent,
    NiConstraintSnapshot,
    NiOrderClass,
    NiWindowState,
    OrderIntent,
    PositionStop,
    SystemSetting,
    TradeOrder,
)

logger = logging.getLogger(__name__)


def compute_window_bounds(evt: NiCalendarEvent, cfg: dict[str, Any]) -> tuple[datetime, datetime]:
    before = int(cfg.get("a_window_before_min") or 30)
    after = int(cfg.get("a_window_after_min") or 60)
    if evt.category == "FED" and evt.decision_at:
        start = evt.decision_at - timedelta(minutes=before)
        end_anchor = evt.press_at or evt.decision_at
        end = end_anchor + timedelta(minutes=after)
        return start, end
    start = evt.scheduled_at - timedelta(minutes=before)
    end = evt.scheduled_at + timedelta(minutes=after)
    return start, end


RELEASE_REENTER_GUARD_SEC = 30  # v1.0.8 §6.1: a released window must not re-enter within 30s
TAKEOVER_TTL_SEC = 7200  # UNKNOWN-order takeover registry expiry


class EventWindowManager:
    def __init__(self) -> None:
        self._entered: set[str] = set()
        self._pre_alerted: set[str] = set()
        self._baseline_atr: dict[str, dict[str, float]] = {}  # window_id -> {symbol: atr}
        self._released: dict[str, float] = {}  # window_id -> time.time() at release

    async def sync_from_calendar(
        self,
        session: AsyncSession,
        cfg: dict[str, Any],
        whitelist: list[str],
        now: datetime,
    ) -> None:
        horizon = now + timedelta(days=14)
        events = (
            await session.scalars(
                select(NiCalendarEvent).where(
                    NiCalendarEvent.disabled.is_(False),
                    NiCalendarEvent.reference_only.is_(False),
                    NiCalendarEvent.scheduled_at >= now - timedelta(days=1),
                    NiCalendarEvent.scheduled_at <= horizon,
                )
            )
        ).all()
        for evt in events:
            if SEVERITY_RANK.get(evt.severity, 0) < SEVERITY_RANK.get(
                str(cfg.get("block_entries_min_severity") or "A"), 3
            ) and evt.severity != "B":
                # Still schedule A; B windows tracked for leverage-only
                if evt.severity not in {"A", "B"}:
                    continue
            start, end = compute_window_bounds(evt, cfg)
            if end < now:
                continue
            wid = f"cal-{evt.source}-{evt.external_id}"
            row = await session.scalar(select(NiWindowState).where(NiWindowState.window_id == wid))
            symbols = resolve_scope(evt.scope, evt.symbols_json, whitelist)
            if row is None:
                session.add(
                    NiWindowState(
                        window_id=wid,
                        state="SCHEDULED",
                        scope=evt.scope or "ALL",
                        symbols_json=symbols,
                        severity=evt.severity,
                        title=evt.title,
                        event_ids_json=[evt.id] if evt.id else [],
                        start_at=start,
                        end_at=end,
                    )
                )
            else:
                # Time change detection
                if row.start_at != start or row.end_at != end:
                    row.start_at = start
                    row.end_at = end
                    row.version = int(row.version or 1) + 1
                    await session.commit()
                    await notifier.emit(
                        event_key="news_intel.calendar_revised",
                        level="P1",
                        title="事件时间已修订",
                        message=f"{evt.title}: window recalculated",
                        dedupe_key=f"ni-rev-{wid}-{row.version}",
                    )
                row.symbols_json = symbols
                row.severity = evt.severity
                row.title = evt.title
        await session.commit()

    async def apply_merges(
        self,
        session: AsyncSession,
        cfg: dict[str, Any],
        now: datetime,
    ) -> int:
        gap_min = int(cfg.get("merge_gap_min") or 15)
        if gap_min <= 0:
            return 0
        rows = (
            await session.scalars(
                select(NiWindowState).where(
                    NiWindowState.state.notin_(["CLOSED", "COOLDOWN"]),
                    NiWindowState.end_at >= now - timedelta(hours=1),
                )
            )
        ).all()
        # COOLDOWN is flash-news only — never merge into calendar windows
        ops = plan_merges(list(rows), merge_gap_min=gap_min, now=now)
        if not ops:
            return 0
        by_id = {r.window_id: r for r in rows}
        merged_n = 0
        for op in ops:
            survivor = by_id.get(op["survivor_id"])
            if not survivor:
                continue
            survivor.start_at = op["start_at"]
            survivor.end_at = op["end_at"]
            survivor.severity = op["severity"]
            survivor.scope = op["scope"]
            survivor.symbols_json = op["symbols"]
            survivor.title = op["title"]
            survivor.merged_from_json = op["merged_from"]
            survivor.event_ids_json = op["event_ids"]
            survivor.version = int(survivor.version or 1) + 1
            for aid in op["absorbed_ids"]:
                abs_row = by_id.get(aid)
                if not abs_row:
                    continue
                abs_row.state = "CLOSED"
                abs_row.exited_at = now
                abs_row.merged_from_json = [op["survivor_id"]]
                self._entered.discard(aid)
                merged_n += 1
            await session.commit()
            await notifier.emit(
                event_key="window.merged",
                level="P1",
                title="事件窗已合并",
                message=f"{op['survivor_id']} <- {', '.join(op['absorbed_ids'])}",
                dedupe_key=f"ni-merge-{op['survivor_id']}-{survivor.version}",
                payload={
                    "survivor_id": op["survivor_id"],
                    "absorbed_ids": op["absorbed_ids"],
                    "severity": op["severity"],
                    "start_at": op["start_at"].isoformat() if hasattr(op["start_at"], "isoformat") else str(op["start_at"]),
                    "end_at": op["end_at"].isoformat() if hasattr(op["end_at"], "isoformat") else str(op["end_at"]),
                    "merged_from": op["merged_from"],
                },
            )
        return merged_n

    async def tick(
        self,
        session: AsyncSession,
        settings: SystemSetting,
        cfg: dict[str, Any],
        now: datetime,
    ) -> None:
        whitelist = list(settings.allowed_symbols_json or [])
        await self.sync_from_calendar(session, cfg, whitelist, now)
        await self.apply_merges(session, cfg, now)

        rows = (
            await session.scalars(
                select(NiWindowState).where(
                    NiWindowState.state.notin_(["CLOSED"]),
                    NiWindowState.end_at >= now - timedelta(hours=1),
                )
            )
        ).all()

        active: list[NiWindowState] = []
        for row in rows:
            # pre-alerts (calendar windows only)
            if row.state != "COOLDOWN" and not str(row.window_id).startswith("cd-"):
                for mins in cfg.get("pre_alerts_min") or [30, 15, 5]:
                    key = f"{row.window_id}:{mins}"
                    alert_at = row.start_at - timedelta(minutes=int(mins))
                    if key not in self._pre_alerted and alert_at <= now < row.start_at:
                        self._pre_alerted.add(key)
                        await session.commit()
                        await notifier.emit(
                            event_key="calendar.pre_alert",
                            level="P1",
                            title=f"事件提前 {mins} 分钟",
                            message=f"{row.title or row.window_id} 将于 {row.start_at.isoformat()} 进窗",
                            dedupe_key=key,
                        )

            if row.start_at <= now < row.end_at:
                if row.state == "COOLDOWN":
                    if row.window_id not in self._entered:
                        await self._enter_cooldown(session, settings, cfg, row, whitelist, now)
                    active.append(row)
                elif row.state != "IN_WINDOW" or row.window_id not in self._entered:
                    await self._enter(session, settings, cfg, row, whitelist, now)
                    active.append(row)
                else:
                    active.append(row)
            elif now >= row.end_at and row.state != "CLOSED":
                if row.state == "COOLDOWN":
                    await self._exit(session, cfg, row, now)
                else:
                    still_open = await self._try_exit(session, cfg, row, whitelist, now)
                    if still_open:
                        active.append(row)

        # Merge ALL active slices (phase is display-only; risk uses merged constraints)
        if active:
            symbols: list[str] = []
            for r in active:
                for s in r.symbols_json or whitelist:
                    if s not in symbols:
                        symbols.append(s)
            await self._publish_merged(session, cfg, active, symbols, now)
        elif bus.news_intel.get("recovery_fail_closed"):
            # keep lock
            pass
        else:
            if bus.news_intel.get("phase") in {"IN_WINDOW", "COOLDOWN", "ALERT ONLY"}:
                self._clear_window_constraints(cfg)

        if cfg.get("enforce_risk", True):
            await self._apply_pending_takeovers(session)
        await self._refresh_lease(cfg, now)
        await session.commit()

    async def _enter(
        self,
        session: AsyncSession,
        settings: SystemSetting,
        cfg: dict[str, Any],
        row: NiWindowState,
        whitelist: list[str],
        now: datetime,
    ) -> None:
        if self._in_release_guard(row.window_id):
            logger.info("window %s released <%ss ago: re-entry suppressed", row.window_id, RELEASE_REENTER_GUARD_SEC)
            return
        row.state = "IN_WINDOW"
        row.entered_at = row.entered_at or now
        symbols = resolve_scope(row.scope, row.symbols_json, whitelist) or list(whitelist)
        row.symbols_json = symbols

        # 1) freeze first
        bus.news_intel["phase"] = "IN_WINDOW"
        bus.news_intel["window_id"] = row.window_id
        bus.news_intel["scope"] = row.scope
        bus.news_intel["symbols"] = symbols
        constraints = self._rules_for(row, cfg)
        bus.news_intel["constraints"] = constraints
        bus.news_intel["updated_at"] = now.isoformat()

        t0 = time.time()
        cancels = 0
        if (
            bool(cfg.get("enforce_risk", True))
            and cfg.get("cancel_open_orders")
            and row.severity == "A"
            and constraints.get("cancel_open_orders")
        ):
            cancels = await self._cancel_entry_orders(session, settings, symbols, cfg=cfg)
        latency = (time.time() - t0) * 1000
        metrics = bus.news_intel.setdefault("metrics", {})
        metrics["cancels_total"] = int(metrics.get("cancels_total") or 0) + cancels
        metrics["cancel_latency_ms"] = latency

        reduce_result: dict[str, Any] | None = None
        tighten_result: dict[str, Any] | None = None
        action = str(constraints.get("position_action") or cfg.get("position_action") or "none")
        if action == "reduce" and row.severity == "A":
            ratio = float(cfg.get("reduce_ratio") or 0)
            if ratio > 0:
                reduce_result = await reduce_open_positions(
                    session,
                    settings,
                    symbols=symbols,
                    reduce_ratio=ratio,
                    window_id=row.window_id,
                    reduce_retry_max=int(cfg.get("reduce_retry_max") or 5),
                )
                metrics["reduces_total"] = int(metrics.get("reduces_total") or 0) + int(
                    (reduce_result or {}).get("reduced") or 0
                )
            else:
                reduce_result = {"reduced": 0, "skipped": 0, "errors": ["reduce_ratio<=0"]}
        elif action == "tighten" and row.severity == "A":
            tighten_result = await tighten_stops(
                session,
                settings,
                symbols=symbols,
                window_id=row.window_id,
                atr_timeframe=str(cfg.get("atr_timeframe") or "5m"),
                atr_period=int(cfg.get("atr_period") or 14),
                atr_mult=1.0,
            )
            metrics["tightens_total"] = int(metrics.get("tightens_total") or 0) + int(
                (tighten_result or {}).get("tightened") or 0
            )

        baseline: dict[str, float] = {}
        tf = str(cfg.get("atr_timeframe") or "5m")
        period = int(cfg.get("atr_period") or 14)
        for sym in symbols[:3]:
            atr_v = _latest_atr(sym, tf, period)
            if atr_v is not None:
                baseline[sym] = float(atr_v)
        if baseline:
            self._baseline_atr[row.window_id] = baseline

        snap = NiConstraintSnapshot(
            window_id=row.window_id,
            rules_json={
                **constraints,
                "severity": row.severity,
                "symbols": symbols,
                "title": row.title,
                "reduce_result": reduce_result,
                "tighten_result": tighten_result,
                "baseline_atr": baseline,
                "merged_from": row.merged_from_json,
            },
            lease_expires_at=now + timedelta(seconds=int(cfg.get("lease_ttl_sec") or 120)),
        )
        session.add(snap)
        session.add(
            AuditLog(
                strategy_id=None,
                symbol=symbols[0] if symbols else "ALL",
                trigger_source="NEWS_INTEL",
                signal_direction="NONE",
                risk_approved=False,
                risk_reason="news_intel.window_enter",
                final_action="NEWS_WINDOW_ENTER",
                indicators_snapshot={"window_id": row.window_id, "rules": constraints},
            )
        )
        await session.commit()
        await notifier.emit(
            event_key="window.enter",
            level="P0",
            title="消息面事件窗开启",
            message=f"{row.title or row.window_id} scope={row.scope} symbols={len(symbols)} action={action}",
            dedupe_key=f"ni-enter-{row.window_id}",
            payload={
                "window_id": row.window_id,
                "reduce_result": reduce_result,
                "tighten_result": tighten_result,
            },
        )
        if reduce_result and reduce_result.get("errors"):
            await notifier.emit(
                event_key="news_intel.reduce_failed",
                level="P0",
                title="事件窗减仓部分失败",
                message="; ".join(str(x) for x in reduce_result["errors"][:5]),
                dedupe_key=f"ni-rd-err-{row.window_id}",
            )
        if tighten_result:
            if tighten_result.get("tightened", 0) == 0 and any(
                "atr_unavailable" in str(e) for e in (tighten_result.get("errors") or [])
            ):
                await notifier.emit(
                    event_key="news_intel.tighten_skipped",
                    level="P1",
                    title="tighten 跳过（ATR 不足）",
                    message="; ".join(str(x) for x in tighten_result["errors"][:5]),
                    dedupe_key=f"ni-tighten-skip-{row.window_id}",
                )
            elif tighten_result.get("errors"):
                await notifier.emit(
                    event_key="news_intel.tighten_partial",
                    level="P1",
                    title="tighten 部分失败",
                    message="; ".join(str(x) for x in tighten_result["errors"][:5]),
                    dedupe_key=f"ni-tighten-err-{row.window_id}",
                )
        self._entered.add(row.window_id)
        await self._publish_constraints(session, cfg, row, symbols, now, phase="IN_WINDOW")

    async def _try_exit(
        self,
        session: AsyncSession,
        cfg: dict[str, Any],
        row: NiWindowState,
        whitelist: list[str],
        now: datetime,
    ) -> bool:
        """Time reached; optionally require ATR calm-down before close.

        Returns True if window remains active (extended), False if closed.
        """
        if bool(cfg.get("vol_release_enabled")):
            max_ext = int(cfg.get("window_max_extensions") or 3)
            ext_min = int(cfg.get("window_extend_min") or 15)
            multiple = float(cfg.get("vol_release_multiple") or 1.5)
            baseline = self._baseline_atr.get(row.window_id) or {}
            # restore baseline from latest snapshot if memory empty (restart)
            if not baseline:
                snap = await session.scalar(
                    select(NiConstraintSnapshot)
                    .where(NiConstraintSnapshot.window_id == row.window_id)
                    .order_by(NiConstraintSnapshot.id.desc())
                    .limit(1)
                )
                if snap and isinstance(snap.rules_json, dict):
                    baseline = {
                        k: float(v)
                        for k, v in (snap.rules_json.get("baseline_atr") or {}).items()
                    }
                    if baseline:
                        self._baseline_atr[row.window_id] = baseline

            symbols = resolve_scope(row.scope, row.symbols_json, whitelist) or list(whitelist)
            probe = symbols[0] if symbols else "BTC_USDT"
            if probe not in baseline and "BTC_USDT" in baseline:
                probe = "BTC_USDT"
            base = baseline.get(probe)
            tf = str(cfg.get("atr_timeframe") or "5m")
            period = int(cfg.get("atr_period") or 14)
            cur = _latest_atr(probe, tf, period)
            calm = False
            if base and cur is not None and base > 0:
                calm = float(cur) < multiple * float(base)
            elif not base:
                # no baseline → allow exit (cannot enforce vol condition)
                calm = True

            if not calm and int(row.extensions or 0) < max_ext:
                row.extensions = int(row.extensions or 0) + 1
                row.end_at = now + timedelta(minutes=ext_min)
                row.state = "IN_WINDOW"
                row.version = int(row.version or 1) + 1
                await session.commit()
                await notifier.emit(
                    event_key="window.extended",
                    level="P1",
                    title="事件窗因波动率延长",
                    message=(
                        f"{row.title or row.window_id} +{ext_min}m "
                        f"(ext={row.extensions}/{max_ext}, atr={cur}, base={base}, x{multiple})"
                    ),
                    dedupe_key=f"ni-ext-{row.window_id}-{row.extensions}",
                    payload={
                        "window_id": row.window_id,
                        "atr": str(cur) if cur is not None else None,
                        "baseline": base,
                        "extensions": row.extensions,
                    },
                )
                return True

        await self._exit(session, cfg, row, now)
        return False

    async def _exit(
        self,
        session: AsyncSession,
        cfg: dict[str, Any],
        row: NiWindowState,
        now: datetime,
    ) -> None:
        row.state = "CLOSED"
        row.exited_at = now
        self._entered.discard(row.window_id)
        self._baseline_atr.pop(row.window_id, None)
        if row.entered_at:
            metrics = bus.news_intel.setdefault("metrics", {})
            metrics["window_duration_total"] = round(
                float(metrics.get("window_duration_total") or 0)
                + max(0.0, (now - row.entered_at).total_seconds()),
                1,
            )
        session.add(
            AuditLog(
                strategy_id=None,
                symbol="ALL",
                trigger_source="NEWS_INTEL",
                signal_direction="NONE",
                final_action="NEWS_WINDOW_EXIT",
                indicators_snapshot={
                    "window_id": row.window_id,
                    "extensions": row.extensions,
                    "merged_from": row.merged_from_json,
                },
            )
        )
        await session.commit()
        await notifier.emit(
            event_key="window.exit",
            level="P1",
            title="消息面事件窗关闭",
            message=f"{row.title or row.window_id}",
            dedupe_key=f"ni-exit-{row.window_id}-{int(now.timestamp())}",
        )

    def _rules_for(self, row: NiWindowState, cfg: dict[str, Any]) -> dict[str, Any]:
        # COOLDOWN: A blocks + cancels system entries; never reduce/tighten/slippage
        if row.state == "COOLDOWN":
            if row.severity == "A":
                return {
                    "block_new_entries": True,
                    "cancel_open_orders": bool(cfg.get("cancel_open_orders", True)),
                    "max_leverage": None,
                    "max_notional_multiple": None,
                    "slippage_guard": False,
                    "position_action": "none",
                }
            if row.severity == "B":
                return {
                    "block_new_entries": False,
                    "cancel_open_orders": bool(cfg.get("cooldown_b_cancel", False)),
                    "max_leverage": float(cfg.get("b_max_leverage") or 3),
                    "max_notional_multiple": None,
                    "slippage_guard": False,
                    "position_action": "none",
                }
            return {
                "block_new_entries": False,
                "cancel_open_orders": False,
                "max_leverage": None,
                "slippage_guard": False,
                "position_action": "none",
            }
        if row.severity == "A":
            return {
                "block_new_entries": True,
                "cancel_open_orders": bool(cfg.get("cancel_open_orders", True)),
                "max_leverage": None,
                "max_notional_multiple": None,
                "slippage_guard": True,
                "position_action": cfg.get("position_action") or "none",
            }
        if row.severity == "B":
            return {
                "block_new_entries": False,
                "cancel_open_orders": False,
                "max_leverage": float(cfg.get("b_max_leverage") or 3),
                "max_notional_multiple": None,
                "slippage_guard": False,
                "position_action": "none",
            }
        return {
            "block_new_entries": False,
            "cancel_open_orders": False,
            "max_leverage": None,
            "slippage_guard": False,
            "position_action": "none",
        }

    async def _enter_cooldown(
        self,
        session: AsyncSession,
        settings: SystemSetting,
        cfg: dict[str, Any],
        row: NiWindowState,
        whitelist: list[str],
        now: datetime,
    ) -> None:
        """First tick into COOLDOWN: freeze + cancel system entries; never reduce/tighten."""
        if self._in_release_guard(row.window_id):
            logger.info("window %s released <%ss ago: re-entry suppressed", row.window_id, RELEASE_REENTER_GUARD_SEC)
            return
        row.kind = "COOLDOWN"
        row.entered_at = row.entered_at or now
        symbols = resolve_scope(row.scope, row.symbols_json, whitelist) or list(whitelist)
        row.symbols_json = symbols
        rules = self._rules_for(row, cfg)
        # freeze first
        bus.news_intel["phase"] = "COOLDOWN"
        bus.news_intel["window_id"] = row.window_id
        bus.news_intel["symbols"] = symbols
        bus.news_intel["constraints"] = rules
        cancels = 0
        if rules.get("cancel_open_orders") and bool(cfg.get("enforce_risk", True)):
            cancels = await self._cancel_entry_orders(session, settings, symbols, cfg=cfg)
        metrics = bus.news_intel.setdefault("metrics", {})
        metrics["cancels_total"] = int(metrics.get("cancels_total") or 0) + cancels
        metrics["cooldown_total"] = int(metrics.get("cooldown_total") or 0) + 1
        self._entered.add(row.window_id)
        await session.commit()

    async def _publish_merged(
        self,
        session: AsyncSession,
        cfg: dict[str, Any],
        active: list[NiWindowState],
        symbols: list[str],
        now: datetime,
    ) -> None:
        lease = now + timedelta(seconds=int(cfg.get("lease_ttl_sec") or 120))
        slices = []
        for row in active:
            kind = "COOLDOWN" if row.state == "COOLDOWN" else "IN_WINDOW"
            rules = self._rules_for(row, cfg)
            if kind == "IN_WINDOW" and row.severity == "A":
                rules["slippage_guard"] = True
            if kind == "COOLDOWN":
                rules["slippage_guard"] = False
                rules["position_action"] = "none"
            slices.append(
                slice_from_rules(
                    window_id=row.window_id,
                    kind=kind,
                    severity=row.severity or "C",
                    rules=rules,
                    lease_expires_at=lease,
                    symbols=row.symbols_json or symbols,
                )
            )
        merged = merge_constraints(slices)
        enforce = bool(cfg.get("enforce_risk", True))
        display_phase = merged.display_phase
        if not enforce:
            display_phase = "ALERT ONLY"
            # P1-7: all defensive actions off when enforce_risk=false
            merged.block_new_entries = False
            merged.cancel_open_orders = False
            merged.slippage_guard = False
            merged.max_leverage = None
            merged.position_action = "none"

        bus.news_intel.update(
            {
                "enabled": bool(cfg.get("enabled", True)),
                "phase": display_phase,
                "window_id": merged.window_id,
                "scope": "ALL" if len(symbols) >= len(set(symbols)) else "SYMBOL_SET",
                "symbols": symbols,
                "active_events": [
                    {
                        "id": r.window_id,
                        "title": r.title,
                        "severity": r.severity,
                        "window_start": r.start_at.isoformat(),
                        "window_end": r.end_at.isoformat(),
                        "kind": "COOLDOWN" if r.state == "COOLDOWN" else "IN_WINDOW",
                    }
                    for r in active
                ],
                "constraints": merged.as_bus_constraints(),
                "merged_constraints": {
                    **merged.as_bus_constraints(),
                    "sources": merged.sources,
                    "details": merged.details,
                },
                "constraints_meta": {
                    "enforce_risk": enforce,
                    "fail_closed": bool(cfg.get("fail_closed", False)),
                },
                "lease_expires_at": lease.isoformat(),
                "lease_expired": False,
                "updated_at": now.isoformat(),
            }
        )
        _ = session

    async def _publish_constraints(
        self,
        session: AsyncSession,
        cfg: dict[str, Any],
        row: NiWindowState,
        symbols: list[str],
        now: datetime,
        *,
        phase: str,
    ) -> None:
        # Compatibility shim used by _enter — prefer merge path via tick
        await self._publish_merged(session, cfg, [row], symbols, now)
        if phase and bus.news_intel.get("phase") != "ALERT ONLY":
            bus.news_intel["phase"] = phase

    def _clear_window_constraints(self, cfg: dict[str, Any]) -> None:
        bus.news_intel["phase"] = "IDLE"
        bus.news_intel["window_id"] = None
        bus.news_intel["active_events"] = []
        bus.news_intel["symbols"] = []
        bus.news_intel["constraints"] = {
            "block_new_entries": False,
            "cancel_open_orders": False,
            "max_leverage": None,
            "max_notional_multiple": None,
            "slippage_guard": False,
            "position_action": "none",
        }
        bus.news_intel["constraints_meta"] = {
            "enforce_risk": bool(cfg.get("enforce_risk", True)),
            "fail_closed": bool(cfg.get("fail_closed", False)),
        }
        bus.news_intel["lease_expires_at"] = None
        bus.news_intel["lease_expired"] = False

    async def _refresh_lease(self, cfg: dict[str, Any], now: datetime) -> None:
        # Heartbeat always (lease written at boot before Ready; never lapses while runtime alive)
        lease_s = int(cfg.get("lease_ttl_sec") or 120)
        bus.news_intel["lease_expires_at"] = (now + timedelta(seconds=lease_s)).isoformat()
        bus.news_intel["lease_expired"] = False

    def _in_release_guard(self, window_id: str) -> bool:
        t = self._released.get(window_id)
        return t is not None and (time.time() - t) < RELEASE_REENTER_GUARD_SEC

    async def _register_takeover(self, session: AsyncSession, symbol: str, order_id: str) -> None:
        """UNKNOWN order (v1.0.8 §5.4): never cancel. Arm local stops on the symbol's positions and
        keep re-checking for TAKEOVER_TTL_SEC so a late fill is still covered."""
        reg = bus.news_intel.setdefault("takeover", {})
        reg[symbol] = {"order": order_id, "at": time.time()}
        metrics = bus.news_intel.setdefault("metrics", {})
        metrics["takeover_total"] = int(metrics.get("takeover_total") or 0) + 1
        await local_stop_takeover(session, symbol=symbol, source_order_id=order_id)

    async def _apply_pending_takeovers(self, session: AsyncSession) -> None:
        reg = bus.news_intel.get("takeover") or {}
        for sym in list(reg):
            info = reg[sym]
            if time.time() - float(info.get("at") or 0) > TAKEOVER_TTL_SEC:
                reg.pop(sym, None)
                continue
            await local_stop_takeover(session, symbol=sym, source_order_id=str(info.get("order") or ""))

    async def _cancel_entry_orders(
        self,
        session: AsyncSession,
        settings: SystemSetting,
        symbols: list[str],
        *,
        cfg: dict[str, Any] | None = None,
    ) -> int:
        cfg = cfg or {}
        foreign_policy = str(cfg.get("foreign_order_policy") or "report")
        cancels = 0
        unknown_n = 0
        foreign_n = 0
        prot_ids = set(
            (
                await session.scalars(
                    select(PositionStop.protection_order_id).where(
                        PositionStop.status == "ACTIVE",
                        PositionStop.protection_order_id.is_not(None),
                    )
                )
            ).all()
        )
        prot_ids = {str(x) for x in prot_ids if x}

        intent_coids = set(
            (
                await session.scalars(select(OrderIntent.client_order_id))
            ).all()
        )
        intent_coids = {str(x) for x in intent_coids if x}

        # Local DB open entry orders (Dry-Run + bookkeeping)
        local = (
            await session.scalars(
                select(TradeOrder).where(
                    TradeOrder.symbol.in_(symbols),
                    TradeOrder.status.in_(["CREATED", "SUBMITTED", "ACKNOWLEDGED", "PARTIAL", "OPEN"]),
                )
            )
        ).all()
        for o in local:
            has_intent = o.client_order_id in intent_coids
            cls = classify_order_class(
                {
                    "_local_db": True,
                    "status": o.status,
                    "reduce_only": False,
                    "client_order_id": o.client_order_id,
                    "exchange_order_id": o.exchange_order_id,
                },
                protection_order_ids=prot_ids,
                has_intent=has_intent,
            )
            session.add(
                NiOrderClass(order_id=o.client_order_id or str(o.id), class_name=cls, decided_at=utcnow())
            )
            if cls == "SYSTEM_PROTECT":
                continue
            if cls == "FOREIGN":
                foreign_n += 1
                await notifier.emit(
                    event_key="news_intel.foreign_order_seen",
                    level="P1",
                    title="外部挂单",
                    message=f"{o.symbol} {o.client_order_id}",
                    dedupe_key=f"ni-foreign-{o.client_order_id}",
                )
                if foreign_policy != "cancel":
                    continue
            if cls == "UNKNOWN":
                unknown_n += 1
                await notifier.emit(
                    event_key="news_intel.order_class_unknown",
                    level="P0",
                    title="无法归类挂单（不撤+本地接管）",
                    message=f"{o.symbol} {o.client_order_id}",
                    dedupe_key=f"ni-unk-{o.client_order_id}",
                )
                await self._register_takeover(session, o.symbol, o.client_order_id or str(o.id))
                continue
            # SYSTEM_ENTRY (or FOREIGN with cancel policy)
            o.status = "CANCELLED"
            o.cancel_reason = "NEWS_WINDOW"
            o.finished_at = utcnow()
            cancels += 1
            if settings.execution_mode != "DRY_RUN" and o.exchange_order_id:
                for attempt in range(3):
                    try:
                        await gate_client.cancel_order(
                            settings, o.client_order_id, exchange_order_id=o.exchange_order_id
                        )
                        await cancel_entry_protection(settings, o)
                        break
                    except Exception as exc:  # noqa: BLE001
                        if attempt >= 2:
                            await notifier.emit(
                                event_key="UNPROTECTED_ORDERS",
                                level="P0",
                                title="事件窗撤单失败",
                                message=str(exc),
                                dedupe_key=f"ni-cancel-fail-{o.client_order_id}",
                            )
                        else:
                            await asyncio.sleep(0.5)

        if settings.execution_mode != "DRY_RUN":
            for sym in symbols:
                try:
                    async with bus.symbol_locks[sym]:
                        remote = await gate_client.list_open_orders(settings, symbol=sym)
                        for ro in remote:
                            coid = str(ro.get("text") or ro.get("client_order_id") or "")
                            has_intent = coid in intent_coids if coid else False
                            cls = classify_order_class(ro, protection_order_ids=prot_ids, has_intent=has_intent)
                            if cls != "SYSTEM_ENTRY" and not (cls == "FOREIGN" and foreign_policy == "cancel"):
                                if cls == "FOREIGN":
                                    foreign_n += 1
                                if cls == "UNKNOWN":
                                    unknown_n += 1
                                    await notifier.emit(
                                        event_key="news_intel.order_class_unknown",
                                        level="P0",
                                        title="无法归类挂单",
                                        message=f"{sym} {coid}",
                                        dedupe_key=f"ni-unk-{coid or ro.get('id')}",
                                    )
                                await self._register_takeover(session, sym, coid or str(ro.get("id") or ""))
                                continue
                            eid = str(ro.get("id") or "")
                            coid = coid or uuid.uuid4().hex
                            try:
                                await gate_client.cancel_order(settings, coid, exchange_order_id=eid)
                                cancels += 1
                            except Exception as exc:  # noqa: BLE001
                                await notifier.emit(
                                    event_key="UNPROTECTED_ORDERS",
                                    level="P0",
                                    title="事件窗撤单失败",
                                    message=f"{sym}: {exc}",
                                    dedupe_key=f"ni-cancel-fail-{eid}",
                                )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("list/cancel open orders failed %s: %s", sym, exc)

        metrics = bus.news_intel.setdefault("metrics", {})
        metrics["foreign_order_total"] = int(metrics.get("foreign_order_total") or 0) + foreign_n
        scanned = cancels + unknown_n + foreign_n
        if scanned:
            metrics["unknown_order_ratio"] = round(unknown_n / scanned, 4)
        return cancels

    async def force_recovery_lock(self, cfg: dict[str, Any], now: datetime) -> None:
        bus.news_intel["recovery_fail_closed"] = True
        bus.news_intel["phase"] = "IN_WINDOW"
        bus.news_intel["scope"] = "ALL"
        bus.news_intel["constraints"] = {
            "block_new_entries": True,
            "cancel_open_orders": False,
            "max_leverage": None,
            "slippage_guard": False,
            "position_action": "none",
        }
        bus.news_intel["constraints_meta"] = {
            "enforce_risk": True,
            "fail_closed": bool(cfg.get("fail_closed", False)),
        }
        bus.news_intel["lease_expires_at"] = (
            now + timedelta(seconds=int(cfg.get("lease_ttl_sec") or 120))
        ).isoformat()
        metrics = bus.news_intel.setdefault("metrics", {})
        metrics["recovery_fail_total"] = int(metrics.get("recovery_fail_total") or 0) + 1

    async def release_window(
        self,
        session: AsyncSession,
        window_id: str,
        reason: str,
        cfg: dict[str, Any],
        now: datetime,
    ) -> bool:
        self._released[window_id] = time.time()
        row = await session.scalar(select(NiWindowState).where(NiWindowState.window_id == window_id))
        if row and row.state != "CLOSED":
            row.state = "CLOSED"
            row.exited_at = now
            self._entered.discard(window_id)
        bus.news_intel["recovery_fail_closed"] = False
        self._clear_window_constraints(cfg)
        session.add(
            AuditLog(
                strategy_id=None,
                symbol="ALL",
                trigger_source="NEWS_INTEL",
                signal_direction="NONE",
                final_action="NEWS_WINDOW_RELEASE",
                ai_reasoning=reason,
                indicators_snapshot={"window_id": window_id, "reason": reason},
            )
        )
        await session.commit()
        await notifier.emit(
            event_key="window.exit",
            level="P1",
            title="人工解除事件窗",
            message=reason,
            dedupe_key=f"ni-release-{window_id}-{int(now.timestamp())}",
        )
        return True


event_window_manager = EventWindowManager()
