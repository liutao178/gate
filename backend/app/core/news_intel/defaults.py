from __future__ import annotations

from typing import Any

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "enforce_risk": True,
    "pre_alerts_min": [30, 15, 5],
    "a_window_before_min": 30,
    "a_window_after_min": 60,
    "b_max_leverage": 3.0,
    "slippage_guard_before_sec": 60,
    "slippage_guard_after_sec": 120,
    "block_entries_min_severity": "A",
    "position_action": "none",
    "reduce_ratio": 0.3,
    "reduce_retry_max": 5,
    "cancel_open_orders": True,
    "foreign_order_policy": "report",
    "vol_release_enabled": False,
    "window_extend_min": 15,
    "window_max_extensions": 3,
    "vol_release_multiple": 1.5,
    "fail_closed": False,
    "cooldown_min_a": 30,
    "cooldown_min_b": 15,
    "cooldown_b_cancel": False,
    "cooldown_suppress_hits": 3,
    "merge_gap_min": 15,
    "lease_ttl_sec": 120,
    "lease_heartbeat_sec": 30,
    "etf_outflow_alert_usd": 5e8,
    "stale_after_hours": 6,
    "calendar_poll_min": 60,
    "fed_fomc_enabled": True,
    "ff_calendar_enabled": True,
    "fed_rss_enabled": True,
    "crypto_rss_enabled": True,
    "crypto_poll_sec": 180,
    # Live feed measured 9/30 A-grade hits (mostly the "quantum" theme): record + review by default,
    # opening a COOLDOWN per headline is opt-in.
    "crypto_rss_auto_window": False,
    "crypto_rss_max_age_hours": 6,
    "news_poll_sec": 300,
    "confirm_poll_min": 15,
    "webhook_max_bytes": 65536,
    "webhook_rate_per_min": 60,
    "manual_rate_per_min": 10,
    "atr_timeframe": "5m",
    "atr_period": 14,
    "tick_sec": 5,
    "window_archive_hour": 3,
}


SEVERITY_RANK = {"C": 1, "B": 2, "A": 3}
CONFIDENCE_RANK = {"low": 1, "medium": 2, "high": 3}
