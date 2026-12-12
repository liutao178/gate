from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any, Optional

import httpx

from app.core.clock import utcfromtimestamp

logger = logging.getLogger(__name__)


class TimeSync:
    """Track exchange server time offset. Refuse start if skew > 30s."""

    def __init__(self) -> None:
        self.offset_ms: float = 0.0
        self.last_check_at: float = 0.0
        self.last_error: Optional[str] = None
        self.ok: bool = True
        # Monotonic anchor set at each successful sync (v1.0.8 §5.8)
        self._anchor_mono: float | None = None
        self._anchor_server_ms: float | None = None

    def skew_tier(self) -> str:
        """NORMAL (<5s) | MONOTONIC (5–30s) | CRITICAL (>30s)."""
        if self.last_check_at <= 0:
            return "NORMAL"
        a = abs(self.offset_ms)
        if a > 30_000:
            return "CRITICAL"
        if a >= 5_000:
            return "MONOTONIC"
        return "NORMAL"

    def now(self) -> datetime:
        """Exchange-aligned UTC datetime (naive UTC for SQLite consistency).

        5–30s skew: derive from monotonic clock + last calibration anchor so wall-clock
        jumps/NTP slews cannot shift window boundaries mid-flight.
        """
        if (
            self.skew_tier() == "MONOTONIC"
            and self._anchor_mono is not None
            and self._anchor_server_ms is not None
        ):
            elapsed_ms = (time.monotonic() - self._anchor_mono) * 1000.0
            server_ms = self._anchor_server_ms + elapsed_ms
            return utcfromtimestamp(server_ms / 1000.0)
        server_ms = time.time() * 1000 - self.offset_ms
        return utcfromtimestamp(server_ms / 1000.0)

    def skew_critical(self, threshold_ms: float = 30_000) -> bool:
        return abs(self.offset_ms) > threshold_ms and self.last_check_at > 0

    async def sync(self, base_url: str | None = None) -> dict[str, Any]:
        """Fetch Gate server time (public). Offset = local_ms - server_ms."""
        url = (base_url or "https://api.gateio.ws/api/v4").rstrip("/")
        # Gate: GET /spot/time returns {"server_time": <ms>}
        endpoints = [
            f"{url}/spot/time",
            "https://api.gateio.ws/api/v4/spot/time",
        ]
        last_exc: Exception | None = None
        for ep in endpoints:
            try:
                local_before = time.time() * 1000
                # Clock skew must be measured against the exchange directly, never through a
                # system proxy — the proxy would add its own latency and can fail outright
                # when NO_PROXY contains IPv6 forms httpx can't parse (e.g. `[::1]`).
                async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
                    resp = await client.get(ep)
                    resp.raise_for_status()
                    data = resp.json()
                local_after = time.time() * 1000
                server_ms = float(data.get("server_time") or data.get("serverTime") or 0)
                if server_ms <= 0:
                    raise RuntimeError("empty server_time")
                local_ms = (local_before + local_after) / 2
                self.offset_ms = local_ms - server_ms
                self.last_check_at = time.time()
                self._anchor_mono = time.monotonic()
                self._anchor_server_ms = server_ms
                self.last_error = None
                abs_skew = abs(self.offset_ms)
                if abs_skew > 30_000:
                    self.ok = False
                    return {
                        "ok": False,
                        "offset_ms": self.offset_ms,
                        "error": f"clock skew {abs_skew:.0f}ms > 30s — refuse start",
                        "severity": "CRITICAL",
                    }
                warn = abs_skew > 5_000
                self.ok = True
                return {
                    "ok": True,
                    "offset_ms": self.offset_ms,
                    "warn": warn,
                    "severity": "WARN" if warn else "OK",
                    "error": f"clock skew {abs_skew:.0f}ms > 5s" if warn else None,
                }
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                continue
        self.last_error = str(last_exc) if last_exc else "time sync failed"
        # Soft-fail for Dry-Run / offline: mark warn but allow with offset 0
        self.offset_ms = 0.0
        self.last_check_at = time.time()
        self.ok = True
        logger.warning("time_sync failed: %s — using offset 0", self.last_error)
        return {
            "ok": True,
            "offset_ms": 0.0,
            "warn": True,
            "severity": "DEGRADED",
            "error": self.last_error,
        }

    def needs_refresh(self, interval_sec: float = 3600) -> bool:
        return time.time() - self.last_check_at > interval_sec

    def snapshot(self) -> dict[str, Any]:
        return {
            "skew_tier": self.skew_tier(),
            "offset_ms": self.offset_ms,
            "last_check_at": self.last_check_at,
            "ok": self.ok,
            "error": self.last_error,
        }


time_sync = TimeSync()
