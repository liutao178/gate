"""Testnet probe: cross + isolated positions in ONE account (docs/Gate-v1.0.9-防爆仓专项.md §23.14.2 C).

liq_guard uses the account `total` for cross positions. Open question: with an isolated position present, is the
cross liquidation price computed from `total`, or from `total - isolated margin`, or something else?

Steps: ETH_USDT isolated 10x long (anchor), then BTC_USDT cross long (50x cap) sized for ~4% room, then compare
Gate's BTC liq_price with  liq = (E*Q - X)/(Q*(1-r))  for several candidates X:
    A  total
    B  total - isolated_margin(ETH)                 # isolated margin is locked, not available to the cross leg
    C  total + upl_ETH - mm_ETH                     # ETH treated like a cross leg (what the pure cross model does)
and checks that the ETH isolated liq does not move when the BTC cross leg is added.

SAFETY: Testnet host only; refuses if BTC/ETH positions exist; flattens everything; no LIVE credentials.

    cd backend
    $env:PYTHONPATH=(Resolve-Path .).Path; $env:PYTHONIOENCODING="utf-8"
    .\\.venv\\Scripts\\python -m scripts.testnet_mixed_margin_probe
"""
from __future__ import annotations

import asyncio
import sys
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from app.core import liq_guard as lg
from app.core.gate_client import gate_client
from app.database import SessionLocal
from app.models import SystemSetting
from scripts.testnet_qmax_multi_probe import BTC, ETH, _flatten, _last, _open, _positions, _total
from scripts.testnet_qmax_probe import RESULTS, _d, check, liq_formula, q_max, room_of

ISO_LEV = 10
OPEN_ROOM = Decimal("0.04")
R_GUESS = Decimal("0.00475")


