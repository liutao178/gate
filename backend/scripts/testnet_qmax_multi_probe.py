"""Testnet probe: Q_max sizing with TWO cross positions (docs/Gate-v1.0.9-防爆仓专项.md §23.6.2, §23.14.2 D).

Scenario A: ETH_USDT long (anchor) + BTC_USDT long.   Scenario B: ETH_USDT long (anchor) + BTC_USDT short.
For the BTC leg:
    free_X   = total + (upl_ETH - mm_ETH)               # §23.2.4, ETH is "other"
    equity_X = free_X + upl_BTC
    Q_max    = equity_X / (mark - P_t(1-r))  (long)   |   equity_X / (P_t(1+r) - mark)  (short),  P_t = mark*(1 -/+ 5%)
Open BTC to room ~3%, reduce to floor(Q_max(5%)), then compare with the exchange:
    room of BTC ~5%, BTC liq vs P_t, general formula vs exchange for BOTH legs (ETH's liq moves when BTC shrinks).

SAFETY: Testnet host only; refuses if BTC/ETH positions exist; flattens everything; never touches LIVE credentials.

    cd backend
    $env:PYTHONPATH=(Resolve-Path .).Path; $env:PYTHONIOENCODING="utf-8"
    .\\.venv\\Scripts\\python -m scripts.testnet_qmax_multi_probe
"""
from __future__ import annotations

import asyncio
import sys
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from app.core.gate_client import gate_client
from app.database import SessionLocal
from app.models import SystemSetting
from scripts.testnet_qmax_probe import RESULTS, _d, check, liq_formula, q_max, room_of

BTC, ETH = "BTC_USDT", "ETH_USDT"
CROSS_LIMIT = 50
OPEN_ROOM = Decimal("0.03")
TARGET_ROOM = Decimal("0.05")
MAX_CHUNK = Decimal("1500")
R_GUESS = Decimal("0.00475")


async def _positions(s: SystemSetting) -> dict[str, dict[str, Any]]:
    rows = await gate_client._request(s, "GET", "/futures/usdt/positions", auth=True) or []
    return {p["contract"]: p for p in rows
            if p.get("contract") in (BTC, ETH) and Decimal(str(p.get("size") or 0)) != 0}


async def _total(s: SystemSetting) -> Decimal:
    return _d((await gate_client._request(s, "GET", "/futures/usdt/accounts", auth=True))["total"])


async def _last(s: SystemSetting, sym: str) -> Decimal:
    tk = await gate_client._request(s, "GET", "/futures/usdt/tickers", query={"contract": sym}, auth=False)
    return Decimal(str(tk[0]["last"]))


async def _open(s: SystemSetting, sym: str, side: str, contracts: Decimal, tag: str) -> bool:
    left, n, ok_all = contracts, 0, True
    attempts = 0
    while left > 0 and attempts < 20:
        attempts += 1
        chunk = min(left, MAX_CHUNK)
        n += 1
        r = await gate_client.place_order(
            s, symbol=sym, side=side, quantity=chunk, price=None,
            client_order_id=f"t-qmm-{sym[:1]}{n}-{tag}", order_type="MARKET", time_in_force="IOC",
            stop_loss=None, take_profit=None, stop_price_type="MARK", protection_expiration=86400)
        ok_all &= check(f"open {sym} {side} chunk {n}: {chunk}", bool(r.get("ok")),
                        f"status={r.get('status')} filled={r.get('filled_quantity')} {r.get('message') or ''}")
        if not r.get("ok"):
            return False
        # IOC orders can fill partially: keep opening only the part that actually executed.
        filled = _d(r.get("filled_quantity")) or Decimal(0)
        left -= filled if filled > 0 else chunk
    if left > 0:
        print(f"{sym} {side}: opening stopped with {left} contracts still unfilled")
        return False
    return ok_all


