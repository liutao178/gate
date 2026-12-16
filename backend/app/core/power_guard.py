from __future__ import annotations

import asyncio
import ctypes
import logging
import sys
import time
from contextlib import asynccontextmanager, suppress

from app.core.gate_client import gate_client
from app.core.market_feed import market_feed
from app.core.private_feed import private_feed
from app.core.reconciler import reconciler
from app.core.shared_bus import bus
from app.database import SessionLocal, get_system_settings

logger = logging.getLogger(__name__)
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 1


def _execution_state(flags: int) -> int:
    if sys.platform != "win32":
        return 0
    try:
        setter = ctypes.windll.kernel32.SetThreadExecutionState
        setter.argtypes = [ctypes.c_uint32]
        setter.restype = ctypes.c_uint32
        previous = setter(flags)
        if not previous:
            logger.warning("Windows rejected execution state request")
        return previous
    except (AttributeError, OSError):
        logger.exception("Cannot set Windows execution state")
        return 0


async def _check_resume() -> bool:
    if bus.resume_stage == "RECONNECT":
        await market_feed.resume()
        await private_feed.stop()
        await private_feed.start()
    bus.resume_stage = "CLOCK_AND_AUTH"
    async with SessionLocal() as session:
        settings = await get_system_settings(session)
        mode = settings.execution_mode
        if mode != "DRY_RUN":
            probe = await gate_client.probe_mode_credentials(settings, mode)
            clock = probe.get("time_sync") or {}
            if not probe.get("ok") or not clock.get("ok") or clock.get("severity") not in {"OK", "WARN"}:
                return False
            bus.time_offset_ms = float(clock["offset_ms"])
    bus.resume_stage = "RECONCILE"
    result = await reconciler.run(trigger="RESUME")
    bus.reconcile_ok = bool(result.get("ok"))
    if not result.get("ok"):
        return False
    bus.resume_stage = "MARKET_WARMUP"
    async with SessionLocal() as session:
        current = await get_system_settings(session)
        return bool(
            current.execution_mode == mode
            and not bus.open_blocked_stale_market
            and ((mode == "DRY_RUN" and current.mock_market) or bus.market_source == "gate-ws")
            and bus.kline_backfill.get("done")
        )


async def _tick() -> None:
    now = time.time()
    if not 0 <= now - bus.loop_tick <= 30:
        bus.resume_stage = "RECONNECT"
        logger.warning("Runtime gap %.1fs; blocking new entries", now - bus.loop_tick)
    bus.loop_tick = now
    if not bus.resume_stage:
        return
    try:
        ready = await _check_resume()
    except Exception as exc:
        logger.warning("Resume failed at %s (%s); retrying", bus.resume_stage, type(exc).__name__)
        return
    finished = time.time()
    if 0 <= finished - now <= 30:
        bus.loop_tick = finished
        if ready:
            bus.resume_cutoff = finished
            bus.resume_stage = ""
            logger.info("Resume checks passed")


async def _monitor() -> None:
    while True:
        await asyncio.sleep(10 if bus.resume_stage else 2)
        await _tick()


@asynccontextmanager
async def power_guard():
    previous = _execution_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    bus.sleep_prevented = bool(previous)
    bus.loop_tick = time.time()
    monitor = asyncio.create_task(_monitor(), name="power_guard")
    try:
        yield
    finally:
        if previous:
            _execution_state(previous | ES_CONTINUOUS)
        bus.sleep_prevented = False
        monitor.cancel()
        with suppress(asyncio.CancelledError):
            await monitor
