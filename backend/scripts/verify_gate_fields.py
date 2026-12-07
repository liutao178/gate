"""READ-ONLY check of the Gate response fields the P0 fixes depend on.

Only issues GET requests (no orders, no cancels, no setting changes). Uses the credentials stored in the DB
for the chosen mode but never prints them, and prints field *names / types* only (no balances or ids).

    cd backend
    .\\.venv\\Scripts\\python -m scripts.verify_gate_fields --mode LIVE      # or TESTNET
    .\\.venv\\Scripts\\python -m scripts.verify_gate_fields --mode TESTNET --symbol BTC_USDT

Empty history endpoints (no closed positions / fills yet) are reported as "NO DATA" — that is not a failure;
re-run after some Testnet activity to verify those payloads.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import time
from typing import Any

from sqlalchemy import select

from app.core.gate_client import gate_client
from app.database import SessionLocal
from app.models import SystemSetting

# endpoint -> (query, fields we read in code)
CHECKS: list[tuple[str, str, dict[str, Any], list[str], str]] = [
    ("accounts", "/futures/usdt/accounts", {}, ["total", "available", "unrealised_pnl", "maintenance_margin", "position_margin"],
     "equity / drawdown / margin state (gate_client.get_account)"),
    ("positions", "/futures/usdt/positions", {}, ["contract", "size", "entry_price", "leverage", "mode",
                                                   "liq_price", "maintenance_rate", "mark_price", "margin",
                                                   "maintenance_margin", "pos_margin_mode"],
     "reconcile (gate_client.get_positions)"),
    ("position_close", "/futures/usdt/position_close", {"limit": 5}, ["time", "side", "pnl", "text", "long_price", "short_price"],
     "exchange-side SL/TP/liquidation detection (Reconciler._resolve_exchange_close)"),
    ("account_book(fund)", "/futures/usdt/account_book", {"type": "fund", "limit": 5}, ["time", "change", "type"],
     "funding cost in PnL (gate_client.get_funding_paid)"),
    ("price_orders(finished)", "/futures/usdt/price_orders", {"status": "finished", "limit": 5}, ["id", "status", "finish_as"],
     "conditional order triggered? (gate_client.get_price_order)"),
    ("orders(finished)", "/futures/usdt/orders", {"status": "finished", "limit": 5}, ["id", "text", "contract", "size", "left", "fill_price", "status", "finish_as"],
     "same shape as WS futures.orders (fill_ingest.ingest_orders)"),
    ("my_trades", "/futures/usdt/my_trades", {"limit": 5}, ["id", "order_id", "contract", "size", "price", "fee", "create_time"],
     "same shape as WS futures.usertrades (fill_ingest.ingest_user_trades)"),
]


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["LIVE", "TESTNET"], default="TESTNET")
    ap.add_argument("--symbol", default="BTC_USDT")
    args = ap.parse_args()

    async with SessionLocal() as s:
        row = await s.scalar(select(SystemSetting).limit(1))
    if row is None:
        print("no system_settings row")
        return 2
    # transient copy: never persisted, never changes the running system's mode
    probe = SystemSetting(
        execution_mode=args.mode,
        mock_market=False,
        gate_live_api_key_enc=row.gate_live_api_key_enc,
        gate_live_api_secret_enc=row.gate_live_api_secret_enc,
        gate_live_base_url=row.gate_live_base_url,
        gate_testnet_api_key_enc=row.gate_testnet_api_key_enc,
        gate_testnet_api_secret_enc=row.gate_testnet_api_secret_enc,
        gate_testnet_base_url=row.gate_testnet_base_url,
        gate_rate_limit_backoff_ms=row.gate_rate_limit_backoff_ms,
    )
    key, secret, base = gate_client._credentials(probe)
    print(f"mode={args.mode} base={base} key={'set' if key else 'MISSING'} secret={'set' if secret else 'MISSING'}")
    if not key or not secret:
        return 2

    problems = 0
    for name, path, query, fields, purpose in CHECKS:
        q = dict(query)
        if name not in ("accounts", "positions"):
            q.setdefault("contract", args.symbol)
        try:
            res = await gate_client._request(probe, "GET", path, query=q, auth=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[ERROR ] {name:24} {str(exc)[:140]}")
            problems += 1
            continue
        sample = res if isinstance(res, dict) else (res[0] if isinstance(res, list) and res else None)
        if sample is None:
            print(f"[NO DATA] {name:23} (empty list) — {purpose}")
            continue
        present = set(sample.keys())
        missing = [f for f in fields if f not in present]
        extra_types = {f: type(sample[f]).__name__ for f in fields if f in present}
        tag = "OK     " if not missing else "MISSING"
        if missing:
            problems += 1
        print(f"[{tag}] {name:24} types={extra_types}" + (f" MISSING={missing}" if missing else ""))
        if missing:
            print(f"          all keys: {sorted(present)}")
        print(f"          used for: {purpose}")

    # parsed view through our own code path (values are summarised, not printed)
    try:
        acct = await gate_client.get_account(probe)
        print(f"get_account() parsed keys: {sorted(acct.keys())}  equity>0: {bool(acct.get('equity') and acct['equity'] > 0)}")
    except Exception as exc:  # noqa: BLE001
        print(f"get_account() FAILED: {exc}")
        problems += 1
    try:
        paid = await gate_client.get_funding_paid(probe, args.symbol, time.time() - 7 * 86400)
        print(f"get_funding_paid(7d) parsed OK (non-zero: {paid != 0})")
    except Exception as exc:  # noqa: BLE001
        print(f"get_funding_paid FAILED: {exc}")
        problems += 1

    print("\nRESULT:", "all checked fields present" if not problems else f"{problems} problem(s) — see above")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
