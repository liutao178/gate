"""SSE stream + shared snapshot builders.

Two things matter here:

1. `build_overview` / `build_ready` must not hit the exchange on every call — the stream
   pushes at least once per `SNAPSHOT_INTERVAL`, and before the cache existed every push
   on Testnet/Live cost a signed `GET /futures/usdt/accounts`.
2. `status_signature()` must actually change when operator-visible state changes, otherwise
   a kill switch or reconcile failure would sit invisible until the next slow snapshot.
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core import snapshot as snap_mod
from app.core.shared_bus import bus
from app.core.snapshot import build_overview, build_ready, reset_equity_cache, status_signature
from app.models import AuditLog, Base, SystemSetting


@pytest.fixture(autouse=True)
def clean() -> Any:
    bus.reset()
    reset_equity_cache()
    yield
    bus.reset()
    reset_equity_cache()


async def _session() -> Any:
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    return engine, Session


@pytest.mark.asyncio
async def test_overview_shape_is_stable():
    engine, Session = await _session()
    try:
        async with Session() as s:
            s.add(SystemSetting(execution_mode="DRY_RUN", mock_market=True))
            await s.commit()
            data = await build_overview(s)

        # Fields the dashboard and the SSE payload both depend on
        for key in (
            "account_equity_usdt",
            "trading_ready",
            "boot_stage",
            "execution_mode",
            "kill_switch",
            "reconcile_ok",
            "positions",
            "channels",
            "news_intel",
            "poll_interval_seconds",
        ):
            assert key in data, key
        assert data["positions"] == []
        assert data["execution_mode"] == "DRY_RUN"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_ready_shape_is_stable():
    engine, Session = await _session()
    try:
        async with Session() as s:
            s.add(SystemSetting(execution_mode="DRY_RUN", mock_market=True))
            await s.commit()
            data = await build_ready(s)

        for key in ("trading_ready", "boot_stage", "kill_switch", "gate", "channels"):
            assert key in data, key
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_overview_ships_recent_decisions_for_the_event_feed():
    """The event feed shows what became of a signal (`AI_REJECTED` / `RISK_REJECTED` / ...).

    Those outcomes only exist in `audit_logs`, so the snapshot carries the newest 20 rows,
    newest first, with an epoch timestamp the UI can match against the in-memory event feed.
    """
    engine, Session = await _session()
    try:
        async with Session() as s:
            s.add(SystemSetting(execution_mode="DRY_RUN", mock_market=True))
            for i in range(25):
                s.add(AuditLog(symbol="ETH_USDT", final_action=f"ACTION_{i}", ai_reasoning="x" * 500))
            await s.commit()

            data = await build_overview(s)

        decisions = data["recent_decisions"]
        assert len(decisions) == 20
        assert decisions[0]["final_action"] == "ACTION_24"  # newest first
        assert decisions[-1]["final_action"] == "ACTION_5"
        assert decisions[0]["symbol"] == "ETH_USDT"
        assert decisions[0]["ts"] > 0
        assert len(decisions[0]["ai_reasoning"]) == 200  # truncated, not a full prompt dump
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_exchange_equity_is_cached(monkeypatch: pytest.MonkeyPatch):
    """On Testnet/Live, repeated snapshots must not re-sign an account request each time."""
    engine, Session = await _session()
    calls = {"n": 0}

    async def fake_equity(settings: Any) -> Decimal:
        calls["n"] += 1
        return Decimal("12345")

    try:
        async with Session() as s:
            settings = SystemSetting(execution_mode="TESTNET", mock_market=False)
            s.add(settings)
            await s.commit()

            from app.core import gate_client as gc_mod

            monkeypatch.setattr(gc_mod.gate_client, "status", "VERIFIED")
            monkeypatch.setattr(gc_mod.gate_client, "get_equity", fake_equity)

            for _ in range(5):
                data = await build_overview(s)
            assert data["account_equity_usdt"] == "12345"
            assert calls["n"] == 1, f"expected one exchange read, got {calls['n']}"

            # After the TTL the value is refreshed
            monkeypatch.setattr(snap_mod, "EQUITY_TTL_SECONDS", 0.0)
            await build_overview(s)
            assert calls["n"] == 2
    finally:
        await engine.dispose()


def test_status_signature_tracks_operator_visible_state():
    base = status_signature()

    bus.trading_ready = not bus.trading_ready
    assert status_signature() != base
    bus.reset()

    bus.reconcile_ok = not bus.reconcile_ok
    assert status_signature() != base
    bus.reset()

    bus.liq_level = "WARN"
    assert status_signature() != base
    bus.reset()

    bus.news_intel["phase"] = "ACTIVE"
    assert status_signature() != base
    bus.reset()

    # Unrelated price churn must NOT trigger a push
    bus.set_price("BTC_USDT", Decimal("99999"))
    assert status_signature() == base


class _FakeRequest:
    """Disconnects after `limit` polls so the generator terminates."""

    def __init__(self, limit: int = 3) -> None:
        self.polls = 0
        self.limit = limit

    async def is_disconnected(self) -> bool:
        self.polls += 1
        return self.polls > self.limit


@pytest.mark.asyncio
async def test_event_source_emits_connected_then_snapshot(monkeypatch: pytest.MonkeyPatch):
    """The stream must open with a hello comment and a full snapshot frame."""
    from app.api import stream as stream_mod

    engine, Session = await _session()
    try:
        async with Session() as s:
            s.add(SystemSetting(execution_mode="DRY_RUN", mock_market=True))
            await s.commit()

        monkeypatch.setattr(stream_mod, "SessionLocal", Session)
        monkeypatch.setattr(stream_mod, "TICK", 0.0)

        gen = stream_mod._event_source(_FakeRequest(limit=2))
        try:
            hello = await gen.__anext__()
            assert hello == ": connected\n\n"

            frame = await gen.__anext__()
            assert frame.startswith("event: snapshot\n"), frame[:80]
            payload = json.loads(frame.split("data: ", 1)[1].strip())
            assert set(payload) == {"overview", "ready"}
            assert "positions" in payload["overview"]
            assert "gate" in payload["ready"]
        finally:
            await gen.aclose()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_event_source_pushes_immediately_when_state_changes(monkeypatch: pytest.MonkeyPatch):
    """A kill-switch / reconcile flip must not wait for the slow interval."""
    from app.api import stream as stream_mod

    engine, Session = await _session()
    try:
        async with Session() as s:
            s.add(SystemSetting(execution_mode="DRY_RUN", mock_market=True))
            await s.commit()

        monkeypatch.setattr(stream_mod, "SessionLocal", Session)
        monkeypatch.setattr(stream_mod, "TICK", 0.0)
        # Long interval: only a signature change can produce a second frame
        monkeypatch.setattr(stream_mod, "SNAPSHOT_INTERVAL", 3600.0)

        gen = stream_mod._event_source(_FakeRequest(limit=5))
        try:
            await gen.__anext__()  # hello
            first = await gen.__anext__()
            assert first.startswith("event: snapshot")

            bus.reconcile_ok = not bus.reconcile_ok  # operator-visible change
            second = await gen.__anext__()
            assert second.startswith("event: snapshot")
        finally:
            await gen.aclose()
    finally:
        await engine.dispose()
