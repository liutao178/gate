"""G-22: state-changing `/api/*` calls need `X-Local-Token`; reads stay open.

The server listens on 127.0.0.1, but the local machine is still shared: any process — or a page
reaching 127.0.0.1 through DNS rebinding — could otherwise call `kill-switch`, close a position, or
`PUT /api/settings` to switch to LIVE. Reads stay open because the dashboard and the SSE stream
depend on them and `EventSource` cannot send headers.
"""
from __future__ import annotations

from pathlib import Path

from app.core import local_auth


def test_writes_under_api_need_a_token() -> None:
    assert local_auth.needs_token("POST", "/api/trading/kill-switch") is True
    assert local_auth.needs_token("DELETE", "/api/strategies/3") is True
    assert local_auth.needs_token("PUT", "/api/settings") is True


def test_reads_and_non_api_paths_stay_open() -> None:
    assert local_auth.needs_token("GET", "/api/trading/overview") is False
    assert local_auth.needs_token("GET", "/api/stream") is False, "EventSource cannot set headers"
    assert local_auth.needs_token("GET", "/health/ready") is False
    assert local_auth.needs_token("POST", "/health/live") is False


def test_self_authenticating_endpoints_keep_their_own_auth() -> None:
    assert local_auth.needs_token("POST", "/api/news/webhook/ingest") is False
    assert local_auth.needs_token("POST", "/api/news/feed/manual") is False


def test_token_file_is_created_once_and_matches(monkeypatch, tmp_path: Path) -> None:
    token_file = tmp_path / "api.token"
    monkeypatch.setattr(local_auth, "token_path", lambda: token_file)

    first = local_auth.get_token()
    second = local_auth.get_token()

    assert first and first == second, "the token must be stable, never silently regenerated"
    assert token_file.read_text(encoding="utf-8").strip() == first
    assert local_auth.token_matches(first) is True
    assert local_auth.token_matches("wrong") is False
    assert local_auth.token_matches(None) is False
    assert local_auth.token_matches("") is False
