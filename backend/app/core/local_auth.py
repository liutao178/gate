"""Local API token for state-changing requests (G-22).

The server binds to 127.0.0.1, so nothing remote can reach it — but the *local* machine is still
shared: any process, and any page that reaches 127.0.0.1 through DNS rebinding, could otherwise call
`POST /api/trading/kill-switch`, close a live position, or `PUT /api/settings` to switch the
execution mode to LIVE.

Only **writes** are gated. Reads stay open because the Dashboard and the SSE stream must keep
working, and `EventSource` cannot send custom headers. The token lives in the app-data directory
(`%LOCALAPPDATA%\\gate-ai-trader\\api.token`), is generated once, and is never rotated silently.
"""
from __future__ import annotations

import hmac
import os
import secrets
from pathlib import Path

from app.config import get_settings

TOKEN_HEADER = "X-Local-Token"
_WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
# These endpoints authenticate themselves (HMAC webhook / per-request manual token).
_EXEMPT_PREFIXES = ("/api/news/webhook/", "/api/news/feed/manual")


def token_path() -> Path:
    return get_settings().resolve_app_data_dir() / "api.token"


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def get_token() -> str:
    """Return the token, creating it on first use. Never regenerated silently."""
    path = token_path()
    token = _read(path)
    if token:
        return token
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    path.write_text(token, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:  # pragma: no cover - Windows does not really honour it
        pass
    return token


def token_matches(supplied: str | None) -> bool:
    expected = get_token()
    return bool(supplied) and hmac.compare_digest(str(supplied), expected)


def needs_token(method: str, path: str) -> bool:
    """True for the API calls that change state (and are not self-authenticating)."""
    if method.upper() not in _WRITE_METHODS:
        return False
    if not path.startswith("/api/"):
        return False
    return not any(path.startswith(prefix) for prefix in _EXEMPT_PREFIXES)
