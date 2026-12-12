"""ForexFactory weekly calendar adapter (adapters/economic_calendar.py).

The payload shape is copied from the live endpoint (2026-12-12): `country` is the currency code
("USD"), `date` carries a `-05:00` offset, and `impact` is one of Low / Medium / High / Holiday.

The filtering rules are the point of this adapter — every A window blocks new entries and every B
window caps leverage, so a noisy import is a permanent COOLDOWN.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.news_intel.adapters import economic_calendar as ec
from app.models import Base, NiCalendarEvent, NiSourceHealth


def _row(title: str, date: str, *, impact: str, country: str = "USD") -> dict[str, Any]:
    return {"title": title, "country": country, "date": date, "impact": impact, "forecast": "", "previous": ""}


WEEK = [
    _row("Core CPI m/m", "2026-12-10T08:30:00-05:00", impact="High"),
    _row("Core CPI y/y", "2026-12-10T08:30:00-05:00", impact="High"),
    _row("CPI m/m", "2026-12-10T08:30:00-05:00", impact="High"),
    _row("Non-Farm Employment Change", "2026-12-04T08:30:00-05:00", impact="High"),
    _row("Unemployment Claims", "2026-12-10T08:30:00-05:00", impact="Medium"),
    # dropped: FOMC is fomc_calendar's job
    _row("Federal Funds Rate", "2026-12-09T14:00:00-05:00", impact="High"),
    _row("FOMC Statement", "2026-12-09T14:00:00-05:00", impact="High"),
    # dropped: not a release
    _row("Treasury Sec Bessent Speaks", "2026-12-08T09:30:00-05:00", impact="Medium"),
    _row("Bank Holiday", "2026-12-25T00:00:00-05:00", impact="Holiday"),
    # dropped: below the impact bar
    _row("Consumer Credit m/m", "2026-12-07T15:00:00-05:00", impact="Low"),
    # dropped: not USD
    _row("German Factory Orders m/m", "2026-12-07T02:00:00-05:00", impact="High", country="EUR"),
    # dropped: USD + High but outside the release whitelist
    _row("ISM Manufacturing PMI", "2026-12-01T10:00:00-05:00", impact="High"),
]


def test_parse_ff_date_converts_to_naive_utc():
    assert ec.parse_ff_date("2026-12-10T08:30:00-05:00") == datetime(2026, 12, 10, 13, 30)
    assert ec.parse_ff_date("2026-12-10T13:30:00Z") == datetime(2026, 12, 10, 13, 30)
    assert ec.parse_ff_date("nonsense") is None
    assert ec.parse_ff_date(None) is None


def test_only_usd_releases_become_windows():
    payloads, stats = ec.parse_events(WEEK)
    titles = sorted(p["title"] for p in payloads)

    # CPI collapses to one A event; claims (B) and NFP (A) survive.
    assert titles == ["Core CPI m/m", "Non-Farm Employment Change", "Unemployment Claims"]
    assert {p["severity"] for p in payloads if "CPI" in p["title"]} == {"A"}
    assert {p["title"]: p["severity"] for p in payloads}["Unemployment Claims"] == "B"
    assert stats["usd"] == 11 and stats["kept"] == 3
    assert stats["fed"] == 2 and stats["family"] == 2 and stats["impact"] == 2
    assert stats["dup"] == 2  # the two extra CPI variants


def test_events_are_ready_to_trade_and_timezone_normalised():
    payloads, _ = ec.parse_events(WEEK)
    cpi = next(p for p in payloads if "CPI" in p["title"])

    assert cpi["scheduled_at"] == datetime(2026, 12, 10, 13, 30)
    assert cpi["timezone"] == "UTC"
    assert cpi["reference_only"] is False  # templates are reference_only; these must build windows
    assert cpi["category"] == "MACRO_DATA" and cpi["scope"] == "ALL" and cpi["country"] == "US"


def test_external_id_is_stable_and_collapses_variants():
    first = {p["external_id"] for p in ec.parse_events(WEEK)[0]}
    second = {p["external_id"] for p in ec.parse_events(list(reversed(WEEK)))[0]}

    assert first == second  # order-independent
    assert "ff:CPI:202612101330" in first
    # Same release next month keeps the family and changes only the timestamp.
    next_month = ec.parse_events([_row("CPI m/m", "2027-01-14T08:30:00-05:00", impact="High")])[0][0]
    assert next_month["external_id"] == "ff:CPI:202701141330"


def test_medium_only_survives_as_b():
    payloads, _ = ec.parse_events([_row("Retail Sales m/m", "2026-12-16T08:30:00-05:00", impact="Medium")])
    assert payloads[0]["severity"] == "B"


@pytest.fixture(autouse=True)
def _fresh_throttle():
    """The adapter throttles refreshes in memory; each test starts from a clean slate."""
    ec.reset_throttle()
    yield
    ec.reset_throttle()


@pytest.fixture
async def session():
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with maker() as sess:
        yield sess
    await engine.dispose()


async def test_sync_upserts_and_is_idempotent(session, monkeypatch):
    async def fake_fetch() -> list[dict[str, Any]]:
        return WEEK

    monkeypatch.setattr(ec, "fetch_week_json", fake_fetch)

    first = await ec.sync_ff_calendar_to_db(session)
    assert first["created"] == 3 and first["updated"] == 0 and first["ok"] is True

    # Inside the refresh window nothing is fetched at all (the mirror rate-limits aggressively).
    assert (await ec.sync_ff_calendar_to_db(session))["skipped"] == "fresh"

    ec.reset_throttle()
    second = await ec.sync_ff_calendar_to_db(session)
    assert second["created"] == 0 and second["updated"] == 3

    rows = (await session.scalars(select(NiCalendarEvent).where(NiCalendarEvent.source == ec.SOURCE))).all()
    assert len(rows) == 3
    assert all(r.reference_only is False for r in rows)

    health = await session.scalar(select(NiSourceHealth).where(NiSourceHealth.source == ec.SOURCE))
    assert health is not None and health.state == "OK" and "kept=3" in (health.detail or "")


async def test_sync_marks_the_source_unhealthy_when_the_feed_is_empty(session, monkeypatch):
    async def fake_fetch() -> list[dict[str, Any]]:
        return [_row("German Factory Orders m/m", "2026-12-07T02:00:00-05:00", impact="High", country="EUR")]

    monkeypatch.setattr(ec, "fetch_week_json", fake_fetch)

    with pytest.raises(RuntimeError):
        await ec.sync_ff_calendar_to_db(session)

    health = await session.scalar(select(NiSourceHealth).where(NiSourceHealth.source == ec.SOURCE))
    assert health is not None and health.state != "OK"
    count = await session.scalar(select(func.count()).select_from(NiCalendarEvent))
    assert count == 0


async def test_calendar_trust_notices_a_rotting_ff_source(session, monkeypatch):
    """An hourly tick keeps `_calendar_ok_at` fresh even if the FF fetch fails, so trust must look
    at this source's own last success — otherwise CPI windows can silently disappear for days."""
    from app.core.news_intel import runtime as runtime_mod

    emitted: list[dict[str, Any]] = []

    async def fake_emit(**kw: Any) -> None:
        emitted.append(kw)

    monkeypatch.setattr(runtime_mod.notifier, "emit", fake_emit)
    rt = runtime_mod.NewsIntelRuntime()
    now = datetime(2026, 12, 12, 12, 0)
    rt._calendar_ok_at = now  # the tick itself is healthy
    cfg = {"stale_after_hours": 6, "calendar_poll_min": 60, "ff_calendar_enabled": True}

    # horizon = max(stale_after_hours(6), 2 x REFRESH_SEC(4h)) = 8h, so 9h is a real rot
    session.add(NiSourceHealth(source=ec.SOURCE, state="STALE", last_ok_at=now - timedelta(hours=9)))
    await session.commit()

    await rt._update_trust(session, cfg, now)

    assert runtime_mod.bus.news_intel["data_trust"] == "STALE"
    assert [e["event_key"] for e in emitted] == ["trust.degraded"]

    # A 4h-old success is normal for this source (weekly data, throttled refresh): no downgrade.
    rt._calendar_ok_at = now
    stale_row = await session.scalar(select(NiSourceHealth).where(NiSourceHealth.source == ec.SOURCE))
    stale_row.state = "OK"
    stale_row.last_ok_at = now - timedelta(hours=4)
    await session.commit()
    emitted.clear()
    await rt._update_trust(session, cfg, now)
    assert runtime_mod.bus.news_intel["data_trust"] == "OK" and emitted == []

    # The horizon is tied to the source's own 4h refresh, not to `stale_after_hours`: with the knob
    # lowered to 3h a 4.5h-old success is still normal, not "stopped updating".
    stale_row.last_ok_at = now - timedelta(hours=4.5)
    await session.commit()
    emitted.clear()
    await rt._update_trust(session, {**cfg, "stale_after_hours": 3}, now)
    assert runtime_mod.bus.news_intel["data_trust"] == "OK" and emitted == []

    # A disabled FF source must not drag the whole calendar down.
    rt._calendar_ok_at = now
    await rt._update_trust(session, {**cfg, "ff_calendar_enabled": False}, now)
    assert runtime_mod.bus.news_intel["data_trust"] == "OK"


async def test_failed_fetch_backs_off_instead_of_hammering_the_mirror(session, monkeypatch):
    calls: list[int] = []

    async def rate_limited() -> list[dict[str, Any]]:
        calls.append(1)
        raise RuntimeError("Client error '429 Too Many Requests'")

    monkeypatch.setattr(ec, "fetch_week_json", rate_limited)
    now = datetime(2026, 12, 12, 12, 0)

    with pytest.raises(RuntimeError):
        await ec.sync_ff_calendar_to_db(session, now=now)
    assert len(calls) == 1

    # Hourly ticks must not re-hit the mirror while backing off (30m -> 1h -> 2h -> ...).
    for minutes in (10, 20, 25):
        skipped = await ec.sync_ff_calendar_to_db(session, now=now + timedelta(minutes=minutes))
        assert skipped["skipped"] == "backoff", skipped
    assert len(calls) == 1

    with pytest.raises(RuntimeError):
        await ec.sync_ff_calendar_to_db(session, now=now + timedelta(minutes=31))
    assert len(calls) == 2
