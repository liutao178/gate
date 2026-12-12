from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta
from typing import Any, Optional

from sqlalchemy import select

from app.core.clock import utcfromtimestamp, utcnow
from app.core.news_intel.adapters import (
    crypto_rss,
    economic_calendar,
    etf_flow,
    fed_rss,
    fomc_calendar,
)
from app.core.news_intel.calendar_sync import seed_templates
from app.core.news_intel.cooldown import open_cooldown_from_news
from app.core.news_intel.event_window import event_window_manager
from app.core.news_intel.settings_store import load_settings
from app.core.news_intel.taxonomy import classify_headline
from app.core.notifier import notifier
from app.core.shared_bus import bus
from app.core.time_sync import time_sync
from app.database import SessionLocal, get_system_settings
from app.models import NiConfirmMetric, NiNewsItem, NiNonce, NiSourceHealth, NiWindowState

logger = logging.getLogger(__name__)

RUNTIME_STALL_SEC = 60  # no completed tick for 60s -> watchdog restarts the runtime
RUNTIME_MANUAL_SEC = 600  # still unhealthy 10 min after a restart -> P0 for manual action


class NewsIntelRuntime:
    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._last_calendar_sync = 0.0
        self._last_confirm = 0.0
        self._last_news_poll = 0.0
        self._fed_rss_seen = fed_rss.SeenItemIds()
        self._last_crypto_poll = 0.0
        self._crypto_seen = crypto_rss.new_seen_trackers()
        self._calendar_ok_at: Optional[datetime] = None
        self._last_done: float = time.monotonic()  # last COMPLETED tick (health signal)
        self._unhealthy_since: Optional[float] = None
        self._manual_alerted = False
        self._restart_task: Optional[asyncio.Task] = None
        self._booting = False  # watchdog must not treat an in-progress boot as a dead task

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._running = True
        self._last_done = time.monotonic()
        self._booting = True
        try:
            await self._boot()
        finally:
            self._booting = False
        self._task = asyncio.create_task(self._loop(), name="news_intel_runtime")

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _boot(self) -> None:
        """Fixed startup order (v1.0.8 §5.7): lease BEFORE Ready, then rebuild windows."""
        now = time_sync.now()
        async with SessionLocal() as session:
            cfg = await load_settings(session)
            bus.news_intel["enabled"] = bool(cfg.get("enabled", True))
            bus.news_intel["constraints_meta"] = {
                "enforce_risk": bool(cfg.get("enforce_risk", True)),
                "fail_closed": bool(cfg.get("fail_closed", False)),
            }
            # Step 4: write lease first so there is no Ready→first-heartbeat gap
            lease_s = int(cfg.get("lease_ttl_sec") or 120)
            bus.news_intel["lease_expires_at"] = (now + timedelta(seconds=lease_s)).isoformat()
            bus.news_intel["lease_expired"] = False
            # Step 3: archive expired windows before rebuild (only end>now are loaded)
            try:
                await self._archive_expired(session, cfg, now)
            except Exception as exc:  # noqa: BLE001
                logger.warning("archive expired windows failed: %s", exc)
            try:
                await seed_templates(session, now)
                if bool(cfg.get("fed_fomc_enabled", True)):
                    try:
                        await fomc_calendar.sync_fomc_to_db(session, now=now)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("boot fomc sync failed: %s", exc)
                self._calendar_ok_at = now
                await self._recover(session, cfg, now)
                settings = await get_system_settings(session)
                await event_window_manager.tick(session, settings, cfg, now)
                await self._update_trust(session, cfg, now)
            except Exception as exc:  # noqa: BLE001
                logger.exception("news_intel boot failed: %s", exc)
                await event_window_manager.force_recovery_lock(cfg, now)
                await notifier.emit(
                    event_key="WINDOW_RECOVERY_FAILED",
                    level="P0",
                    title="NewsIntel 启动恢复失败",
                    message=str(exc),
                    dedupe_key="ni-boot-fail",
                )

    async def _archive_expired(self, session, cfg: dict[str, Any], now: datetime) -> int:
        rows = (
            await session.scalars(
                select(NiWindowState).where(
                    NiWindowState.archived_at.is_(None),
                    NiWindowState.end_at <= now - timedelta(hours=1),
                )
            )
        ).all()
        for r in rows:
            r.archived_at = now
            if r.state not in {"CLOSED"}:
                r.state = "CLOSED"
                r.exited_at = r.exited_at or now
        # nonce TTL cleanup (10 min)
        from sqlalchemy import delete

        await session.execute(delete(NiNonce).where(NiNonce.seen_at < now - timedelta(minutes=10)))
        await session.commit()
        self._last_archive_day = now.date()
        return len(rows)

    async def _maybe_daily_archive(self, session, cfg: dict[str, Any], now: datetime) -> None:
        hour = int(cfg.get("window_archive_hour") or 3)
        today = now.date()
        if getattr(self, "_last_archive_day", None) == today:
            return
        if now.hour < hour:
            return
        n = await self._archive_expired(session, cfg, now)
        if n:
            logger.info("archived %s expired windows", n)

    async def _recover(self, session, cfg: dict[str, Any], now: datetime) -> None:
        try:
            rows = (
                await session.scalars(
                    select(NiWindowState).where(
                        NiWindowState.end_at > now,
                        NiWindowState.state.notin_(["CLOSED"]),
                        NiWindowState.archived_at.is_(None),
                    )
                )
            ).all()
            active = [r for r in rows if r.start_at <= now < r.end_at]
            if active:
                settings = await get_system_settings(session)
                for r in active:
                    # force re-enter path
                    event_window_manager._entered.discard(r.window_id)
                    await event_window_manager._enter(
                        session,
                        settings,
                        cfg,
                        r,
                        list(settings.allowed_symbols_json or []),
                        now,
                    )
            bus.news_intel["recovery_fail_closed"] = False
        except Exception as exc:  # noqa: BLE001
            logger.exception("window recovery failed: %s", exc)
            await event_window_manager.force_recovery_lock(cfg, now)
            await notifier.emit(
                event_key="WINDOW_RECOVERY_FAILED",
                level="P0",
                title="窗口状态恢复失败",
                message=str(exc),
                dedupe_key="ni-recover-fail",
            )

    async def _loop(self) -> None:
        while self._running:
            try:
                await self._tick_once()
            except Exception as exc:  # noqa: BLE001
                logger.exception("news_intel tick error: %s", exc)
                metrics = bus.news_intel.setdefault("metrics", {})
                metrics["source_failures"] = int(metrics.get("source_failures") or 0) + 1
            await asyncio.sleep(float((await self._cfg_cached()).get("tick_sec") or 5))

    async def watchdog_check(self) -> None:
        """Called by the trading watchdog every ~15s (v1.0.8 §5.7 / §2.3)."""
        if not self._running:
            return
        if self._booting or (self._restart_task and not self._restart_task.done()):
            return
        now = time.monotonic()
        dead = self._task is None or self._task.done()
        stalled = (now - self._last_done) > RUNTIME_STALL_SEC
        if dead or stalled:
            if self._unhealthy_since is None:
                self._unhealthy_since = now
            reason = "task_dead" if dead else "stalled"
            metrics = bus.news_intel.setdefault("metrics", {})
            metrics["runtime_restart_total"] = int(metrics.get("runtime_restart_total") or 0) + 1
            logger.warning("news_intel runtime restart by watchdog: %s", reason)
            self._restart_task = asyncio.create_task(self._restart(reason), name="news_intel_restart")
            return
        if (
            self._unhealthy_since is not None
            and not self._manual_alerted
            and now - self._unhealthy_since > RUNTIME_MANUAL_SEC
        ):
            self._manual_alerted = True
            await notifier.emit(
                event_key="news_intel.runtime_manual",
                level="P0",
                title="NewsIntel Runtime 10 分钟未恢复，需人工介入",
                message="修复日历/确认数据源，或对受影响窗口执行 release(reason)",
                dedupe_key="ni-runtime-manual",
            )

    async def _restart(self, reason: str) -> None:
        old = self._task
        self._task = None
        if old and not old.done():
            old.cancel()
            try:
                await old
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._last_done = time.monotonic()
        self._booting = True
        try:
            await self._boot()  # lease is written before the loop resumes
        except Exception as exc:  # noqa: BLE001
            logger.exception("runtime reboot failed: %s", exc)
        finally:
            self._booting = False
        self._task = asyncio.create_task(self._loop(), name="news_intel_runtime")
        await notifier.emit(
            event_key="news_intel.runtime_restarted",
            level="P1",
            title="NewsIntel Runtime 已由 watchdog 重启",
            message=f"reason={reason}",
            dedupe_key=f"ni-rt-restart-{int(time.time())}",
        )

    async def _cfg_cached(self) -> dict[str, Any]:
        async with SessionLocal() as session:
            return await load_settings(session)

    async def _tick_once(self) -> None:
        await self._tick_body()
        self._last_done = time.monotonic()
        self._unhealthy_since = None
        self._manual_alerted = False

    async def _tick_body(self) -> None:
        now = time_sync.now()
        tier = time_sync.skew_tier()
        bus.news_intel["clock_tier"] = tier
        if tier == "CRITICAL":
            await notifier.emit(
                event_key="news_intel.clock_skew",
                level="P0",
                title="时钟偏移 >30s",
                message=f"offset_ms={time_sync.offset_ms}",
                dedupe_key="ni-clock-crit",
            )
        elif tier == "MONOTONIC":
            await notifier.emit(
                event_key="news_intel.clock_skew",
                level="P2",
                title="时钟偏移 5–30s（单调时钟推算窗口）",
                message=f"offset_ms={time_sync.offset_ms}",
                dedupe_key="ni-clock-mono",
            )

        async with SessionLocal() as session:
            cfg = await load_settings(session)
            if not cfg.get("enabled", True):
                bus.news_intel["enabled"] = False
                return
            bus.news_intel["enabled"] = True
            settings = await get_system_settings(session)

            # calendar poll
            poll_min = float(cfg.get("calendar_poll_min") or 60)
            if (now - (self._calendar_ok_at or utcfromtimestamp(0))).total_seconds() >= poll_min * 60:
                try:
                    await seed_templates(session, now)
                    if bool(cfg.get("fed_fomc_enabled", True)):
                        try:
                            await fomc_calendar.sync_fomc_to_db(session, now=now)
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("fomc calendar sync failed: %s", exc)
                    if bool(cfg.get("ff_calendar_enabled", True)):
                        # USD macro releases (CPI/NFP/PCE/GDP/Retail Sales/Claims). One request for the
                        # whole week; a failure must not take the calendar tick down with it.
                        try:
                            await economic_calendar.sync_ff_calendar_to_db(session, now=now)
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("forex factory calendar sync failed: %s", exc)
                    self._calendar_ok_at = now
                except Exception as exc:  # noqa: BLE001
                    logger.warning("calendar sync failed: %s", exc)

            await event_window_manager.tick(session, settings, cfg, now)
            await self._maybe_daily_archive(session, cfg, now)
            await self._maybe_fed_rss(session, settings, cfg, now)
            await self._maybe_crypto_rss(session, settings, cfg, now)
            await self._maybe_confirm(session, cfg, now)
            await self._update_trust(session, cfg, now)

            # lease expire detection when heartbeat stalled — runtime always heartbeats if alive
            lease_raw = bus.news_intel.get("lease_expires_at")
            if lease_raw and bus.news_intel.get("phase") in {"IN_WINDOW", "COOLDOWN"}:
                try:
                    lease_at = datetime.fromisoformat(str(lease_raw))
                    # If somehow past (should not if heartbeat works), flag
                    if now > lease_at:
                        bus.news_intel["lease_expired"] = True
                        metrics = bus.news_intel.setdefault("metrics", {})
                        metrics["lease_expired_total"] = int(metrics.get("lease_expired_total") or 0) + 1
                        await notifier.emit(
                            event_key="lease.expired",
                            level="P0",
                            title="NewsIntel lease 过期",
                            message="保持最后约束，不自动放行",
                            dedupe_key="ni-lease-expired",
                        )
                except Exception:
                    pass

    async def _maybe_fed_rss(self, session, settings, cfg: dict[str, Any], now: datetime) -> None:
        """Poll Fed Monetary Policy RSS: classify in-memory, A/B open COOLDOWN / review."""
        if not bool(cfg.get("fed_rss_enabled", True)):
            return
        interval = float(cfg.get("news_poll_sec") or 300)
        if self._last_news_poll and (now.timestamp() - self._last_news_poll) < interval:
            return
        self._last_news_poll = now.timestamp()

        try:
            items = await fed_rss.fetch_monetary_rss()
            await self._set_health(session, "fed_rss", ok=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("fed monetary rss poll failed: %s", exc)
            await self._set_health(session, "fed_rss", ok=False, detail=str(exc)[:500])
            metrics = bus.news_intel.setdefault("metrics", {})
            metrics["source_failures"] = int(metrics.get("source_failures") or 0) + 1
            await session.commit()
            return

        metrics = bus.news_intel.setdefault("metrics", {})
        metrics["fed_rss_last_poll_at"] = now.isoformat()
        metrics["fed_rss_last_batch"] = len(items)

        if not self._fed_rss_seen.bootstrapped:
            self._fed_rss_seen.bootstrap([i.id for i in items])
            metrics["fed_rss_bootstrapped"] = len(items)
            await session.commit()
            logger.info("fed_rss bootstrap marked %s ids seen", len(items))
            return

        opened = 0
        for item in reversed(items):
            if not self._fed_rss_seen.observe(item.id):
                continue
            hit = classify_headline(item.title)
            if hit.severity not in {"A", "B"}:
                continue
            row = NiNewsItem(
                source=fed_rss.SOURCE,
                title=item.title[:512],
                body=None,
                url=item.link,
                published_at=item.published_at or now,
                category=hit.category,
                tags_json=[hit.reason],
                severity=hit.severity,
                confidence=hit.confidence,
                scope=hit.scope,
                symbols_json=hit.symbols or None,
                raw_json={"guid": item.id},
            )
            session.add(row)
            await session.commit()
            await session.refresh(row)
            cd = await open_cooldown_from_news(
                session, news=row, cfg=cfg, settings=settings, now=now
            )
            if cd is not None:
                opened += 1

        if opened:
            metrics["fed_rss_cooldown_opened"] = int(metrics.get("fed_rss_cooldown_opened") or 0) + opened
            await event_window_manager.tick(session, settings, cfg, now)
        await session.commit()

    async def _maybe_crypto_rss(
        self, session, settings, cfg: dict[str, Any], now: datetime
    ) -> None:
        """Crypto flash news -> classify_headline -> review queue (and optionally COOLDOWN).

        Windows are NOT opened by default (`crypto_rss_auto_window=False`). Measured on the live
        Cointelegraph feed (2026-12-12): 9 of 30 items classified A — eight of them the long-running
        "quantum" theme. Opening a 30-minute entry block for each would stop trading for hours, which
        is why an automatic feed starts as "record + pending review" and the switch is explicit.
        """
        if not bool(cfg.get("crypto_rss_enabled", True)):
            return
        _poll = cfg.get("crypto_poll_sec")
        interval = 180.0 if _poll is None else float(_poll)
        if self._last_crypto_poll and (now.timestamp() - self._last_crypto_poll) < interval:
            return
        self._last_crypto_poll = now.timestamp()

        items, failed = await crypto_rss.fetch_all()
        for name in crypto_rss.SOURCE_NAMES:
            await self._set_health(
                session, name, ok=name not in failed, detail=None if name not in failed else "fetch failed"
            )
        metrics = bus.news_intel.setdefault("metrics", {})
        metrics["crypto_rss_last_poll_at"] = now.isoformat()
        metrics["crypto_rss_last_batch"] = len(items)
        if not items:
            await session.commit()
            return

        auto_window = bool(cfg.get("crypto_rss_auto_window", False))
        # Explicit None check, not `or 6`: a stored 0 is a real value (the schema rejects it now, but
        # a hand-edited ni_settings row must not silently become 6 hours).
        _max_age = cfg.get("crypto_rss_max_age_hours")
        max_age_h = 6.0 if _max_age is None else float(_max_age)
        newest_first: dict[str, list[Any]] = {}
        for name, item in items:
            newest_first.setdefault(name, []).append(item)

        stored = opened = 0
        for name, source_items in newest_first.items():
            tracker = self._crypto_seen.setdefault(name, fed_rss.SeenItemIds())
            ids = [i.id for i in source_items]
            if not tracker.bootstrapped:
                tracker.bootstrap(ids)
                metrics[f"crypto_rss_bootstrapped_{name}"] = len(ids)
                continue
            for item in reversed(source_items):  # oldest first
                if not tracker.observe(item.id):
                    continue
                if item.published_at is not None:
                    age_h = (now - item.published_at).total_seconds() / 3600.0
                    if age_h > max_age_h:
                        continue  # a long outage must not replay yesterday's headlines
                hit = classify_headline(item.title, item.description)
                if hit.severity not in {"A", "B"}:
                    continue
                row = NiNewsItem(
                    source=name,
                    title=item.title[:512],
                    body=(item.description or None),
                    url=item.link,
                    published_at=item.published_at or now,
                    category=hit.category,
                    tags_json=[hit.reason],
                    severity=hit.severity,
                    confidence=hit.confidence,
                    scope=hit.scope,
                    symbols_json=hit.symbols or None,
                    raw_json={"guid": item.id, "auto": True},
                )
                session.add(row)
                await session.commit()
                await session.refresh(row)
                stored += 1
                if auto_window:
                    if await open_cooldown_from_news(
                        session, news=row, cfg=cfg, settings=settings, now=now
                    ) is not None:
                        opened += 1
                else:
                    # Same queue the UI already exposes; a human (or a later confidence bump) decides.
                    row.review_status = "pending"
                    await notifier.emit(
                        event_key="news.crypto_candidate",
                        level="P2",
                        title="快讯候选待复核",
                        message=f"[{hit.severity}/{hit.reason}] {item.title[:160]}",
                        dedupe_key=f"ni-crypto-{item.id}",
                    )
            await session.commit()

        metrics["crypto_rss_stored"] = int(metrics.get("crypto_rss_stored") or 0) + stored
        if opened:
            metrics["crypto_rss_cooldown_opened"] = int(metrics.get("crypto_rss_cooldown_opened") or 0) + opened
            await event_window_manager.tick(session, settings, cfg, now)
        await session.commit()

    async def _maybe_confirm(self, session, cfg: dict[str, Any], now: datetime) -> None:
        interval = float(cfg.get("confirm_poll_min") or 15) * 60
        if self._last_confirm and (now.timestamp() - self._last_confirm) < interval:
            return
        self._last_confirm = now.timestamp()
        # ETF flow only. The CME FedWatch probe was removed: it never produced probabilities
        # (probe-only) and CME's Akamai edge bans the egress IP for scraping, so every 15-minute
        # call returned 403 and only added noise to the health card.
        for name, fetcher in (("farside", etf_flow.fetch_btc_etf_flow),):
            try:
                payload = await fetcher()
                session.add(
                    NiConfirmMetric(
                        metric_key=payload["metric_key"],
                        value_json=payload["value_json"],
                        as_of=payload.get("as_of"),
                        is_eod=bool(payload.get("is_eod", True)),
                        source=payload.get("source") or name,
                    )
                )
                await self._set_health(session, name, ok=True)
                # ETF outflow alert (only if numeric)
                if name == "farside":
                    flow = payload.get("value_json", {}).get("net_flow")
                    # Explicit None check: 0 is a legitimate setting ("alert on any outflow") and an
                    # `or 5e8` would silently turn it into half a billion (review round 3).
                    _thr = cfg.get("etf_outflow_alert_usd")
                    thr = 5e8 if _thr is None else float(_thr)
                    if flow is not None and flow < 0 and abs(flow) >= thr:
                        await notifier.emit(
                            event_key="etf.flow_alert",
                            level="P1",
                            title="BTC ETF 净流出告警",
                            message=f"net_flow={flow} as_of={payload.get('as_of')}",
                            dedupe_key=f"ni-etf-{payload.get('as_of')}",
                        )
            except Exception as exc:  # noqa: BLE001
                logger.warning("confirm source %s failed: %s", name, exc)
                await self._set_health(session, name, ok=False, detail=str(exc))
                metrics = bus.news_intel.setdefault("metrics", {})
                metrics["source_failures"] = int(metrics.get("source_failures") or 0) + 1
        await session.commit()

    async def _set_health(self, session, source: str, ok: bool, detail: str | None = None) -> None:
        row = await session.scalar(select(NiSourceHealth).where(NiSourceHealth.source == source))
        if row is None:
            row = NiSourceHealth(source=source)
            session.add(row)
        if ok:
            row.state = "OK"
            row.last_ok_at = utcnow()
            row.consecutive_failures = 0
            row.detail = detail
        else:
            row.consecutive_failures = int(row.consecutive_failures or 0) + 1
            row.state = "UNAVAILABLE" if row.consecutive_failures >= 3 else "STALE"
            row.detail = detail

    async def _update_trust(self, session, cfg: dict[str, Any], now: datetime) -> None:
        stale_h = float(cfg.get("stale_after_hours") or 6)
        ok_at = self._calendar_ok_at
        if ok_at is None:
            # any template/csv health?
            row = await session.scalar(select(NiSourceHealth).where(NiSourceHealth.source == "template"))
            ok_at = row.last_ok_at if row else None
        if ok_at is None:
            trust = "UNAVAILABLE"
        else:
            age_h = (now - ok_at).total_seconds() / 3600.0
            poll_h = float(cfg.get("calendar_poll_min") or 60) / 60.0
            if age_h <= max(2 * poll_h, 0.1):
                trust = "OK"
            elif age_h < stale_h:
                trust = "STALE"
                await notifier.emit(
                    event_key="trust.degraded",
                    level="P1",
                    title="NewsIntel 日历数据 STALE",
                    message=f"age_h={age_h:.2f}",
                    dedupe_key="ni-trust-stale",
                )
            else:
                trust = "UNAVAILABLE"
                await notifier.emit(
                    event_key="trust.degraded",
                    level="P0",
                    title="NewsIntel 日历数据 UNAVAILABLE",
                    message=f"age_h={age_h:.2f}",
                    dedupe_key="ni-trust-unavail",
                )

        # The macro-release source is part of "can we still schedule windows": if it silently rots,
        # CPI/NFP windows stop existing while the tick itself keeps running. It refreshes every 4h and
        # the data is weekly, so a few failed refreshes lose nothing — it only clamps trust once it has
        # been failing for longer than `stale_after_hours`, and never escalates to UNAVAILABLE.
        if bool(cfg.get("ff_calendar_enabled", True)):
            ff = await session.scalar(
                select(NiSourceHealth).where(NiSourceHealth.source == "forex_factory")
            )
            if ff is not None and ff.last_ok_at is not None:
                ff_age_h = (now - ff.last_ok_at).total_seconds() / 3600.0
                # `stale_after_hours` is the generic news-freshness knob; this source only refreshes
                # every REFRESH_SEC (4h), so judging it by 6h leaves 2h of margin and lowering the
                # knob to 3h would pin it in STALE forever while it is working fine.
                ff_horizon_h = max(stale_h, 2 * economic_calendar.REFRESH_SEC / 3600.0)
                if ff_age_h > ff_horizon_h and trust == "OK":
                    trust = "STALE"
                    await notifier.emit(
                        event_key="trust.degraded",
                        level="P1",
                        title="NewsIntel 宏观日历源已停更",
                        message=f"forex_factory 已 {ff_age_h:.1f}h 未成功拉取（阈值 {ff_horizon_h:.0f}h）",
                        dedupe_key="ni-trust-ff-stale",
                    )
        bus.news_intel["data_trust"] = trust


news_intel_runtime = NewsIntelRuntime()
