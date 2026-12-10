"""Server-Sent Events stream for the dashboard.

Replaces the two independent 5-second `setInterval` loops the UI used to run (App shell +
Dashboard page), which polled `/api/trading/overview` twice per tick and, on Testnet/Live,
hit Gate's signed account endpoint on every one of them.

Design notes:

* One long-lived connection per tab. The browser's `EventSource` reconnects on its own, so
  the frontend needs no retry logic.
* A full snapshot is pushed on connect, whenever the in-memory signature changes (kill
  switch, reconcile failure, liq level, …), and at least every `SNAPSHOT_INTERVAL` seconds
  so stale DB-derived counters still converge.
* Between those, nothing is sent. `build_overview()` runs at most once per interval per
  client instead of twice per 5s, and the exchange equity read is cached in `snapshot.py`.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, AsyncIterator

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from app.core.snapshot import build_overview, build_ready, status_signature
from app.core.shared_bus import bus
from app.database import SessionLocal

router = APIRouter(prefix="/api", tags=["stream"])

SNAPSHOT_INTERVAL = 5.0  # seconds between unconditional full snapshots
TICK = 1.0  # how often the cheap signature is re-checked
HEARTBEAT_INTERVAL = 20.0  # comment frame so intermediaries don't drop an idle connection


def _frame(event: str, data: dict[str, Any]) -> str:
    payload = json.dumps(data, ensure_ascii=False, default=str)
    return f"event: {event}\ndata: {payload}\n\n"


async def _event_source(request: Request) -> AsyncIterator[str]:
    last_snapshot = 0.0
    last_heartbeat = 0.0
    last_sig: tuple[Any, ...] | None = None

    # EventSource treats the connection as open once headers arrive; the first frame follows
    # immediately so the UI never renders an empty dashboard.
    yield ": connected\n\n"

    while True:
        if await request.is_disconnected():
            return

        now = time.time()
        sig = status_signature()
        # Push when something the operator must see changed, or on the slow interval.
        if sig != last_sig or now - last_snapshot >= SNAPSHOT_INTERVAL:
            try:
                async with SessionLocal() as session:
                    overview = await build_overview(session)
                    ready = await build_ready(session)
                yield _frame("snapshot", {"overview": overview, "ready": ready})
                last_snapshot = now
                last_sig = sig
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one bad snapshot must not kill the stream
                yield _frame("error", {"message": f"{type(exc).__name__}: {exc}"})
        elif now - last_heartbeat >= HEARTBEAT_INTERVAL:
            yield ": keep-alive\n\n"
            last_heartbeat = now

        await asyncio.sleep(TICK)


@router.get("/stream")
async def stream(request: Request) -> StreamingResponse:
    """SSE endpoint: `snapshot` events carry `{overview, ready}`."""
    bus.touch_watchdog()
    return StreamingResponse(
        _event_source(request),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
