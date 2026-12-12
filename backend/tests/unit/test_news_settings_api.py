"""NewsIntel settings HTTP layer.

`save_settings()` silently drops keys that are not in `DEFAULTS`, and Pydantic silently drops
fields that are not declared on `SettingsIn`. Together those two "safe" behaviours produced the worst
kind of bug: `GET /api/news/settings` returned `crypto_rss_auto_window: false`, a `PUT` with
`{"crypto_rss_auto_window": true}` answered 200 ... and nothing changed. An operator would believe a
dangerous switch was flipped (or was off) while it never moved.

These tests go through the endpoint functions (schema -> save_settings -> load_settings -> mask), which
is the layer the adapter tests could not see.
"""
from __future__ import annotations

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.news_intel import SettingsIn, get_news_settings, put_news_settings
from app.core.news_intel.defaults import DEFAULTS
from app.models import Base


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


async def _get(session) -> dict:
    return (await get_news_settings(db=session)).data


async def _put(session, **patch) -> dict:
    return (await put_news_settings(body=SettingsIn(**patch), db=session)).data


NEW_KEYS = (
    "ff_calendar_enabled",
    "crypto_rss_enabled",
    "crypto_poll_sec",
    "crypto_rss_auto_window",
    "crypto_rss_max_age_hours",
)

# DELIBERATELY not writable: cadence / algorithm parameters. They are excluded because a runtime PUT
# could hammer an upstream (calendar_poll_min drives the federalreserve.gov FOMC fetch) or corrupt a
# running window's math. Changing them is a code/deploy decision, not an operator one.
READ_ONLY_BY_DESIGN = {
    "calendar_poll_min",
    "confirm_poll_min",
    "lease_ttl_sec",
    "lease_heartbeat_sec",
    "tick_sec",
    "atr_period",
    "atr_timeframe",
}


def test_every_default_key_is_settable_or_explicitly_read_only():
    """The rule is the whole set, not a whitelist of the keys added today.

    `save_settings` drops anything outside DEFAULTS and Pydantic drops anything undeclared, so a key
    that DEFAULTS exposes but SettingsIn forgets is a silent no-op PUT that GET keeps displaying.
    This check is set-based so the *next* adapter's parameters are covered automatically.
    """
    missing = set(DEFAULTS) - set(SettingsIn.model_fields) - READ_ONLY_BY_DESIGN
    assert not missing, f"PUT would silently drop {sorted(missing)}"


@pytest.mark.parametrize("key", NEW_KEYS)
def test_new_keys_exist_in_defaults(key):
    assert key in DEFAULTS


async def test_put_round_trips_every_new_key(session):
    before = await _get(session)
    assert before["crypto_rss_auto_window"] is False  # record-only by default
    assert before["crypto_poll_sec"] == 180

    await _put(
        session,
        crypto_rss_enabled=False,
        crypto_poll_sec=90,
        crypto_rss_auto_window=True,
        crypto_rss_max_age_hours=2.5,
        ff_calendar_enabled=False,
    )

    after = await _get(session)
    assert after["crypto_rss_enabled"] is False
    assert after["crypto_poll_sec"] == 90
    assert after["crypto_rss_auto_window"] is True
    assert after["crypto_rss_max_age_hours"] == 2.5
    assert after["ff_calendar_enabled"] is False


async def test_partial_put_does_not_reset_the_other_keys(session):
    await _put(session, crypto_rss_auto_window=True)
    await _put(session, crypto_poll_sec=120)

    after = await _get(session)
    assert after["crypto_rss_auto_window"] is True and after["crypto_poll_sec"] == 120


def test_poll_interval_has_a_floor():
    with pytest.raises(ValidationError):
        SettingsIn(crypto_poll_sec=1)
    # 0 would mean "drop everything"; None is the way to ask for the default.
    with pytest.raises(ValidationError):
        SettingsIn(crypto_rss_max_age_hours=-1)
    with pytest.raises(ValidationError):
        SettingsIn(crypto_rss_max_age_hours=0)


async def test_operational_knobs_are_settable(session):
    await _put(
        session,
        block_entries_min_severity="B",
        stale_after_hours=2.5,
        etf_outflow_alert_usd=123456.0,
        slippage_guard_before_sec=10,
        slippage_guard_after_sec=20,
    )

    after = await _get(session)
    assert after["block_entries_min_severity"] == "B"
    assert after["stale_after_hours"] == 2.5
    assert after["etf_outflow_alert_usd"] == 123456.0
    assert after["slippage_guard_before_sec"] == 10
    assert after["slippage_guard_after_sec"] == 20
