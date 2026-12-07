"""Testnet probe: MULTI-position CROSS liquidation (docs/Gate-v1.0.9-防爆仓专项.md §23.2.3).

Single-position check passed on 2026-12-07. This checks two symbols sharing one cross account.

For a long X with other positions O (fixed marks), liq_X solves:
    total + (P-E_X)*Q_X + sum_O(upl_O) = P*Q_X*r_X + sum_O(mm_O)
  =>  P = (E_X*Q_X - free) / (Q_X*(1 - r_X)),   free = total + sum_O(upl_O - mm_O)
  r_X = mm_X / (Q_X * mark_X)
With no other positions free == total (the single-position formula).

Q1  exchange liq_price for each symbol vs the multi-position formula (expect ~0%)
Q2  the single-position formula (ignoring others) vs exchange: how far off is it when others are open?
Q3  after closing the other symbol, the remaining symbol's liq matches the single formula again.

SAFETY
  * Refuses unless testnet host; refuses if any BTC_USDT / ETH_USDT position already exists.
  * Opens BTC_USDT and ETH_USDT longs (~3000 USDT notional each), closes ETH, then flattens everything it opened.
  * Never reads or copies LIVE credentials.

    cd backend
    $env:PYTHONPATH=(Resolve-Path .).Path; $env:PYTHONIOENCODING="utf-8"
    .\\.venv\\Scripts\\python -m scripts.testnet_multi_cross_probe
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

SYMBOLS = ["BTC_USDT", "ETH_USDT"]
CROSS_LIMIT = 50
TARGET_NOTIONAL = Decimal("3000")
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail else ""))
    return ok


def _d(v: Any) -> Decimal | None:
    try:
        if v in (None, ""):
            return None
        return Decimal(str(v))
    except Exception:  # noqa: BLE001
        return None


async def _all_positions(s: SystemSetting) -> dict[str, dict[str, Any]]:
    rows = await gate_client._request(s, "GET", "/futures/usdt/positions", auth=True) or []
    out: dict[str, dict[str, Any]] = {}
    for p in rows:
        if p.get("contract") in SYMBOLS and Decimal(str(p.get("size") or 0)) != 0:
            out[p["contract"]] = p
    return out


async def _account(s: SystemSetting) -> dict[str, Any]:
    return await gate_client._request(s, "GET", "/futures/usdt/accounts", auth=True) or {}


def _qty_btc(p: dict[str, Any], mult: Decimal) -> Decimal:
    return abs(Decimal(str(p["size"]))) * mult


def _formula(p: dict[str, Any], mult: Decimal, free: Decimal) -> Decimal | None:
    """Long liquidation price given 'free' = equity not tied to this position's margin."""
    E, mark, mm = _d(p.get("entry_price")), _d(p.get("mark_price")), _d(p.get("maintenance_margin"))
    if not (E and mark and mm):
        return None
    Q = _qty_btc(p, mult)
    r = mm / (Q * mark)
    return (E * Q - free) / (Q * (1 - r))


def _others_free(total: Decimal, pos: dict[str, dict[str, Any]], me: str) -> Decimal:
    free = total
    for sym, p in pos.items():
        if sym == me:
            continue
        free += (_d(p.get("unrealised_pnl")) or Decimal(0)) - (_d(p.get("maintenance_margin")) or Decimal(0))
    return free


async def _multipliers(s: SystemSetting) -> dict[str, Decimal]:
    out = {}
    for sym in SYMBOLS:
        c = await gate_client._request(s, "GET", f"/futures/usdt/contracts/{sym}", auth=False)
        out[sym] = Decimal(str(c["quanto_multiplier"]))
    return out


def _report(label: str, pos: dict[str, dict[str, Any]], total: Decimal, mult: dict[str, Decimal]) -> dict[str, tuple]:
    res = {}
    for sym, p in pos.items():
        liq_ex = _d(p.get("liq_price"))
        f_multi = _formula(p, mult[sym], _others_free(total, pos, sym))
        f_single = _formula(p, mult[sym], total)
        res[sym] = (liq_ex, f_multi, f_single)
        print(f"{label} {sym}: exchange={liq_ex} multi={f_multi and round(f_multi, 2)} single={f_single and round(f_single, 2)}")
    return res