async def main() -> int:
    async with SessionLocal() as sess:
        row = await sess.scalar(select(SystemSetting).limit(1))
    s = SystemSetting(
        execution_mode="TESTNET", mock_market=False,
        gate_testnet_api_key_enc=row.gate_testnet_api_key_enc, gate_testnet_api_secret_enc=row.gate_testnet_api_secret_enc,
        gate_testnet_base_url=row.gate_testnet_base_url, gate_live_api_key_enc=None, gate_live_api_secret_enc=None,
        gate_live_base_url=row.gate_live_base_url, gate_rate_limit_backoff_ms=row.gate_rate_limit_backoff_ms or 200,
        gate_write_min_interval_ms=row.gate_write_min_interval_ms or 50, protective_order_priority=True,
        max_price_deviation_pct=Decimal("0.05"), min_notional_usdt=Decimal("0"),
    )
    _, _, base = gate_client._credentials(s)
    if "testnet" not in (base or ""):
        print(f"REFUSING: not a testnet host: {base}")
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
        total0 = await _total(s)
        acct0 = await gate_client._request(s, "GET", "/futures/usdt/accounts", auth=True)
        print("account before:", {k: acct0.get(k) for k in ("total", "available", "position_margin", "order_margin", "unrealised_pnl")})

        # ETH isolated anchor: margin ~ 20% of total
        await gate_client.set_leverage(s, ETH, Decimal(ISO_LEV))
        eth_last = await _last(s, ETH)
        eth_n = ((total0 * Decimal("0.2") * ISO_LEV) / (eth_last * mult[ETH])).to_integral_value(rounding="ROUND_DOWN")
        print(f"ETH isolated {ISO_LEV}x anchor: {eth_n} contracts")
        if not await _open(s, ETH, "BUY", eth_n, tag):
            return 1
        await asyncio.sleep(3)
        pos = await _positions(s)
        if not check("ETH isolated visible", ETH in pos, ""):
            return 1
        pe0 = pos[ETH]
        check("ETH is isolated", str(pe0.get("pos_margin_mode")) == "isolated", str(pe0.get("pos_margin_mode")))
        eth_liq0 = _d(pe0["liq_price"])
        print(f"ETH alone: entry={pe0['entry_price']} liq={eth_liq0} margin={pe0.get('margin')} mm={pe0.get('maintenance_margin')}")

        # BTC cross
        await gate_client._request(
            s, "POST", f"/futures/usdt/positions/{BTC}/leverage",
            query={"leverage": "0", "cross_leverage_limit": "50"}, auth=True)
        total = await _total(s)
        btc_last = await _last(s, BTC)
        # size with the conservative candidate B so room >= ~OPEN_ROOM whichever candidate is right
        iso_margin = _d(pe0.get("margin")) or Decimal(0)
        q0 = q_max("LONG", btc_last, total - iso_margin, R_GUESS, OPEN_ROOM)
        contracts = (q0 / mult[BTC]).to_integral_value(rounding="ROUND_DOWN")
        print(f"BTC cross long {contracts} contracts for room ~{OPEN_ROOM:.0%} (sized with total - iso margin)")
        if not await _open(s, BTC, "BUY", contracts, tag):
            return 1
        await asyncio.sleep(4)
        pos = await _positions(s)
        if not check("both positions visible", set(pos) == {BTC, ETH}, str(sorted(pos))):
            return 1
        pb, pe = pos[BTC], pos[ETH]
        total1 = await _total(s)
        acct1 = await gate_client._request(s, "GET", "/futures/usdt/accounts", auth=True)
        print("account after:", {k: acct1.get(k) for k in ("total", "available", "position_margin", "order_margin", "unrealised_pnl")})
        check("BTC is cross", str(pb.get("pos_margin_mode")) == "cross", str(pb.get("pos_margin_mode")))
        mark = _d(pb["mark_price"])
        Q = abs(_d(pb["size"])) * mult[BTC]
        r = _d(pb["maintenance_margin"]) / (Q * mark)
        liq = _d(pb["liq_price"])
        room = room_of("LONG", mark, liq)
        print(f"BTC: size={pb['size']} entry={pb['entry_price']} mark={mark} liq={liq} room={room:.3%} r={r:.5f}")

        iso_m = _d(pe.get("margin")) or Decimal(0)
        upl_e, mm_e = _d(pe.get("unrealised_pnl")) or Decimal(0), _d(pe.get("maintenance_margin")) or Decimal(0)
        cands = {
            "A total": total1,
            "B total - iso_margin": total1 - iso_m,
            "C total + upl_eth - mm_eth": total1 + upl_e - mm_e,
            "D total - iso_margin + upl_eth": total1 - iso_m + upl_e,
        }
        best, best_err = None, None
        for name, x in cands.items():
            f = liq_formula("LONG", _d(pb["entry_price"]), Q, x, r)
            err = abs(f - liq) / liq * 100
            print(f"  candidate {name:34s} X={x:.4f}  formula liq={f:.2f}  diff={err:.4f}%")
            if best_err is None or err < best_err:
                best, best_err = name, err
        check("best candidate for cross liq within 0.05%", best_err is not None and best_err < Decimal("0.05"),
              f"best={best} diff={best_err:.4f}%")
        a_err = abs(liq_formula("LONG", _d(pb["entry_price"]), Q, cands["A total"], r) - liq) / liq * 100
        print(f"NOTE: the old liq_guard (candidate A, total only) would have been {a_err:.4f}% off here")

        # ETH isolated liq must not move when the cross leg appears
        eth_liq1 = _d(pe["liq_price"])
        check("ETH isolated liq unchanged by BTC cross leg", abs(eth_liq1 - eth_liq0) / eth_liq0 < Decimal("0.0005"),
              f"{eth_liq0} -> {eth_liq1}")

        # what liq_guard sees
        rows = [
            {"symbol": p["contract"], "side": "LONG", "quantity": str(abs(_d(p["size"]))),
             "entry_price": p["entry_price"], "pos_margin_mode": p.get("pos_margin_mode"), "raw": p}
            for p in (pb, pe)
        ]
        lps = [lg.from_exchange(x, mult[x["symbol"]]) for x in rows]
        for lp in lps:
            st, rm = lg.room_status(lp)
            print(f"  liq_guard sees {lp.symbol} mode={lp.mode} status={st} room={rm and round(rm * 100, 3)}%")
        cross = [lp for lp in lps if lp.mode == "cross"]
        eq = lg.cross_equity(total1, cross, cross[0], [lp for lp in lps if lp.mode == "isolated"])
        cl = lg.cross_liq(cross[0], eq)
        err_gc = abs(cl - liq) / liq * 100
        print(f"  liq_guard.cross_equity={eq:.4f} -> cross_liq={cl:.2f} vs exchange {liq} diff={err_gc:.4f}%")
        check("liq_guard.cross_liq vs exchange (mixed account) within 0.05%", err_gc < Decimal("0.05"),
              f"diff={err_gc:.4f}%")
    finally:
        await _flatten(s, tag)
        await gate_client.set_leverage(s, ETH, Decimal(5))
        await gate_client._request(
            s, "POST", f"/futures/usdt/positions/{BTC}/leverage",
            query={"leverage": "0", "cross_leverage_limit": "50"}, auth=True)
        print("cleanup: final positions =", len(await _positions(s)))
    bad = [x for x in RESULTS if not x[1]]
    print(f"\nRESULT: {len(RESULTS) - len(bad)}/{len(RESULTS)} checks passed")
    for n, _, d in bad:
        print("  FAILED:", n, d)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
