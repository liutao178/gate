"""Two guards that were invisible on 2026-12-14: reconcile liveness and un-reachable order size.

Both failures looked like "the bot just doesn't trade":
  * `reconcile_alive` was computed against a fixed 30s window while the cycle runs every 60s, so the
    dashboard reported a dead reconciler half the time (and `trading_ready` follows reconcile_ok).
  * a 48 USDT account with `max_position_notional_pct=0.25` cannot fit ETH_USDT's 1-contract
    minimum (0.01 ETH ≈ 14.8 USDT), so every entry was rejected EXPOSURE_EXCEEDED with no hint.
"""
from __future__ import annotations

import time
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from app.core.gate_client import gate_client
from app.core.notifier import notifier
from app.core.shared_bus import bus
from app.core.trading_orchestrator import TradingOrchestrator


def test_reconcile_liveness_uses_the_configured_interval() -> None:
    bus.reset()

    # Default 60s cycle → a 120s-old heartbeat is still alive (old rule said dead at 30s).
    bus.reconcile_interval_sec = 60
    bus.reconcile_heartbeat_ms = int(time.time() * 1000) - 120_000
    assert bus.status_snapshot()["reconcile_alive"] is True

    # 200s is beyond 2.5 cycles: genuinely stale.
    bus.reconcile_heartbeat_ms = int(time.time() * 1000) - 200_000
    assert bus.status_snapshot()["reconcile_alive"] is False

    # A slower configured cycle widens the window instead of producing false alarms.
    bus.reconcile_interval_sec = 300
    bus.reconcile_heartbeat_ms = int(time.time() * 1000) - 400_000
    assert bus.status_snapshot()["reconcile_alive"] is True


async def _run_min_size_check(monkeypatch: Any, *, equity: str, cap_pct: str, price: str) -> list[dict]:
    settings = SimpleNamespace(
        execution_mode="TESTNET",
        account_equity_usdt=Decimal(equity),
        max_position_notional_pct=Decimal(cap_pct),
        allowed_symbols_json=["ETH_USDT"],
    )

    async def fake_meta(_symbol: str, settings: Any = None) -> dict[str, Any]:
        return {"contract_multiplier": "0.01", "min_qty": "1"}

    monkeypatch.setattr(gate_client, "get_market_meta", fake_meta)
    bus.set_price("ETH_USDT", Decimal(price), Decimal(price))

    emitted: list[dict] = []

    async def fake_emit(**kw: Any) -> None:
        emitted.append(kw)

    monkeypatch.setattr(notifier, "emit", fake_emit)
    await TradingOrchestrator()._check_min_size_reachable(settings)
    return emitted


async def test_min_size_unreachable_is_reported(monkeypatch) -> None:
    # 48 USDT × 25% = 12 USDT cap, but 1 contract of ETH at 1480 is 14.8 USDT.
    emitted = await _run_min_size_check(monkeypatch, equity="48", cap_pct="0.25", price="1480")

    assert [e["event_key"] for e in emitted] == ["SIZE_UNREACHABLE"], emitted
    assert "EXPOSURE_EXCEEDED" in emitted[0]["message"]
    assert emitted[0]["level"] == "P1"


async def test_reachable_size_stays_quiet(monkeypatch) -> None:
    emitted = await _run_min_size_check(monkeypatch, equity="48", cap_pct="0.5", price="1480")

    assert emitted == [], "cap 24 USDT fits one 14.8 USDT contract; nothing to warn about"


# ---------------------------------------------------------------- account position mode
# On 2026-12-14 the LIVE account reported position_mode="dual" (hedge). `get_market_meta` used to
# hard-code "single", so the orchestrator's POSITION_MODE_UNSUPPORTED guard could never fire.


async def test_market_meta_reports_the_accounts_real_position_mode(monkeypatch) -> None:
    from app.core.gate_client import gate_client

    async def fake_request(_settings: Any, method: str, _path: str, **_kw: Any) -> dict:
        assert method == "GET"
        return {
            "name": "ETH_USDT",
            "order_price_round": "0.05",
            "quanto_multiplier": "0.01",
            "order_size_min": "1",
        }

    monkeypatch.setattr(gate_client, "_request", fake_request)
    monkeypatch.setitem(gate_client.position_mode_by_mode, "TESTNET", "dual")
    settings = SimpleNamespace(execution_mode="TESTNET", mock_market=False)

    meta = await gate_client.get_market_meta("ETH_USDT", settings=settings)

    assert meta["position_mode"] == "dual", "a hedge-mode account must not read as 'single'"


async def test_market_meta_is_unknown_before_the_account_was_probed(monkeypatch) -> None:
    from app.core.gate_client import gate_client

    async def fake_request(_settings: Any, _method: str, _path: str, **_kw: Any) -> dict:
        return {"name": "ETH_USDT", "order_price_round": "0.05", "quanto_multiplier": "0.01"}

    monkeypatch.setattr(gate_client, "_request", fake_request)
    monkeypatch.setitem(gate_client.position_mode_by_mode, "TESTNET", "")
    gate_client.position_mode_by_mode.pop("TESTNET", None)
    settings = SimpleNamespace(execution_mode="TESTNET", mock_market=False)

    meta = await gate_client.get_market_meta("ETH_USDT", settings=settings)

    assert meta["position_mode"] == "unknown"


async def test_get_account_records_position_mode_for_the_mode(monkeypatch) -> None:
    from app.core.gate_client import gate_client

    async def fake_request(_settings: Any, _method: str, _path: str, **_kw: Any) -> dict:
        return {"total": "10", "available": "10", "position_mode": "dual"}

    monkeypatch.setattr(gate_client, "_request", fake_request)
    settings = SimpleNamespace(execution_mode="LIVE", mock_market=False)

    await gate_client.get_account(settings)

    assert gate_client.position_mode_by_mode["LIVE"] == "dual"


