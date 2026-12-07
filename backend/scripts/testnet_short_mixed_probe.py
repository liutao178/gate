"""Testnet probe: SHORT and MIXED cross liquidation (docs/Gate-v1.0.9-防爆仓专项.md §23.2.3).

General cross formula (free = total + sum over OTHER positions of (upl_O - mm_O)):
    long  X:  liq = (E*Q - free) / (Q * (1 - r))
    short X:  liq = (E*Q + free) / (Q * (1 + r))
    r = mm_X / (Q * mark_X)

Q1  BTC_USDT LONG + ETH_USDT SHORT in one cross account: both exchange liq_price vs the general formula.
Q2  close BTC: ETH SHORT alone must match the single-position short formula (free = total).

SAFETY
  * Testnet host only; refuses if BTC_USDT / ETH_USDT positions already exist.
  * Opens ~3000 USDT notional per leg, closes what it opened, cancels its own orders.
  * Never reads or copies LIVE credentials.

    cd backend
    $env:PYTHONPATH=(Resolve-Path .).Path; $env:PYTHONIOENCODING="utf-8"
    .\\.venv\\Scripts\\python -m scripts.testnet_short_mixed_probe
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
    return {p["contract"]: p for p in rows
            if p.get("contract") in SYMBOLS and Decimal(str(p.get("size") or 0)) != 0}


async def _account(s: SystemSetting) -> dict[str, Any]:
    return await gate_client._request(s, "GET", "/futures/usdt/accounts", auth=True) or {}


def _free_excluding(total: Decimal, pos: dict[str, dict[str, Any]], me: str) -> Decimal:
    free = total
    for sym, p in pos.items():
        if sym != me:
            free += (_d(p.get("unrealised_pnl")) or Decimal(0)) - (_d(p.get("maintenance_margin")) or Decimal(0))
    return free


def _general_formula(p: dict[str, Any], mult: Decimal, free: Decimal) -> Decimal | None:
    E, mark, mm = _d(p.get("entry_price")), _d(p.get("mark_price")), _d(p.get("maintenance_margin"))
    size = Decimal(str(p["size"]))
    if not (E and mark and mm) or size == 0:
        return None
    Q = abs(size) * mult
    r = mm / (Q * mark)
    if size > 0:  # long
        return (E * Q - free) / (Q * (1 - r))
    return (E * Q + free) / (Q * (1 + r))  # short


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

    mult = {}
    for sym in SYMBOLS:
        c = await gate_client._request(s, "GET", f"/futures/usdt/contracts/{sym}", auth=False)
        mult[sym] = Decimal(str(c["quanto_multiplier"]))
    tag = uuid.uuid4().hex[:6]
    try:
        for sym in SYMBOLS:
            await gate_client._request(
                s, "POST", f"/futures/usdt/positions/{sym}/leverage",
                query={"leverage": "0", "cross_leverage_limit": str(CROSS_LIMIT)}, auth=True)

        sides = {"BTC_USDT": "BUY", "ETH_USDT": "SELL"}  # BTC long, ETH short
        for sym in SYMBOLS:
            tk = await gate_client._request(s, "GET", "/futures/usdt/tickers", query={"contract": sym}, auth=False)
            last = Decimal(str(tk[0]["last"]))
            contracts = max((TARGET_NOTIONAL / (last * mult[sym])).to_integral_value(), Decimal("1"))
            r = await gate_client.place_order(
                s, symbol=sym, side=sides[sym], quantity=contracts, price=None,
                client_order_id=f"t-sm-{sym[:3]}-{tag}", order_type="MARKET", time_in_force="IOC",
                stop_loss=None, take_profit=None, stop_price_type="MARK", protection_expiration=86400,
            )
            check(f"open {contracts} {sym} {'long' if sides[sym] == 'BUY' else 'short'}", bool(r.get("ok")),
                  f"status={r.get('status')} {r.get('message') or ''}")
        await asyncio.sleep(4)

        pos = await _all_positions(s)
        if not check("both positions visible", set(pos) == set(SYMBOLS), str(sorted(pos))):
            return 1
        check("BTC is long, ETH is short", Decimal(str(pos["BTC_USDT"]["size"])) > 0
              and Decimal(str(pos["ETH_USDT"]["size"])) < 0)
        total = _d((await _account(s))["total"])
        print(f"total={total}")
        for sym in SYMBOLS:
            p = pos[sym]
            print(f"  {sym} size={p['size']} entry={p['entry_price']} mark={p['mark_price']} "
                  f"liq={p.get('liq_price')} mm={p.get('maintenance_margin')} upl={p.get('unrealised_pnl')}")

        # ---- Q1: mixed long + short ----
        for sym in SYMBOLS:
            p = pos[sym]
            liq_ex = _d(p.get("liq_price"))
            f = _general_formula(p, mult[sym], _free_excluding(total, pos, sym))
            single = _general_formula(p, mult[sym], total)
            d = _pct(f, liq_ex)
            print(f"[mixed] {sym}: exchange={liq_ex} general={f and round(f, 2)} single={single and round(single, 2)} "
                  f"diff={d and round(d, 4)}%")
            check(f"Q1 {sym} general formula matches exchange (mixed) within 0.05%",
                  d is not None and d < Decimal("0.05"), f"diff={d and round(d, 4)}%")

        # ---- Q2: close BTC, ETH short alone ----
        btc_size = abs(Decimal(str(pos["BTC_USDT"]["size"])))
        r = await gate_client.close_position(s, symbol="BTC_USDT", side="LONG", quantity=btc_size,
                                             client_order_id=f"t-sm-cl-{tag}")
        check("close BTC_USDT", bool(r.get("ok")), f"status={r.get('status')}")
        await asyncio.sleep(4)
        pos2 = await _all_positions(s)
        if "ETH_USDT" in pos2:
            total2 = _d((await _account(s))["total"])
            p = pos2["ETH_USDT"]
            liq_ex = _d(p.get("liq_price"))
            single = _general_formula(p, mult["ETH_USDT"], total2)
            d = _pct(single, liq_ex)
            print(f"[short alone] ETH: exchange={liq_ex} single-short={single and round(single, 2)} diff={d and round(d, 4)}%")
            check("Q2 ETH short alone matches single-position short formula within 0.05%",
                  d is not None and d < Decimal("0.05"), f"diff={d and round(d, 4)}%")
        else:
            check("Q2 ETH short still open after closing BTC", False, "ETH missing")
    finally:
        try:
            for sym, p in (await _all_positions(s)).items():
                size = Decimal(str(p["size"]))
                side = "LONG" if size > 0 else "SHORT"
                r = await gate_client.close_position(s, symbol=sym, side=side, quantity=abs(size),
                                                     client_order_id=f"t-sm-clean-{tag}")
                print(f"cleanup: flatten {sym} {side} {abs(size)} -> {r.get('status')}")
            for sym in SYMBOLS:
                for o in await gate_client.list_open_orders(s, sym):
                    if str(o.get("text", "")).startswith("t-sm"):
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
