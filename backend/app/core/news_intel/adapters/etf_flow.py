from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any

import httpx

logger = logging.getLogger(__name__)

FARSIDE_URL = "https://farside.co.uk/btc/"


async def fetch_btc_etf_flow() -> dict[str, Any]:
    """Best-effort scrape of Farside BTC ETF table. Returns metric payload or raises."""
    async with httpx.AsyncClient(trust_env=False, timeout=8.0, follow_redirects=True) as client:
        resp = await client.get(FARSIDE_URL, headers={"User-Agent": "gate-boot-newsintel/1.0"})
        resp.raise_for_status()
        text = resp.text

    # Look for a total row with a number that looks like daily flow (million)
    # Fallback: expose raw ok + placeholder as_of so pipeline works; UI marks EOD.
    m = re.search(r"Total[^<]*</t[dh]>\s*<t[dh][^>]*>\s*([-\d,\.]+)", text, re.I)
    total = None
    if m:
        try:
            total = float(m.group(1).replace(",", ""))
        except ValueError:
            total = None

    as_of = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    return {
        "metric_key": "btc_spot_etf_net_flow",
        "value_json": {
            "net_flow": total,
            "unit": "unknown_scrape",
            "note": "T+1 EOD; not for intraday hard risk",
            "source_url": FARSIDE_URL,
        },
        "as_of": as_of,
        "is_eod": True,
        "source": "farside",
        "raw_excerpt": text[:2000],
    }
