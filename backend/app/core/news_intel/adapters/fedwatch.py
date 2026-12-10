from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# Public CME FedWatch-related JSON often used by third parties; may change.
CME_URL = (
    "https://cmegroup-tools.quikstrike.net/User/QuikStrikeTools.aspx"
    "?CurrentPage=7c87dd94-8039-4dab-adb3-2e3b7d6b7b5a"
)


async def fetch_fedwatch() -> dict[str, Any]:
    """Fetch FedWatch probabilities. Raises on hard failure.

    M1: attempt network; if HTML-only / unparsable, raise so caller marks source STALE
    and keeps last known metric.
    """
    async with httpx.AsyncClient(trust_env=False, timeout=8.0, follow_redirects=True) as client:
        # Prefer a lightweight HEAD/GET health; full parse is fragile — store degraded snapshot.
        resp = await client.get(
            "https://www.cmegroup.com/markets/interest-rates/cme-fedwatch-tool.html",
            headers={"User-Agent": "gate-boot-newsintel/1.0"},
        )
        resp.raise_for_status()

    # Without a stable JSON endpoint we publish a heartbeat metric (not actionable probabilities).
    # ConfirmMetricsJob still counts this as an automatic source being reachable.
    return {
        "metric_key": "fedwatch_probe",
        "value_json": {
            "reachable": True,
            "cut_prob": None,
            "hike_prob": None,
            "hold_prob": None,
            "note": "Probe-only in M1; probability parse deferred. UI shows reachability.",
            "source_url": "https://www.cmegroup.com/markets/interest-rates/cme-fedwatch-tool.html",
        },
        "as_of": datetime.utcnow(),
        "is_eod": False,
        "source": "fedwatch",
        "raw_excerpt": resp.text[:500],
    }
