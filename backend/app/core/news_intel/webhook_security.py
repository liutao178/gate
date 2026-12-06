from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections import deque
from dataclasses import dataclass
from typing import Deque, Optional


@dataclass
class WebhookAuthResult:
    ok: bool
    error_code: str | None = None
    message: str | None = None


class WebhookGuard:
    """HMAC-SHA256 + timestamp skew + nonce replay + simple rate limit."""

    def __init__(self) -> None:
        self._nonces: dict[str, float] = {}
        self._hits: Deque[float] = deque()

    def generate_secret(self) -> str:
        return secrets.token_hex(32)

    def _prune(self, now: float, nonce_ttl: float = 600.0) -> None:
        dead = [k for k, ts in self._nonces.items() if now - ts > nonce_ttl]
        for k in dead:
            self._nonces.pop(k, None)
        while self._hits and now - self._hits[0] > 60.0:
            self._hits.popleft()

    def check_rate(self, rate_per_min: int) -> bool:
        now = time.time()
        self._prune(now)
        if len(self._hits) >= max(1, int(rate_per_min)):
            return False
        self._hits.append(now)
        return True

    def verify(
        self,
        *,
        secret: str | None,
        body: bytes,
        signature: str | None,
        timestamp: str | None,
        nonce: str | None,
        max_skew_sec: int = 300,
        require_secret: bool = False,
    ) -> WebhookAuthResult:
        now = time.time()
        self._prune(now)

        if not secret:
            if require_secret:
                return WebhookAuthResult(False, "WEBHOOK_SECRET_MISSING", "webhook_secret not configured")
            # local unsigned allowed when secret unset
            return WebhookAuthResult(True)

        if not signature or not timestamp or not nonce:
            return WebhookAuthResult(
                False,
                "WEBHOOK_HEADERS_MISSING",
                "need X-NewsIntel-Signature / Timestamp / Nonce",
            )
        try:
            ts = float(timestamp)
        except ValueError:
            return WebhookAuthResult(False, "WEBHOOK_TIMESTAMP_INVALID", "timestamp must be unix seconds")
        if abs(now - ts) > max_skew_sec:
            return WebhookAuthResult(False, "WEBHOOK_TIMESTAMP_SKEW", "timestamp outside ±5 minutes")

        if nonce in self._nonces:
            return WebhookAuthResult(False, "WEBHOOK_NONCE_REPLAY", "nonce already used")
        if len(nonce) > 128:
            return WebhookAuthResult(False, "WEBHOOK_NONCE_INVALID", "nonce too long")

        payload = f"{timestamp}.{nonce}.".encode("utf-8") + body
        digest = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
        # accept raw hex or sha256=<hex>
        sig = signature.strip()
        if sig.lower().startswith("sha256="):
            sig = sig.split("=", 1)[1].strip()
        if not hmac.compare_digest(digest, sig):
            return WebhookAuthResult(False, "WEBHOOK_SIGNATURE_INVALID", "HMAC mismatch")

        self._nonces[nonce] = now
        return WebhookAuthResult(True)


webhook_guard = WebhookGuard()