def _pct(a: Decimal | None, b: Decimal | None) -> Decimal | None:
    if a is None or b is None or b == 0:
        return None
    return abs(a - b) / b * 100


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
    print(f"base={base} symbols={SYMBOLS}")

    if await _all_positions(s):
        print("Refusing: BTC_USDT/ETH_USDT position already exists on testnet.")
        return 3

    mult = await _multipliers(s)
    print("multipliers:", {k: str(v) for k, v in mult.items()})
    tag = uuid.uuid4().hex[:6]
    opened: list[str] = []
    try:
        # cross mode on both symbols
        for sym in SYMBOLS:
            await gate_client._request(
                s, "POST", f"/futures/usdt/positions/{sym}/leverage",
                query={"leverage": "0", "cross_leverage_limit": str(CROSS_LIMIT)}, auth=True)

        for sym in SYMBOLS:
            tk = await gate_client._request(s, "GET", "/futures/usdt/tickers", query={"contract": sym}, auth=False)
            last = Decimal(str(tk[0]["last"]))
            contracts = (TARGET_NOTIONAL / (last * mult[sym])).to_integral_value()
            contracts = max(contracts, Decimal("1"))
            r = await gate_client.place_order(
                s, symbol=sym, side="BUY", quantity=contracts, price=None,
                client_order_id=f"t-multi-{sym[:3]}-{tag}", order_type="MARKET", time_in_force="IOC",
                stop_loss=None, take_profit=None, stop_price_type="MARK", protection_expiration=86400,
            )
            check(f"open {contracts} {sym} long (cross)", bool(r.get("ok")), f"status={r.get('status')} {r.get('message') or ''}")
            opened.append(sym)
        await asyncio.sleep(4)

        pos = await _all_positions(s)
        if not check("both positions visible", set(pos) == set(SYMBOLS), str(sorted(pos))):
            return 1
        for sym in SYMBOLS:
            check(f"{sym} is cross", pos[sym].get("pos_margin_mode") == "cross", str(pos[sym].get("pos_margin_mode")))
        a = await _account(s)
        total = _d(a["total"])
        print(f"account total={total} unrealised={a.get('unrealised_pnl')} maint={a.get('maintenance_margin')}")
        for sym in SYMBOLS:
            print(f"  {sym} size={pos[sym]['size']} entry={pos[sym]['entry_price']} mark={pos[sym]['mark_price']} "
                  f"liq={pos[sym].get('liq_price')} mm={pos[sym].get('maintenance_margin')} upl={pos[sym].get('unrealised_pnl')}")

        # ---- Q1 / Q2 with both open ----
        res = _report("[both open]", pos, total, mult)
        for sym in SYMBOLS:
            liq_ex, f_multi, f_single = res[sym]
            check(f"Q1 {sym} multi-position formula matches exchange within 0.05%",
                  bool(liq_ex) and _pct(f_multi, liq_ex) is not None and _pct(f_multi, liq_ex) < Decimal("0.05"),
                  f"exchange={liq_ex} multi={f_multi and round(f_multi, 2)} diff={_pct(f_multi, liq_ex) and round(_pct(f_multi, liq_ex), 4)}%")
            d_single = _pct(f_single, liq_ex)
            print(f"Q2 {sym}: single-position formula off by {d_single and round(d_single, 3)}% when another position is open")

        # ---- Q3: close ETH, BTC should match the single formula ----
        eth = pos["ETH_USDT"]
        q = (abs(Decimal(str(eth["size"]))))
        r = await gate_client.close_position(s, symbol="ETH_USDT", side="LONG", quantity=q,
                                             client_order_id=f"t-multi-cl-{tag}")
        check("close ETH_USDT fully", bool(r.get("ok")), f"status={r.get('status')}")
        opened = [x for x in opened if x != "ETH_USDT"]
        await asyncio.sleep(4)
        pos2 = await _all_positions(s)
        a2 = await _account(s)
        total2 = _d(a2["total"])
        if "BTC_USDT" in pos2:
            res2 = _report("[ETH closed]", pos2, total2, mult)
            liq_ex, f_multi, f_single = res2["BTC_USDT"]
            dd = _pct(f_single, liq_ex)
            check("Q3 BTC after ETH closed matches single formula within 0.05%",
                  dd is not None and dd < Decimal("0.05"), f"exchange={liq_ex} single={f_single and round(f_single, 2)} diff={dd and round(dd, 4)}%")
        else:
            check("Q3 BTC still open after closing ETH", False, "BTC position missing")
    finally:
        try:
            for sym, p in (await _all_positions(s)).items():
                size = Decimal(str(p["size"]))
                side = "LONG" if size > 0 else "SHORT"
                r = await gate_client.close_position(s, symbol=sym, side=side, quantity=abs(size),
                                                     client_order_id=f"t-multi-clean-{tag}")
                print(f"cleanup: flatten {sym} {side} {abs(size)} -> {r.get('status')}")
            for sym in SYMBOLS:
                for o in await gate_client.list_open_orders(s, sym):
                    if str(o.get("text", "")).startswith("t-multi"):
                        await gate_client.cancel_order(s, str(o.get("text")), exchange_order_id=str(o.get("id")))
            print("cleanup: remaining positions =", len(await _all_positions(s)))
        except Exception as exc:  # noqa: BLE001
            print("CLEANUP ERROR - check the testnet account manually:", exc)

    bad = [r for r in RESULTS if not r[1]]
    print(f"\nRESULT: {len(RESULTS) - len(bad)}/{len(RESULTS)} checks passed")
    for n, _, d in bad:
        print("  FAILED:", n, d)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
