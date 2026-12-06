from __future__ import annotations

import asyncio
import logging
import time
import uuid
from decimal import Decimal
from typing import Optional

from app.core.gate_client import gate_client
from app.core.shared_bus import MarketEvent, bus
from app.database import SessionLocal, get_system_settings

logger = logging.getLogger(__name__)


class StopMonitor:
    """Dual-channel local stop: WS/bus marks + independent REST poll; most conservative wins."""

    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._rest_task: Optional[asyncio.Task] = None
        self._running = False
        self._rest_marks: dict[str, Decimal] = {}

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._running = True
        self._task = asyncio.create_task(self._run(), name="stop_monitor")
        self._rest_task = asyncio.create_task(self._rest_poll(), name="stop_monitor_rest")

    async def stop(self) -> None:
        self._running = False
        for t in (self._task, self._rest_task):
            if t:
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass

    async def _rest_poll(self) -> None:
        while self._running:
            try:
                async with SessionLocal() as session:
                    settings = await get_system_settings(session)
                    symbols = {s.symbol for s in bus.hard_stops.values()}
                    if not symbols:
                        await asyncio.sleep(1.0)
                        continue
                    if settings.execution_mode == "DRY_RUN" or settings.mock_market:
                        # Use bus marks as REST stand-in
                        for sym in symbols:
                            if sym in bus.latest_marks:
                                self._rest_marks[sym] = bus.latest_marks[sym]
                    else:
                        for sym in symbols:
                            try:
                                meta = await gate_client.get_market_meta(sym, settings=settings)
                                # mark_price may not be in meta; fall back to last known
                                px = bus.latest_marks.get(sym) or bus.latest_prices.get(sym)
                                # Prefer ticker via public contracts last if available
                                if px is not None:
                                    self._rest_marks[sym] = Decimal(str(px))
                                # Try positions mark
                                positions = await gate_client.get_positions(settings)
                                for p in positions:
                                    if p.get("symbol") == sym and p.get("raw"):
                                        raw = p["raw"]
                                        mark = raw.get("mark_price") or raw.get("last_close")
                                        if mark:
                                            self._rest_marks[sym] = Decimal(str(mark))
                            except Exception as exc:  # noqa: BLE001
                                logger.debug("stop rest poll %s: %s", sym, exc)
            except Exception as exc:  # noqa: BLE001
                logger.debug("stop_monitor rest error: %s", exc)
            await asyncio.sleep(1.0)

    def _conservative_mark(self, symbol: str, side: str) -> Optional[Decimal]:
        candidates: list[Decimal] = []
        for src in (bus.latest_marks.get(symbol), bus.latest_prices.get(symbol), self._rest_marks.get(symbol)):
            if src is not None:
                candidates.append(Decimal(src))
        if not candidates:
            return None
        # Most conservative: LONG stop cares about lowest mark; SHORT about highest
        if side == "LONG":
            return min(candidates)
        return max(candidates)

    def scan_once(self, now: Optional[float] = None) -> int:
        """One pass over registered hard stops; emits STOP events for SL / TP hits. Returns #events."""
        now = now if now is not None else time.time()
        emitted = 0
        for stop in list(bus.hard_stops.values()):
            if stop.one_shot:
                continue
            mark = self._conservative_mark(stop.symbol, stop.side)
            if mark is None:
                continue
            reason: Optional[str] = None
            if stop.side == "LONG" and mark <= stop.stop_price:
                reason = "STOP_LOSS"
            elif stop.side == "SHORT" and mark >= stop.stop_price:
                reason = "STOP_LOSS"
            elif stop.take_profit is not None:
                # conservative mark = lowest for LONG / highest for SHORT, so TP only fires when
                # every price source agrees the target was reached (guards against a single bad tick).
                if stop.side == "LONG" and mark >= stop.take_profit:
                    reason = "TAKE_PROFIT"
                elif stop.side == "SHORT" and mark <= stop.take_profit:
                    reason = "TAKE_PROFIT"
            if reason is None:
                continue
            stop.one_shot = True
            emitted += 1
            bus.push_event(
                MarketEvent(
                    event_id=uuid.uuid4().hex,
                    event_type="STOP",
                    symbol=stop.symbol,
                    market_type="futures",
                    timeframe="15m",
                    strategy_id=None,
                    strategy_version=None,
                    exchange_event_time=now,
                    received_at=now,
                    snapshot={
                        "position_id": stop.position_id,
                        "stop_price": str(stop.stop_price),
                        "take_profit": str(stop.take_profit) if stop.take_profit is not None else None,
                        "reason": reason,
                        "mark": str(mark),
                        "version": stop.version,
                    },
                    source="LOCAL_TP" if reason == "TAKE_PROFIT" else "LOCAL_STOP",
                ),
                dedupe_key=f"stop:{stop.position_id}:{reason}:{stop.stop_price}:{stop.version}",
            )
        return emitted

    async def _run(self) -> None:
        while self._running:
            try:
                self.scan_once()
            except Exception as exc:  # noqa: BLE001 - the monitor must never die
                logger.exception("stop_monitor scan failed: %s", exc)
            await asyncio.sleep(0.2)


stop_monitor = StopMonitor()
