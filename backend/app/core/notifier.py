from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Optional

import httpx
from sqlalchemy import select

from app.core.clock import utcnow
from app.database import SessionLocal, get_system_settings
from app.models import Alert

logger = logging.getLogger(__name__)


class Notifier:
    """Local log + optional webhook; 5-minute dedupe by default."""

    def __init__(self) -> None:
        self._last_sent: dict[str, float] = {}
        self._deferred: dict[asyncio.Task, list[dict[str, Any]]] = {}
        self._daily_task: Optional[asyncio.Task] = None
        self._running = False

    async def start(self) -> None:
        if self._daily_task and not self._daily_task.done():
            return
        self._running = True
        self._daily_task = asyncio.create_task(self._daily_loop(), name="notifier_daily")

    async def stop(self) -> None:
        self._running = False
        if self._daily_task:
            self._daily_task.cancel()
            try:
                await self._daily_task
            except asyncio.CancelledError:
                pass

    @asynccontextmanager
    async def defer_until_commit(self):
        """Deliver this task's alerts only after its SQLite write transaction succeeds."""
        task = asyncio.current_task()
        if task is None or task in self._deferred:
            yield
            return
        pending = self._deferred[task] = []
        try:
            yield
        finally:
            del self._deferred[task]
        for alert in pending:
            try:
                await self.emit(**alert)
            except Exception:
                logger.exception("Failed to deliver committed alert %s", alert["event_key"])

    async def emit(
        self,
        *,
        event_key: str,
        level: str,
        title: str,
        message: str,
        dedupe_key: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        pending = self._deferred.get(asyncio.current_task())
        if pending is not None:
            pending.append(dict(event_key=event_key, level=level, title=title, message=message,
                                dedupe_key=dedupe_key, payload=payload))
            return
        key = dedupe_key or event_key
        silence = 300
        webhook: str | None = None
        async with SessionLocal() as session:
            settings = await get_system_settings(session)
            silence = int(settings.alert_silence_seconds or 300)
            webhook = settings.alert_webhook_url
            now = time.time()
            last = self._last_sent.get(key)
            if last and now - last < silence:
                return
            self._last_sent[key] = now
            row = Alert(
                event_key=event_key,
                level=level,
                title=title,
                message=message,
                dedupe_key=key,
                payload_json=payload,
                delivered=False,
            )
            session.add(row)
            await session.commit()
            alert_id = row.id

        logger.warning("[%s] %s — %s", level, title, message)
        await self._toast(title, message)
        if webhook:
            delivered = await self._webhook(webhook, level, title, message, payload)
            if delivered:
                async with SessionLocal() as session:
                    alert = await session.get(Alert, alert_id)
                    if alert:
                        alert.delivered = True
                        await session.commit()

    async def _toast(self, title: str, message: str) -> None:
        try:
            # Best-effort Windows toast via powershell; ignore failures on other OS.
            import platform
            import subprocess

            if platform.system() != "Windows":
                return
            safe_title = title.replace("'", "").replace('"', "")[:80]
            safe_msg = message.replace("'", "").replace('"', "")[:200]
            script = (
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
                "ContentType = WindowsRuntime] > $null; "
                "$template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
                "[Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
                f"$template.GetElementsByTagName('text')[0].AppendChild($template.CreateTextNode('{safe_title}')) | Out-Null; "
                f"$template.GetElementsByTagName('text')[1].AppendChild($template.CreateTextNode('{safe_msg}')) | Out-Null; "
                "$toast = [Windows.UI.Notifications.ToastNotification]::new($template); "
                "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('GateAITrader').Show($toast)"
            )
            await asyncio.to_thread(
                subprocess.run,
                ["powershell", "-NoProfile", "-Command", script],
                capture_output=True,
                timeout=5,
            )
        except Exception:  # noqa: BLE001
            pass

    async def _webhook(
        self,
        url: str,
        level: str,
        title: str,
        message: str,
        payload: dict[str, Any] | None,
    ) -> bool:
        try:
            body = {"level": level, "title": title, "message": message, "payload": payload or {}}
            # Alerting must not depend on proxy configuration; a webhook that silently
            # fails is worse than one that reports "unreachable".
            async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
                resp = await client.post(url, json=body)
                return resp.status_code < 400
        except Exception as exc:  # noqa: BLE001
            logger.debug("webhook failed: %s", exc)
            return False

    async def _daily_loop(self) -> None:
        while self._running:
            try:
                now = datetime.now()
                # Sleep until next 08:00 local
                target = now.replace(hour=8, minute=0, second=0, microsecond=0)
                if now >= target:
                    from datetime import timedelta

                    target = target + timedelta(days=1)
                await asyncio.sleep(max(1.0, (target - now).total_seconds()))
                if not self._running:
                    break
                await self._send_daily_report()
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                logger.debug("daily report error: %s", exc)
                await asyncio.sleep(60)

    async def _send_daily_report(self) -> None:
        from sqlalchemy import func

        from app.models import AuditLog, Position, TradeOrder

        async with SessionLocal() as session:
            settings = await get_system_settings(session)
            from app.core.pnl import settings_day_start

            today = settings_day_start(settings)
            pnl = await session.scalar(
                select(func.coalesce(func.sum(TradeOrder.realized_pnl), 0)).where(
                    TradeOrder.created_at >= today
                )
            )
            positions = (
                await session.scalars(select(Position).where(Position.status.in_(["OPEN", "OPENING"])))
            ).all()
            rejects = await session.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(AuditLog.created_at >= today, AuditLog.final_action == "RISK_REJECTED")
            )
            alerts = await session.scalar(
                select(func.count()).select_from(Alert).where(Alert.created_at >= today)
            )
            msg = (
                f"权益={settings.account_equity_usdt} 当日PnL={pnl} "
                f"持仓={len(positions)} 拒单={rejects} 告警={alerts}"
            )
        await self.emit(
            event_key="DAILY_REPORT",
            level="P2",
            title="每日权益报告",
            message=msg,
            dedupe_key=f"daily:{utcnow().date()}",
        )


notifier = Notifier()
