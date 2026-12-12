from __future__ import annotations

import html
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any, Optional

import httpx

logger = logging.getLogger(__name__)

MONETARY_RSS_URL = "https://www.federalreserve.gov/feeds/press_monetary.xml"
SOURCE = "fed_rss"


@dataclass
class FedRssItem:
    id: str
    title: str
    link: str | None
    published_at: datetime | None
    # Only used by `crypto_rss`: hack / depeg wording often lives in the body, not the headline.
    description: str = ""


class SeenItemIds:
    """Process-local dedupe: first successful poll only bootstraps (no replay)."""

    def __init__(self, maxlen: int = 2000) -> None:
        self._seen: set[str] = set()
        self._order: list[str] = []
        self._maxlen = maxlen
        self.bootstrapped = False

    def bootstrap(self, ids: list[str]) -> None:
        for i in ids:
            self._remember(i)
        self.bootstrapped = True

    def observe(self, item_id: str) -> bool:
        """Return True if this is a newly seen id."""
        if item_id in self._seen:
            return False
        self._remember(item_id)
        return True

    def _remember(self, item_id: str) -> None:
        if item_id in self._seen:
            return
        self._seen.add(item_id)
        self._order.append(item_id)
        while len(self._order) > self._maxlen:
            old = self._order.pop(0)
            self._seen.discard(old)


def _text(el: Optional[ET.Element]) -> str:
    if el is None or el.text is None:
        return ""
    return el.text.strip()


_TAG = re.compile(r"<[^>]+>")


def _plain(raw: str, limit: int = 2000) -> str:
    """CDATA descriptions carry HTML; the classifier wants text."""
    if not raw:
        return ""
    text = _TAG.sub(" ", html.unescape(raw))
    return " ".join(text.split())[:limit]


def _parse_pubdate(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        from zoneinfo import ZoneInfo

        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is not None:
            return dt.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
        return dt
    except Exception:
        try:
            return datetime.fromisoformat(raw.replace("Z", ""))
        except Exception:
            return None


def parse_rss(xml_text: str) -> list[FedRssItem]:
    root = ET.fromstring(xml_text)
    channel = root.find("channel")
    if channel is None:
        # Atom fallback
        ns = {"a": "http://www.w3.org/2005/Atom"}
        entries = root.findall("a:entry", ns) or root.findall("entry")
        out: list[FedRssItem] = []
        for ent in entries:
            title = _text(ent.find("a:title", ns)) or _text(ent.find("title"))
            link_el = ent.find("a:link", ns) or ent.find("link")
            link = None
            if link_el is not None:
                link = link_el.get("href") or _text(link_el) or None
            guid = _text(ent.find("a:id", ns)) or _text(ent.find("id")) or link or title
            published = _parse_pubdate(
                _text(ent.find("a:updated", ns))
                or _text(ent.find("a:published", ns))
                or _text(ent.find("updated"))
                or _text(ent.find("published"))
            )
            description = _plain(
                _text(ent.find("a:summary", ns))
                or _text(ent.find("a:content", ns))
                or _text(ent.find("summary"))
                or _text(ent.find("content"))
            )
            if title:
                out.append(
                    FedRssItem(
                        id=guid[:256],
                        title=title[:512],
                        link=link,
                        published_at=published,
                        description=description,
                    )
                )
        return out

    out = []
    for item in channel.findall("item"):
        title = _text(item.find("title"))
        if not title:
            continue
        link = _text(item.find("link")) or None
        guid = _text(item.find("guid")) or link or title
        published = _parse_pubdate(_text(item.find("pubDate")))
        description = _plain(_text(item.find("description")))
        out.append(
            FedRssItem(
                id=guid[:256],
                title=title[:512],
                link=link,
                published_at=published,
                description=description,
            )
        )
    return out


async def fetch_monetary_rss() -> list[FedRssItem]:
    async with httpx.AsyncClient(trust_env=False, timeout=12.0, follow_redirects=True) as client:
        resp = await client.get(
            MONETARY_RSS_URL,
            headers={"User-Agent": "gate-boot-newsintel/1.0", "Accept": "application/rss+xml, application/xml, text/xml"},
        )
        resp.raise_for_status()
        return parse_rss(resp.text)


def item_as_dict(item: FedRssItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "title": item.title,
        "link": item.link,
        "published_at": item.published_at.isoformat() if item.published_at else None,
    }
