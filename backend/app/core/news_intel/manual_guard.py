from __future__ import annotations

import secrets
import time
from collections import deque
from dataclasses import dataclass
from typing import Deque
from urllib.parse import urlparse


@dataclass
class ManualAuthResult:
    ok: bool
    error_code: str | None = None
    message: str | None = None


class ManualGuard:
    """Local console feed auth: token + Origin + rate limit (v1.0.8 §5.9)."""

    def __init__(self) -> None:
        self._hits: Deque[float] = deque()

    def generate_token(self) -> str:
        return secrets.token_hex(24)

    def check_rate(self, rate_per_min: int) -> bool:
        now = time.time()
        while self._hits and now - self._hits[0] > 60.0:
            self._hits.popleft()
        if len(self._hits) >= max(1, int(rate_per_min)):
            return False
        self._hits.append(now)
        return True

    def verify(
        self,
        *,
        configured_token: str | None,
        provided_token: str | None,
        origin: str | None,
        rate_per_min: int = 10,
    ) -> ManualAuthResult:
        if not configured_token:
            return ManualAuthResult(False, "NEWS_MANUAL_AUTH_REQUIRED", "manual_token not configured")
        if not provided_token or not secrets.compare_digest(str(configured_token), str(provided_token)):
            return ManualAuthResult(False, "NEWS_MANUAL_AUTH_REQUIRED", "missing or invalid X-NewsIntel-Local-Token")
        if origin:
            try:
                host = (urlparse(origin).hostname or "").lower()
            except Exception:
                host = ""
            if host not in {"127.0.0.1", "localhost"}:
                return ManualAuthResult(False, "NEWS_MANUAL_ORIGIN_DENIED", f"origin not local: {origin}")
        if not self.check_rate(rate_per_min):
            return ManualAuthResult(False, "NEWS_MANUAL_RATE_LIMIT", f">{rate_per_min}/min exceeded")
        return ManualAuthResult(True)


manual_guard = ManualGuard()
