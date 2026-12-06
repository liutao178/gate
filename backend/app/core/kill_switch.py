"""Kill-switch exchange side: cancel *entry* orders on the exchange, not only in the local DB.

Protective orders are never touched: reduce-only orders and price (conditional) orders stay so that open
positions keep their exchange-side SL/TP.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy import select

from app.core.gate_client import GateClient, gate_client
from app.core.notifier import notifier
from app.core.position_closer import CLOSE_CHANNELS
from app.models import TradeOrder

log = logging.getLogger(__name__)

OPEN_LOCAL = ["CREATED", "SUBMITTING", "ACKNOWLEDGED", "PARTIALLY_FILLED", "OPEN", "NEW"]


async def cancel_entry_orders(session: Any, settings: Any) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "remote_canceled": 0,
        "remote_failed": 0,
        "foreign_skipped": 0,
        "local_canceled": 0,
        "local_unknown": 0,
        "failed_order_ids": [],
        "error": None,
    }
    now = datetime.utcnow()
    local = (
        await session.scalars(
            select(TradeOrder).where(
                TradeOrder.status.in_(OPEN_LOCAL),
                TradeOrder.exec_channel.notin_(list(CLOSE_CHANNELS)),
            )
        )
    ).all()

    if settings.execution_mode == "DRY_RUN":
        for o in local:
            o.status = "CANCELED"
            o.cancel_reason = "KILL_SWITCH"
            o.finished_at = now
            summary["local_canceled"] += 1
        return summary

    try:
        remote = await gate_client.list_open_orders(settings)
    except Exception as exc:  # noqa: BLE001
        summary["error"] = f"list_open_orders_failed:{exc}"
        await notifier.emit(
            event_key="KILL_SWITCH_CANCEL_FAILED",
            level="P0",
            title="熄火开关：无法查询交易所挂单",
            message=f"{exc}；本地订单状态未改动，请手动在交易所撤单",
            dedupe_key="ks-list-failed",
        )
        return summary

    canceled_ids: set[str] = set()
    failed_ids: set[str] = set()
    remote_texts: dict[str, str] = {}
    for o in remote:
        oid = str(o.get("id") or "")
        text = str(o.get("text") or "")
        remote_texts[oid] = text
        if o.get("is_reduce_only") or o.get("reduce_only"):
            continue  # protective / closing: keep
        if not text.startswith("t-"):
            summary["foreign_skipped"] += 1  # not ours: never cancel manual orders
            continue
        try:
            res = await gate_client.cancel_order(settings, text, exchange_order_id=oid)
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "message": str(exc)}
        if res.get("ok"):
            canceled_ids.add(oid)
            summary["remote_canceled"] += 1
        else:
            failed_ids.add(oid)
            summary["remote_failed"] += 1
            summary["failed_order_ids"].append(oid)

    remote_ids = set(remote_texts)
    remote_text_to_id = {t: i for i, t in remote_texts.items() if t}
    for o in local:
        oid = o.exchange_order_id or remote_text_to_id.get(GateClient._gate_text(o.client_order_id))
        if oid and str(oid) in failed_ids:
            o.status = "UNKNOWN"
            o.last_error_code = "KILL_SWITCH_CANCEL_FAILED"
            summary["local_unknown"] += 1
            continue
        if (
            not oid
            and o.status == "SUBMITTING"
            and o.submitted_at
            and (now - o.submitted_at).total_seconds() < 30
        ):
            continue  # request may still be in flight; the Reconciler resolves it
        if oid and str(oid) in remote_ids and str(oid) not in canceled_ids:
            continue  # still open on the exchange and not ours to cancel (e.g. reduce-only)
        o.status = "CANCELED"
        o.cancel_reason = "KILL_SWITCH"
        o.finished_at = now
        summary["local_canceled"] += 1

    if summary["remote_failed"]:
        await notifier.emit(
            event_key="KILL_SWITCH_CANCEL_FAILED",
            level="P0",
            title="熄火开关：部分挂单撤销失败",
            message=f"未撤销 {summary['failed_order_ids']}，请立即在交易所手动撤单",
            dedupe_key="ks-cancel-failed",
        )
    return summary
