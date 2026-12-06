from __future__ import annotations

import json
import urllib.request

from tests.chaos import test_chaos_matrix as chaos
from tests.unit import test_risk_guard_order as unit


def main() -> None:
    unit.test_clamp_sl_tp()
    unit.test_gate_api_map_trail_disabled()
    chaos.test_429_backoff_counter()
    chaos.test_ws_stale_only_blocks_open()
    chaos.test_partial_fill_stop_version_bump()
    chaos.test_duplicate_client_order_idempotent_key()
    chaos.test_clock_skew_critical()
    chaos.test_ai_circuit_after_three_failures()
    chaos.test_protective_priority_in_write_queue_ordering()
    chaos.test_slippage_clamp_and_launch_gate_shape()
    chaos.test_rate_limit_protect_quota_concept()
    print("chaos+unit ok")

    strategies = json.load(urllib.request.urlopen("http://127.0.0.1:8000/api/strategies"))["data"]
    sid = strategies[0]["id"]
    req = urllib.request.Request(
        f"http://127.0.0.1:8000/api/strategies/{sid}/backtest",
        data=json.dumps({"persist": True}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    bt = json.load(urllib.request.urlopen(req))
    metrics = (bt.get("data") or {}).get("test", {}).get("metrics")
    print("backtest", bt.get("ok"), "metrics", metrics, "gate", (bt.get("data") or {}).get("launch_gate"))
    ready = json.load(urllib.request.urlopen("http://127.0.0.1:8000/health/ready"))
    print("private_ws", ready.get("channels", {}).get("private_ws_status"))
    cl = json.load(urllib.request.urlopen("http://127.0.0.1:8000/api/trading/auto-size-checklist"))
    print("checklist", len(cl["data"]["items"]))


if __name__ == "__main__":
    main()
