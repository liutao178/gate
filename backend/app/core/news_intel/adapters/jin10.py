from __future__ import annotations

import logging
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

import httpx

logger = logging.getLogger(__name__)

FLASH_LIST_URL = "https://flash-api.jin10.com/get_flash_list"
DEFAULT_HEADERS = {
    "User-Agent": "gate-boot-newsintel/1.0",
    "Accept": "application/json",
    "Referer": "https://www.jin10.com/",
    "Origin": "https://www.jin10.com",
    "x-app-id": "bVBF4FyRTn5NJF5n",
    "x-version": "1.0.0",
}
# channel=-8200 matches the site's default flash feed
DEFAULT_CHANNEL = -8200
DETAIL_URL = "https://flash.jin10.com/detail/{id}"


@dataclass(frozen=True)
class Jin10Flash:
    id: str
    time: Optional[datetime]
    important: bool
    content: str
    title: str
    url: str
    is_ad: bool
    raw: dict[str, Any]


class SeenFlashIds:
    """In-memory dedupe. First batch is bootstrap-only (no risk actions)."""

    def __init__(self, maxlen: int = 5000) -> None:
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._maxlen = max(100, int(maxlen))
        self.bootstrapped = False

    def bootstrap(self, ids: list[str]) -> None:
        for fid in ids:
            if fid:
                self._remember(fid)
        self.bootstrapped = True

    def observe(self, fid: str) -> bool:
        """Return True if this id is new (and mark it seen)."""
        if not fid or fid in self._seen:
            if fid:
                self._seen.move_to_end(fid)
            return False
        self._remember(fid)
        return True

    def _remember(self, fid: str) -> None:
        self._seen[fid] = None
        self._seen.move_to_end(fid)
        while len(self._seen) > self._maxlen:
            self._seen.popitem(last=False)


def _parse_time(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    text = str(raw).strip().replace("T", " ").replace("Z", "")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text[:19], fmt)
        except ValueError:
            continue
    return None


def normalize_item(item: dict[str, Any]) -> Optional[Jin10Flash]:
    fid = str(item.get("id") or "").strip()
    if not fid:
        return None
    data = item.get("data") if isinstance(item.get("data"), dict) else {}
    title = str(data.get("title") or "").strip()
    content = str(data.get("content") or "").strip()
    if not title and not content:
        return None
    extras = item.get("extras") if isinstance(item.get("extras"), dict) else {}
    return Jin10Flash(
        id=fid,
        time=_parse_time(item.get("time")),
        important=bool(item.get("important")),
        content=content,
        title=title,
        url=DETAIL_URL.format(id=fid),
        is_ad=bool(extras.get("ad")),
        raw=item,
    )


async def fetch_flash_list(
    *,
    max_time: str | None = None,
    channel: int = DEFAULT_CHANNEL,
) -> list[Jin10Flash]:
    """Poll Jin10 free flash list. Raises on hard failure."""
    params: dict[str, Any] = {"channel": channel, "max_time": max_time or ""}
    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
        resp = await client.get(FLASH_LIST_URL, params=params, headers=DEFAULT_HEADERS)
        resp.raise_for_status()
        payload = resp.json()
    if not isinstance(payload, dict) or int(payload.get("status") or 0) != 200:
        raise RuntimeError(f"jin10 flash status={payload.get('status') if isinstance(payload, dict) else 'bad'}")
    rows = payload.get("data") or []
    out: list[Jin10Flash] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        flash = normalize_item(row)
        if flash:
            out.append(flash)
    return out


def headline_text(flash: Jin10Flash) -> str:
    """Prefer content (Jin10 often leaves title empty)."""
    if flash.title and flash.content:
        return f"{flash.title}\n{flash.content}"
    return flash.title or flash.content
