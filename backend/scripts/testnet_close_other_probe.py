"""Testnet probe: what happens to position X's liq price when ANOTHER cross position is fully closed?

Static model (docs §23.2.4): equity_X = total + sum(upl of all cross) - sum(mm of the others). Closing leg B realises its
upl into `total` and releases mm_B, so X's equity grows by mm_B and X's liq price should move AWAY from the mark
(regardless of whether B was profitable). This probe checks that with BTC_USDT (X) + ETH_USDT (B), B long and B short.

    cd backend
    $env:PYTHONPATH=(Resolve-Path .).Path; $env:PYTHONIOENCODING="utf-8"
    .\\.venv\\Scripts\\python -m scripts.testnet_close_other_probe
"""
from __future__ import annotations

import asyncio
import sys
import uuid
from decimal import Decimal

from sqlalchemy import select

from app.core.gate_client import gate_client
from app.core import liq_guard as lg
from app.database import SessionLocal
from app.models import SystemSetting
from scripts.testnet_qmax_multi_probe import BTC, ETH, _flatten, _free_other, _last, _open, _positions, _total
from scripts.testnet_qmax_probe import RESULTS, check

CROSS_LIMIT = 50


async def run(s: SystemSetting, eth_side: str, mult: dict[str, Decimal], tag: str) -> None:
    print(f"\n===== BTC long (X) + ETH {eth_side} (B), then close ETH =====")
    total = await _total(s)
    eth_last = await _last(s, ETH)
    eth_n = max((total * 6 / (eth_last * mult[ETH])).to_integral_value(rounding="ROUND_DOWN"), Decimal(1))
    btc_last = await _last(s, BTC)
    btc_n = max((total * 8 / (btc_last * mult[BTC])).to_integral_value(rounding="ROUND_DOWN"), Decimal(1))
    if not await _open(s, ETH, "BUY" if eth_side == "LONG" else "SELL", eth_n, tag):
        return
    if not await _open(s, BTC, "BUY", btc_n, tag):
        return
    await asyncio.sleep(4)
    pos0 = await _positions(s)
    if not check(f"{eth_side} both positions open", set(pos0) == {BTC, ETH}, str(sorted(pos0))):
        return
    liq0 = Decimal(str(pos0[BTC]["liq_price"]))
    mark0 = Decimal(str(pos0[BTC]["mark_price"]))
    upl_eth = Decimal(str(pos0[ETH]["unrealised_pnl"]))
    mm_eth = Decimal(str(pos0[ETH]["maintenance_margin"]))
    print(f"before: BTC liq={liq0} mark={mark0} | ETH upl={upl_eth} mm={mm_eth}")

    size = Decimal(str(pos0[ETH]["size"]))
    r = await gate_client.close_position(
        s, symbol=ETH, side="LONG" if size > 0 else "SHORT", quantity=abs(size),
        client_order_id=f"t-co-{eth_side[0]}-{tag}")
    check(f"{eth_side} close ETH", bool(r.get("ok")), f"status={r.get('status')} filled={r.get('filled_quantity')}")
    await asyncio.sleep(4)
    pos1 = await _positions(s)
    if not check(f"{eth_side} only BTC remains", set(pos1) == {BTC}, str(sorted(pos1))):
        return
    liq1 = Decimal(str(pos1[BTC]["liq_price"]))
    mark1 = Decimal(str(pos1[BTC]["mark_price"]))
    print(f"after : BTC liq={liq1} mark={mark1}  (liq moved {(liq1 - liq0) / liq0 * 100:+.3f}%, mark moved {(mark1 - mark0) / mark0 * 100:+.3f}%)")
    room0 = (mark0 - liq0) / mark0
    room1 = (mark1 - liq1) / mark1
    print(f"BTC room {room0 * 100:.3f}% -> {room1 * 100:.3f}%")
    check(f"{eth_side} BTC room does not shrink after closing the other leg", room1 >= room0 - Decimal("0.0005"),
          f"{room0 * 100:.3f}% -> {room1 * 100:.3f}%")
    # formula check with the library under test (single remaining cross position)
    total1 = await _total(s)
    p = lg.from_exchange(
        {"symbol": BTC, "side": "LONG", "quantity": str(abs(Decimal(str(pos1[BTC]["size"])))),
         "entry_price": pos1[BTC]["entry_price"], "pos_margin_mode": "cross", "raw": pos1[BTC]}, mult[BTC])
    f = lg.cross_liq(p, lg.cross_equity(total1, [p], p))
    d = abs(f - liq1) / liq1 * 100
    check(f"{eth_side} liq_guard.cross_liq vs exchange after close within 0.05%", d < Decimal("0.05"),
          f"formula={f:.2f} exchange={liq1} diff={d:.4f}%")
    await _flatten(s, tag)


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
        protective_order_priority=True, max_price_deviation_pct=Decimal("0.05"), min_notional_usdt=Decimal("0"),
    )
    key, secret, base = gate_client._credentials(s)
    if "testnet" not in (base or "") or not key or not secret:
        print(f"REFUSING: not a testnet host or key missing: {base}")
        return 2
    if await _positions(s):
        print("Refusing: BTC/ETH position already exists on testnet.")
        return 3
    mult = {}
    for sym in (BTC, ETH):
        c = await gate_client._request(s, "GET", f"/futures/usdt/contracts/{sym}", auth=False)
        mult[sym] = Decimal(str(c["quanto_multiplier"]))
    tag = uuid.uuid4().hex[:6]
    try:
        for sym in (BTC, ETH):
            await gate_client._request(
                s, "POST", f"/futures/usdt/positions/{sym}/leverage",
                query={"leverage": "0", "cross_leverage_limit": str(CROSS_LIMIT)}, auth=True)
        for eth_side in ("LONG", "SHORT"):
            await run(s, eth_side, mult, tag)
    finally:
        await _flatten(s, tag)
        print("cleanup: final positions =", len(await _positions(s)))
    bad = [r for r in RESULTS if not r[1]]
    print(f"\nRESULT: {len(RESULTS) - len(bad)}/{len(RESULTS)} checks passed")
    for n, _, d in bad:
        print("  FAILED:", n, d)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
