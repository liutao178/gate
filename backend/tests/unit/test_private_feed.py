"""Private WS callbacks: they must be coroutine functions.

`gate_ws.Connection._read` dispatches with `loop.create_task` **only when the callback is a coroutine
function**; a plain `def` goes to `loop.run_in_executor` (a worker thread), where
`asyncio.create_task` raises `RuntimeError: no running event loop`. Each callback had its own
`try/except` that swallowed it, so the private feed ingested nothing from the day it shipped —
orders stayed UNKNOWN, fills never landed, and event-driven reconcile never ran. The only symptom
was `RuntimeWarning: coroutine '..._ingest_safe' was never awaited`.

Verified against the installed library (`gate_ws/client.py`, `_read`), not just assumed.
"""
from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import Any

import pytest

from app.core import private_feed as pf_mod
from app.core.shared_bus import bus


def test_every_registered_callback_is_a_coroutine_function():
    cbs = pf_mod.build_callbacks(pf_mod.private_feed)

    assert set(cbs) == {"orders", "positions", "usertrades"}
    wrong = [name for name, fn in cbs.items() if not inspect.iscoroutinefunction(fn)]
    assert not wrong, (
        f"{wrong} are plain functions — gate_ws would run them in a thread pool where "
        "asyncio.create_task raises, and the feed silently does nothing"
    )


@pytest.fixture()
def feed_with_recorders():
    feed = pf_mod.PrivateFeed()
    calls: list[Any] = []
    feed._schedule_ingest = lambda kind, result: calls.append(("ingest", kind))  # type: ignore[method-assign]
    feed._schedule_reconcile = lambda symbol, reason: calls.append(("recon", symbol, reason))  # type: ignore[method-assign]
    return feed, calls


async def test_order_update_ingests_and_reconciles(feed_with_recorders):
    feed, calls = feed_with_recorders
    cbs = pf_mod.build_callbacks(feed)

    await cbs["orders"](None, SimpleNamespace(result=[{"contract": "ETH_USDT", "id": "1"}]))

    assert ("ingest", "orders") in calls
    assert ("recon", "ETH_USDT", "orders") in calls
    assert bus.private_ws_status == "CONNECTED"


async def test_usertrade_update_ingests_and_reconciles(feed_with_recorders):
    feed, calls = feed_with_recorders
    cbs = pf_mod.build_callbacks(feed)

    await cbs["usertrades"](None, SimpleNamespace(result={"contract": "BTC_USDT", "id": "9"}))

    assert ("ingest", "usertrades") in calls
    assert ("recon", "BTC_USDT", "usertrades") in calls


async def test_positions_update_only_reconciles(feed_with_recorders):
    feed, calls = feed_with_recorders
    cbs = pf_mod.build_callbacks(feed)

    await cbs["positions"](None, SimpleNamespace(result=[{"contract": "ETH_USDT", "size": 1}]))

    assert ("recon", "ETH_USDT", "positions") in calls
    assert not [c for c in calls if c[0] == "ingest"], "positions carry no order/fill payload"


async def test_subscribe_ack_is_not_treated_as_data(feed_with_recorders):
    """The subscribe acknowledgement arrives on the same channel with no rows."""
    feed, calls = feed_with_recorders
    cbs = pf_mod.build_callbacks(feed)

    await cbs["orders"](None, SimpleNamespace(result={"status": "success"}))

    assert calls == []
    assert bus.private_ws_status == "CONNECTED", "a frame still proves the socket is alive"