async def _flatten(s: SystemSetting, tag: str) -> None:
    for _ in range(4):
        pos = await _positions(s)
        if not pos:
            return
        for sym, p in pos.items():
            size = Decimal(str(p["size"]))
            await gate_client.close_position(
                s, symbol=sym, side="LONG" if size > 0 else "SHORT", quantity=abs(size),
                client_order_id=f"t-qmm-fl-{sym[:1]}-{tag}")
        await asyncio.sleep(3)


def _free_other(total: Decimal, other: dict[str, Any]) -> Decimal:
    return total + (_d(other.get("unrealised_pnl")) or Decimal(0)) - (_d(other.get("maintenance_margin")) or Decimal(0))


async def scenario(s: SystemSetting, btc_side: str, mult: dict[str, Decimal], tag: str) -> None:
    print(f"\n===== ETH long (anchor) + BTC {btc_side} =====")
    total = await _total(s)
    eth_notional = total * 8
    eth_last = await _last(s, ETH)
    eth_contracts = max((eth_notional / (eth_last * mult[ETH])).to_integral_value(rounding="ROUND_DOWN"), Decimal(1))
    print(f"total={total:.2f} -> ETH anchor {eth_contracts} contracts (~{eth_notional:.0f} USDT notional)")
    if not await _open(s, ETH, "BUY", eth_contracts, tag):
        return
    await asyncio.sleep(3)
    pos = await _positions(s)
    if ETH not in pos:
        check(f"{btc_side} ETH anchor visible", False, "missing")
        return
    total = await _total(s)
    free_est = _free_other(total, pos[ETH])
    btc_last = await _last(s, BTC)
    q0 = q_max(btc_side, btc_last, free_est, R_GUESS, OPEN_ROOM)
    contracts = (q0 / mult[BTC]).to_integral_value(rounding="ROUND_DOWN")
    print(f"free_for_BTC~{free_est:.2f} -> BTC {btc_side} {contracts} contracts for room ~{OPEN_ROOM:.0%}")
    if not await _open(s, BTC, "BUY" if btc_side == "LONG" else "SELL", contracts, tag):
        return
    await asyncio.sleep(4)

    pos = await _positions(s)
    if not check(f"{btc_side} both positions visible", set(pos) == {BTC, ETH}, str(sorted(pos))):
        return
    total = await _total(s)
    pb, pe = pos[BTC], pos[ETH]
    mark = _d(pb["mark_price"])
    mm = _d(pb["maintenance_margin"])
    Q0 = abs(Decimal(str(pb["size"]))) * mult[BTC]
    r0 = mm / (Q0 * mark)
    free = _free_other(total, pe)
    liq0 = _d(pb.get("liq_price"))
    f0 = liq_formula(btc_side, _d(pb["entry_price"]), Q0, free, r0)
    d0 = abs(f0 - liq0) / liq0 * 100 if liq0 else None
    room0 = room_of(btc_side, mark, liq0) if liq0 else None
    print(f"BTC before: size={pb['size']} mark={mark} liq={liq0} room={room0 and round(room0 * 100, 3)}% "
          f"general-formula={f0:.2f} diff={d0 and round(d0, 4)}%")
    check(f"{btc_side} BTC liq general formula vs exchange (two positions) within 0.05%",
          d0 is not None and d0 < Decimal("0.05"), f"diff={d0 and round(d0, 4)}%")
    check(f"{btc_side} BTC initial room in 2%..4%", bool(room0) and Decimal("0.02") <= room0 <= Decimal("0.04"),
          f"room={room0 and round(room0 * 100, 3)}%")

    upl_b = _d(pb.get("unrealised_pnl")) or Decimal(0)
    equity = free + upl_b
    qm = q_max(btc_side, mark, equity, r0, TARGET_ROOM)
    p_t = mark * (1 - TARGET_ROOM) if btc_side == "LONG" else mark * (1 + TARGET_ROOM)
    keep = (qm / mult[BTC]).to_integral_value(rounding="ROUND_DOWN")
    reduce_n = abs(Decimal(str(pb["size"]))) - keep
    print(f"free={free:.4f} upl_BTC={upl_b} equity={equity:.4f}; Q_max(5%)={qm:.6f} -> keep {keep}, reduce {reduce_n}; "
          f"P_t={p_t:.2f} (sizing mark={mark})")
    if not check(f"{btc_side} reduction positive", reduce_n > 0, f"reduce={reduce_n}"):
        return
    red = await gate_client.close_position(
        s, symbol=BTC, side=btc_side, quantity=reduce_n, client_order_id=f"t-qmm-red-{btc_side[0]}-{tag}")
    check(f"{btc_side} reduce {reduce_n}", bool(red.get("ok")),
          f"status={red.get('status')} filled={red.get('filled_quantity')} {red.get('message') or ''}")
    await asyncio.sleep(4)

    pos1 = await _positions(s)
    if not check(f"{btc_side} both positions after reduce", set(pos1) == {BTC, ETH}, str(sorted(pos1))):
        return
    total1 = await _total(s)
    pb1, pe1 = pos1[BTC], pos1[ETH]
    mark1 = _d(pb1["mark_price"])
    liq1 = _d(pb1.get("liq_price"))
    Q1 = abs(Decimal(str(pb1["size"]))) * mult[BTC]
    r1 = _d(pb1["maintenance_margin"]) / (Q1 * mark1)
    check(f"{btc_side} remaining == keep", abs(Decimal(str(pb1["size"]))) == keep, f"{pb1['size']} vs {keep}")
    room_ref = room_of(btc_side, mark, liq1)
    room_now = room_of(btc_side, mark1, liq1)
    dev = abs(liq1 - p_t) / p_t * 100
    print(f"BTC after: size={pb1['size']} liq={liq1} room@sizing-mark={room_ref * 100:.3f}% "
          f"room@now={room_now * 100:.3f}% dev vs P_t={dev:.4f}% mark drift={(mark1 - mark) / mark * 100:+.3f}%")
    check(f"{btc_side} room at sizing mark in 4.85%..5.4%", Decimal("0.0485") <= room_ref <= Decimal("0.054"),
          f"room={room_ref * 100:.3f}%")
    check(f"{btc_side} exchange liq within 0.15% of target P_t", dev < Decimal("0.15"), f"dev={dev:.4f}%")
    fb = liq_formula(btc_side, _d(pb1["entry_price"]), Q1, _free_other(total1, pe1), r1)
    db = abs(fb - liq1) / liq1 * 100
    check(f"{btc_side} BTC general formula vs exchange after reduce within 0.05%", db < Decimal("0.05"),
          f"formula={fb:.2f} exchange={liq1} diff={db:.4f}%")
    # ETH leg: its "other" is now the smaller BTC position
    Qe = abs(Decimal(str(pe1["size"]))) * mult[ETH]
    me = _d(pe1["mark_price"])
    re_ = _d(pe1["maintenance_margin"]) / (Qe * me)
    fe = liq_formula("LONG", _d(pe1["entry_price"]), Qe, _free_other(total1, pb1), re_)
    le = _d(pe1.get("liq_price"))
    if le:
        de = abs(fe - le) / le * 100
        check(f"{btc_side} ETH leg general formula vs exchange after BTC reduce within 0.05%", de < Decimal("0.05"),
              f"formula={fe:.2f} exchange={le} diff={de:.4f}%")
    else:
        print(f"ETH liq_price={pe1.get('liq_price')!r} (0 = far)")
    await _flatten(s, tag)


async def main() -> int:
    async with SessionLocal() as sess:
        row = await sess.scalar(select(SystemSetting).limit(1))
    if row is None:
        print("no system_settings row")
        return 2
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
        for btc_side in ("LONG", "SHORT"):
            await scenario(s, btc_side, mult, tag)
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
