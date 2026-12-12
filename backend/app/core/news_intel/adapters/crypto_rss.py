"""Crypto flash-news RSS -> the existing keyword classifier (`taxonomy.classify_headline`).

The gap this fills: NewsIntel could only receive crypto headlines through the manual push endpoint or
an HMAC webhook — no automatic entrance. Classification rules (hack / depeg / SEC / quantum) already
existed; they just had nothing to feed them.

Source choice: Cointelegraph's RSS is a plain 200 from this host (30 items, `guid` + `pubDate` +
CDATA description). Official newsrooms behind Cloudflare/Akamai (The Block, BLS, CME) return 403 by
egress IP — do not add them, a different User-Agent only burns the IP faster (CLAUDE.md §6).

Parsing/dedupe are shared with `fed_rss` (`parse_rss`, `SeenItemIds`); this module only owns the
source list and the per-source fetch isolation.
"""
from __future__ import annotations

import logging

import httpx

from app.core.news_intel.adapters.fed_rss import FedRssItem, SeenItemIds, parse_rss

logger = logging.getLogger(__name__)

# Only sources verified to answer 200 from this host. Adding one is a line; verifying it is not
# optional — a 403 source would sit in the health card forever and pollute the audit trail.
SOURCES: tuple[tuple[str, str], ...] = (("cointelegraph", "https://cointelegraph.com/rss"),)
SOURCE_NAMES = tuple(name for name, _url in SOURCES)

MAX_ITEMS = 40  # per source, newest first; a feed this size needs a cap, not a page walk
TIMEOUT_SEC = 15.0


async def fetch_source(name: str, url: str) -> list[FedRssItem]:
    async with httpx.AsyncClient(trust_env=False, timeout=TIMEOUT_SEC, follow_redirects=True) as client:
        resp = await client.get(
            url,
            headers={
                "User-Agent": "gate-boot-newsintel/1.0",
                "Accept": "application/rss+xml, application/xml, text/xml",
            },
        )
    resp.raise_for_status()
    items = parse_rss(resp.text)
    logger.debug("crypto rss %s: %d items", name, len(items))
    return items[:MAX_ITEMS]


async def fetch_all() -> tuple[list[tuple[str, FedRssItem]], list[str]]:
    """Fetch every source independently: one dead feed must not silence the others."""
    out: list[tuple[str, FedRssItem]] = []
    failed: list[str] = []
    for name, url in SOURCES:
        try:
            for item in await fetch_source(name, url):
                out.append((name, item))
        except Exception as exc:  # noqa: BLE001
            logger.warning("crypto rss source %s failed: %s", name, exc)
            failed.append(name)
    return out, failed


def new_seen_trackers() -> dict[str, SeenItemIds]:
    return {name: SeenItemIds() for name in SOURCE_NAMES}
