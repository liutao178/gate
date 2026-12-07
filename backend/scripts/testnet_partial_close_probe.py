"""Testnet probe: how does Gate report a market IOC reduce-only close that only partially fills?

Opens BTC_USDT long (several chunks), closes it in ONE market IOC order and prints the raw order
response (status, finish_as, size, left, fill_price) plus the position left afterwards.
Repeats for a few sizes to find when a partial fill appears. Testnet only; flattens at the end.

    cd backend
    $env:PYTHONPATH=(Resolve-Path .).Path; $env:PYTHONIOENCODING="utf-8"
    .\\.venv\\Scripts\\python -m scripts.testnet_partial_close_probe
"""
from __future__ import annotations

import asyncio
import json
import sys
import uuid
from decimal import Decimal

from sqlalchemy import select

from app.core.gate_client import gate_client
from app.database import SessionLocal
from app.models import SystemSetting

SYMBOL = "BTC_USDT"
SHORT = "--short" in sys.argv
OPEN_SIDE = "SELL" if SHORT else "BUY"
POS_SIDE = "SHORT" if SHORT else "LONG"
SIZES = [Decimal("2800"), Decimal("5500"), Decimal("5500"), Decimal("5500")]
KEYS = ["id", "status", "finish_as", "size", "left", "fill_price", "tif", "is_close", "reduce_only", "text"]


async def _positions(s: SystemSetting):
    rows = await gate_client._request(s, "GET", "/futures/usdt/positions", query={"contract": SYMBOL}, auth=True)
    return [p for p in (rows or []) if Decimal(str(p.get("size") or 0)) != 0]


async def main() -> int:
    async with SessionLocal() as sess:
        row = await sess.scalar(select(SystemSetting).limit(1))
    s = SystemSetting(
        execution_mode="TESTNET", mock_market=False,
        gate_testnet_api_key_enc=row.gate_testnet_api_key_enc,
        gate_testnet_api_secret_enc=row.gate_testnet_api_secret_enc,
        gate_testnet_base_url=row.gate_testnet_base_url,
        gate_live_api_key_enc=None, gate_live_api_secret_enc=None,
        gate_live_base_url=row.gate_live_base_url,
        gate_rate_limit_backoff_ms=row.gate_rate_limit_backoff_ms or 200,
        gate_write_min_interval_ms=row.gate_write_min_interval_ms or 50,
        protective_order_priority=True,
        max_price_deviation_pct=Decimal("0.05"),
        min_notional_usdt=Decimal("0"),
    )
    key, secret, base = gate_client._credentials(s)
    if "testnet" not in (base or "") or not key or not secret:
        print(f"REFUSING: not a testnet host or key missing: {base}")
        return 2
    if await _positions(s):
        print("Refusing: BTC_USDT position already exists.")
        return 3
    tag = uuid.uuid4().hex[:6]
    try:
        await gate_client._request(
            s, "POST", f"/futures/usdt/positions/{SYMBOL}/leverage",
            query={"leverage": "0", "cross_leverage_limit": "50"}, auth=True)
        for n in SIZES:
            left = n
            i = 0
            while left > 0:
                chunk = min(left, Decimal("1500"))
                i += 1
                await gate_client.place_order(
                    s, symbol=SYMBOL, side=OPEN_SIDE, quantity=chunk, price=None,
                    client_order_id=f"t-pc-{i}-{tag}", order_type="MARKET", time_in_force="IOC",
                    stop_loss=None, take_profit=None, stop_price_type="MARK", protection_expiration=86400)
                left -= chunk
            await asyncio.sleep(3)
            pos = await _positions(s)
            size = abs(Decimal(str(pos[0]["size"]))) if pos else Decimal(0)
            print(f"\n--- {POS_SIDE}: opened, position size={size} (wanted {n}) ---")
            if size == 0:
                continue
            res = await gate_client.close_position(
                s, symbol=SYMBOL, side=POS_SIDE, quantity=size, client_order_id=f"t-pc-cl-{tag}")
            raw = res.get("raw") or {}
            print("wrapper result:", {k: res.get(k) for k in ("ok", "status", "filled_quantity", "average_fill_price")})
            print("raw order:", json.dumps({k: raw.get(k) for k in KEYS}, ensure_ascii=False))
            await asyncio.sleep(3)
            rest = await _positions(s)
            print("position left on exchange:", rest[0]["size"] if rest else 0)
    finally:
        for p in await _positions(s):
            size = Decimal(str(p["size"]))
            for _ in range(5):
                r = await gate_client.close_position(
                    s, symbol=SYMBOL, side="LONG" if size > 0 else "SHORT", quantity=abs(size),
                    client_order_id=f"t-pc-cln-{tag}")
                await asyncio.sleep(2)
                left_p = await _positions(s)
                if not left_p:
                    break
                size = Decimal(str(left_p[0]["size"]))
        print("cleanup: final positions =", len(await _positions(s)))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
