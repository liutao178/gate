from __future__ import annotations

import asyncio
import logging
import time
import uuid
from decimal import Decimal
from typing import Any, Optional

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
                await self._poll_marks_once()
            except Exception as exc:  # noqa: BLE001
                logger.debug("stop_monitor rest error: %s", exc)
            await asyncio.sleep(1.0)

    async def _poll_marks_once(self) -> None:
        """One REST mark refresh for every symbol that has a hard stop.

        `get_positions()` returns every contract at once, so it is fetched ONCE per pass: the old
        code called it inside the per-symbol loop, i.e. one signed request per symbol per second.
        """
        async with SessionLocal() as session:
            settings = await get_system_settings(session)
            symbols = {s.symbol for s in bus.hard_stops.values()}
            if not symbols:
                return
            if settings.execution_mode == "DRY_RUN" or settings.mock_market:
                # Use bus marks as REST stand-in
                for sym in symbols:
                    if sym in bus.latest_marks:
                        self._rest_marks[sym] = bus.latest_marks[sym]
                return
            positions: list[dict[str, Any]] = []
            try:
                positions = await gate_client.get_positions(settings)
            except Exception as exc:  # noqa: BLE001 - the bus mark below still gives a floor
                logger.debug("stop rest poll positions: %s", exc)
            for sym in symbols:
                # Last known price first; the exchange mark is only consulted when it is available.
                px = bus.latest_marks.get(sym) or bus.latest_prices.get(sym)
                if px is not None:
                    self._rest_marks[sym] = Decimal(str(px))
                for p in positions:
                    if p.get("symbol") == sym and p.get("raw"):
                        raw = p["raw"]
                        mark = raw.get("mark_price") or raw.get("last_close")
                        if mark:
                            self._rest_marks[sym] = Decimal(str(mark))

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
