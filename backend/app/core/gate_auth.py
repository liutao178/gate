from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any
from urllib.parse import urlencode, urlparse


def split_base_url(base_url: str) -> tuple[str, str]:
    """Return (host_root, api_prefix) e.g. ('https://api.gateio.ws', '/api/v4')."""
    raw = (base_url or "").rstrip("/")
    if not raw:
        return "https://api.gateio.ws", "/api/v4"
    parsed = urlparse(raw)
    root = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/") or "/api/v4"
    if not path.startswith("/api/"):
        path = "/api/v4"
    return root, path


def gen_sign(
    secret: str,
    method: str,
    request_path: str,
    query_string: str = "",
    body: str = "",
    timestamp: str | None = None,
) -> dict[str, str]:
    """Gate API v4 HMAC-SHA512 signature headers."""
    ts = timestamp or str(int(time.time()))
    hashed_payload = hashlib.sha512((body or "").encode("utf-8")).hexdigest()
    sign_string = f"{method.upper()}\n{request_path}\n{query_string or ''}\n{hashed_payload}\n{ts}"
    sign = hmac.new(secret.encode("utf-8"), sign_string.encode("utf-8"), hashlib.sha512).hexdigest()
    return {"Timestamp": ts, "SIGN": sign}


def build_query(params: dict[str, Any] | None) -> str:
    if not params:
        return ""
    # Keep insertion order; values as plain strings without extra encoding quirks for sign
    parts = []
    for k, v in params.items():
        if v is None:
            continue
        parts.append(f"{k}={v}")
    return "&".join(parts)


def encode_query(params: dict[str, Any] | None) -> str:
    if not params:
        return ""
    return urlencode({k: v for k, v in params.items() if v is not None})
