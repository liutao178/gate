"""Crypto flash-news RSS (adapters/crypto_rss.py + runtime._maybe_crypto_rss).

Two things are being pinned down here:

* the shared RSS parser now carries the description (hack/depeg wording often lives there, not in
  the headline), and
* an automatic feed must NOT open COOLDOWN windows by default — the live Cointelegraph batch
  classified 9/30 items as A (eight of them the "quantum" theme), which would block entries for hours.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.news_intel import runtime as runtime_mod
from app.core.news_intel.adapters import crypto_rss
from app.core.news_intel.adapters.fed_rss import parse_rss
from app.models import Base, NiNewsItem, NiSourceHealth, NiWindowState, SystemSetting

NOW = datetime(2026, 12, 12, 12, 0)


def _rss(items: list[tuple[str, str, str]]) -> str:
    body = "".join(
        f"<item><title>{title}</title><link>https://example.test/{guid}</link>"
        f"<guid>{guid}</guid><pubDate>Sat, 12 Dec 2026 11:45:00 +0000</pubDate>"
        f"<description><![CDATA[<p>{desc}</p>]]></description></item>"
        for guid, title, desc in items
    )
    return f"<?xml version='1.0'?><rss version='2.0'><channel>{body}</channel></rss>"


def test_parser_carries_the_description_as_plain_text():
    xml = _rss([("g1", "Bridge drained", "<img src='x'/> <b>exploit</b> on the bridge")])

    item = parse_rss(xml)[0]

    assert item.id == "g1"
    assert item.description == "exploit on the bridge"
    assert "<" not in item.description


async def test_fetch_all_isolates_a_dead_source(monkeypatch):
    async def ok(_name: str, _url: str) -> list[Any]:
        return parse_rss(_rss([("g1", "Some headline", "body")]))

    monkeypatch.setattr(crypto_rss, "SOURCES", (("cointelegraph", "u1"), ("deadfeed", "u2")))
    monkeypatch.setattr(crypto_rss, "SOURCE_NAMES", ("cointelegraph", "deadfeed"))
    calls = {"n": 0}

    async def flaky(name: str, url: str) -> list[Any]:
        calls["n"] += 1
        if name == "deadfeed":
            raise RuntimeError("HTTP 403")
        return await ok(name, url)

    monkeypatch.setattr(crypto_rss, "fetch_source", flaky)

    items, failed = await crypto_rss.fetch_all()

    assert [name for name, _ in items] == ["cointelegraph"]
    assert failed == ["deadfeed"] and calls["n"] == 2


@pytest.fixture(autouse=True)
def _clean_runtime(monkeypatch):
    rt = runtime_mod.news_intel_runtime
    rt._last_crypto_poll = 0.0
    rt._crypto_seen = crypto_rss.new_seen_trackers()
    emitted: list[dict[str, Any]] = []

    async def fake_emit(**kw: Any) -> None:
        emitted.append(kw)

    monkeypatch.setattr(runtime_mod.notifier, "emit", fake_emit)
    yield emitted
    rt._last_crypto_poll = 0.0
    rt._crypto_seen = crypto_rss.new_seen_trackers()


@pytest.fixture
async def session():
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with maker() as sess:
        # A real row: the auto-window path runs event_window.tick(), which reads execution_mode.
        sess.add(
            SystemSetting(
                execution_mode="DRY_RUN",
                mock_market=True,
                allowed_symbols_json=["BTC_USDT", "ETH_USDT"],
            )
        )
        await sess.commit()
        yield sess
    await engine.dispose()


def _item(guid: str, title: str, desc: str = "", age_min: int = 1) -> Any:
    from app.core.news_intel.adapters.fed_rss import FedRssItem

    return FedRssItem(
        id=guid,
        title=title,
        link=f"https://example.test/{guid}",
        published_at=NOW - timedelta(minutes=age_min),
        description=desc,
    )


def _cfg(**kw: Any) -> dict[str, Any]:
    base = {
        "crypto_rss_enabled": True,
        "crypto_poll_sec": 180,
        "crypto_rss_auto_window": False,
        "crypto_rss_max_age_hours": 6,
        "cooldown_min_a": 30,
        "cooldown_min_b": 15,
        "cooldown_suppress_hits": 3,
    }
    base.update(kw)
    return base


async def _poll(session, monkeypatch, items: list[Any], cfg: dict[str, Any], now: datetime = NOW) -> None:
    async def fake_fetch() -> tuple[list[Any], list[str]]:
        return [("cointelegraph", i) for i in items], []

    monkeypatch.setattr(crypto_rss, "fetch_all", fake_fetch)
    runtime_mod.news_intel_runtime._last_crypto_poll = 0.0
    settings = await session.scalar(select(SystemSetting).limit(1))
    await runtime_mod.news_intel_runtime._maybe_crypto_rss(session, settings, cfg, now)


async def test_first_poll_only_bootstraps(session, monkeypatch, _clean_runtime):
    await _poll(session, monkeypatch, [_item("g1", "Ledger exploit drains wallets", "hack")], _cfg())

    assert (await session.scalars(select(NiNewsItem))).all() == []  # no replay of old headlines
    assert runtime_mod.news_intel_runtime._crypto_seen["cointelegraph"].bootstrapped is True


async def test_new_hacking_headline_lands_in_the_review_queue(session, monkeypatch, _clean_runtime):
    cfg = _cfg()
    await _poll(session, monkeypatch, [_item("g1", "warmup", "")], cfg)  # bootstrap
    await _poll(session, monkeypatch, [_item("g2", "Bridge hacked", "exploit drained 20M")], cfg)

    rows = (await session.scalars(select(NiNewsItem))).all()
    assert len(rows) == 1
    row = rows[0]
    assert row.source == "cointelegraph" and row.severity == "A" and row.category == "CRYPTO_NATIVE"
    assert row.review_status == "pending"  # a human decides, not the feed
    assert row.body == "exploit drained 20M"
    # Default is record-only: no window was opened for it.
    assert (await session.scalars(select(NiWindowState))).all() == []
    assert any(e["event_key"] == "news.crypto_candidate" for e in _clean_runtime)


async def test_auto_window_switch_opens_a_cooldown(session, monkeypatch, _clean_runtime):
    cfg = _cfg(crypto_rss_auto_window=True)
    await _poll(session, monkeypatch, [_item("g1", "warmup", "")], cfg)
    await _poll(session, monkeypatch, [_item("g2", "Stablecoin depegs", "USDC depeg detected")], cfg)

    windows = (await session.scalars(select(NiWindowState))).all()
    assert len(windows) == 1 and windows[0].state == "COOLDOWN"
    assert windows[0].severity == "A"


async def test_duplicate_and_stale_items_are_ignored(session, monkeypatch, _clean_runtime):
    cfg = _cfg()
    await _poll(session, monkeypatch, [_item("g1", "warmup", "")], cfg)
    await _poll(session, monkeypatch, [_item("g2", "Bridge hacked", "exploit", age_min=1)], cfg)
    await _poll(session, monkeypatch, [_item("g2", "Bridge hacked", "exploit", age_min=1)], cfg)
    assert len((await session.scalars(select(NiNewsItem))).all()) == 1

    # A long outage must not replay yesterday's headlines.
    await _poll(session, monkeypatch, [_item("g3", "Old hack", "exploit", age_min=600)], cfg)
    assert len((await session.scalars(select(NiNewsItem))).all()) == 1


async def test_non_newsworthy_headline_is_not_stored(session, monkeypatch, _clean_runtime):
    cfg = _cfg()
    await _poll(session, monkeypatch, [_item("g1", "warmup", "")], cfg)
    await _poll(session, monkeypatch, [_item("g2", "Bitcoin eyes $45K as oil tumbles", "markets")], cfg)

    assert (await session.scalars(select(NiNewsItem))).all() == []


async def test_health_reports_the_source(session, monkeypatch, _clean_runtime):
    await _poll(session, monkeypatch, [_item("g1", "warmup", "")], _cfg())

    row = await session.scalar(select(NiSourceHealth).where(NiSourceHealth.source == "cointelegraph"))
    assert row is not None and row.state == "OK"
