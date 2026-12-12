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


def test_every_new_key_is_declared_on_the_request_model():
    """Mirror of the rule: anything DEFAULTS knows and GET returns must be settable."""
    declared = set(SettingsIn.model_fields)
    missing = [k for k in NEW_KEYS if k not in declared]
    assert not missing, f"PUT would silently drop {missing}"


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
    with pytest.raises(ValidationError):
        SettingsIn(crypto_rss_max_age_hours=-1)
