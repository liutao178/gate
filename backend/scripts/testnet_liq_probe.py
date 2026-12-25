"""Testnet probe for the 防爆仓专项 open questions (docs/Gate-v1.0.9-防爆仓专项.md §23.14).

Q1  positions[].liq_price / maintenance_rate / mark_price / margin fields: present? what do they mean?
Q2  isolated liq price: does exchange liq_price match  E*(1-1/L)/(1-mmr)  (long)?
Q3  isolated reduce-only partial close: does liq_price move (margin released proportionally) or not?
Q4  WS positions push: which fields arrive?

SAFETY
  * Refuses unless the resolved base URL is a Gate testnet host.
  * Refuses to run if a position already exists on the testnet symbol.
  * Opens 2 x 1-contract BTC_USDT long, reduces 1, then flattens and cancels everything it created.
  * Never reads or copies LIVE credentials.

    cd backend
    $env:PYTHONPATH=(Resolve-Path .).Path; $env:PYTHONIOENCODING="utf-8"
    .\\.venv\\Scripts\\python -m scripts.testnet_liq_probe
"""
from __future__ import annotations

import asyncio
import json
import sys
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from app.core.gate_client import gate_client
from app.database import SessionLocal
from app.models import SystemSetting
from scripts.testnet_e2e import _ws_listener  # reuse the private WS subscriber

SYMBOL = "BTC_USDT"
LEVERAGE = 10
RESULTS: list[tuple[str, bool, str]] = []

POS_FIELDS = [
    "contract", "size", "entry_price", "mark_price", "liq_price", "maintenance_rate",
    "leverage", "cross_leverage_limit", "pos_margin_mode", "margin", "initial_margin",
    "maintenance_margin", "unrealised_pnl", "realised_pnl", "risk_limit", "lever", "mode",
]


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail else ""))
    return ok


def _d(v: Any) -> Decimal | None:
    try:
        return Decimal(str(v))
    except Exception:  # noqa: BLE001
        return None


async def _positions(s: SystemSetting) -> list[dict[str, Any]]:
    rows = await gate_client._request(s, "GET", "/futures/usdt/positions", query={"contract": SYMBOL}, auth=True)
    return [p for p in (rows or []) if Decimal(str(p.get("size") or 0)) != 0]


def _show(p: dict[str, Any]) -> None:
    print(json.dumps({k: p.get(k) for k in POS_FIELDS if k in p}, ensure_ascii=False, indent=1))


def _formula_long(entry: Decimal, lev: Decimal, mmr: Decimal) -> Decimal:
    return entry * (1 - 1 / lev) / (1 - mmr)


async def main() -> int:
    async with SessionLocal() as sess:
        row = await sess.scalar(select(SystemSetting).limit(1))
    if row is None:
        print("no system_settings row")
        return 2
    s = SystemSetting(
        execution_mode="TESTNET",
        mock_market=False,
        gate_testnet_api_key_enc=row.gate_testnet_api_key_enc,
        gate_testnet_api_secret_enc=row.gate_testnet_api_secret_enc,
        gate_testnet_base_url=row.gate_testnet_base_url,
        gate_live_api_key_enc=None,  # LIVE credentials deliberately NOT copied
        gate_live_api_secret_enc=None,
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
    print(f"base={base} symbol={SYMBOL}")

    if await _positions(s):
        print("Refusing: a position already exists on the testnet symbol.")
        return 3

    events: dict[str, list[dict[str, Any]]] = {}
    stop_ws = asyncio.Event()
    ws_task = asyncio.create_task(_ws_listener(s, events, stop_ws))
    await asyncio.sleep(3)
    tag = uuid.uuid4().hex[:6]
    opened = False
    try:
        # ---- isolated leverage ----
        lev_res = await gate_client._request(
            s, "POST", f"/futures/usdt/positions/{SYMBOL}/leverage",
            query={"leverage": str(LEVERAGE)}, auth=True,
        )
        print("set leverage response keys:", sorted((lev_res or {}).keys()))

        # ---- open 2 contracts long (marketable limit, no SL/TP) ----
        tk = await gate_client._request(s, "GET", "/futures/usdt/tickers", query={"contract": SYMBOL}, auth=False)
        last = Decimal(str(tk[0]["last"]))
        px = (last * Decimal("1.002")).quantize(Decimal("0.1"))
        res = await gate_client.place_order(
            s, symbol=SYMBOL, side="BUY", quantity=Decimal("2"), price=px,
            client_order_id=f"t-liq-{tag}", order_type="LIMIT", time_in_force="GTC",
            stop_loss=None, take_profit=None, stop_price_type="MARK", protection_expiration=86400,
        )
        opened = bool(res.get("ok"))
        check("open 2 contracts long", opened, f"status={res.get('status')} {res.get('message') or ''}")
        await asyncio.sleep(3)

        # ---- Q1: field presence at 2 contracts ----
        pos_list = await _positions(s)
        if not check("position visible", len(pos_list) == 1, f"n={len(pos_list)}"):
            return 1
        p0 = pos_list[0]
        print("--- raw position (2 contracts) ---")
        _show(p0)
        for f in ("liq_price", "maintenance_rate", "mark_price", "entry_price", "leverage"):
            check(f"Q1 field present: {f}", f in p0 and p0.get(f) not in (None, ""), f"{f}={p0.get(f)}")

        entry = _d(p0["entry_price"])
        lev = _d(p0["leverage"])
        # `maintenance_rate` on the position is NOT the effective rate (the exchange returns the
        # table's maximum there, e.g. 0.083); r_eff = maintenance_margin / notional is what the liq
        # formulas (and liq_guard) actually use (validated in testnet_open_check_probe).
        mm0 = _d(p0.get("maintenance_margin"))
        size0 = abs(_d(p0.get("size")) or Decimal(0))
        liq0 = _d(p0.get("liq_price"))
        mark0 = _d(p0.get("mark_price"))
        contract = await gate_client._request(s, "GET", f"/futures/usdt/contracts/{SYMBOL}", auth=False)
        mult = Decimal(str((contract or {}).get("quanto_multiplier") or 1))
        r_eff = mm0 / (size0 * mult * mark0) if (mm0 is not None and size0 > 0 and mark0) else None
        check("Q1 leverage is isolated (>0)", bool(lev and lev > 0), f"leverage={lev} cross_leverage_limit={p0.get('cross_leverage_limit')} pos_margin_mode={p0.get('pos_margin_mode')}")

        # ---- Q2: formula vs exchange ----
        if entry and lev and r_eff and liq0:
            f_liq = _formula_long(entry, lev, r_eff)
            diff = abs(f_liq - liq0) / liq0 * 100
            print(f"Q2 formula={f_liq:.2f} exchange={liq0} diff={diff:.3f}%  (mark={mark0} r_eff={r_eff:.6f})")
            check("Q2 formula vs exchange liq_price within 0.3%", diff < Decimal("0.3"), f"diff={diff:.3f}%")
            dist_ex = (mark0 - liq0) / mark0 * 100 if mark0 else None
            print(f"Q2 liq distance (exchange) = {dist_ex:.2f}% of mark" if dist_ex else "")

        # ---- Q3: reduce 1 of 2 contracts (reduce-only) ----
        red = await gate_client.close_position(
            s, symbol=SYMBOL, side="LONG", quantity=Decimal("1"), client_order_id=f"t-liq-red-{tag}",
        )
        check("reduce 1 contract (reduce-only)", bool(red.get("ok")), f"status={red.get('status')}")
        await asyncio.sleep(3)
        pos_list = await _positions(s)
        p1 = pos_list[0] if pos_list else {}
        liq1 = _d(p1.get("liq_price"))
        lev1 = _d(p1.get("leverage"))
        print("--- raw position (after reduce to 1 contract) ---")
        _show(p1)
        if liq0 and liq1:
            moved = abs(liq1 - liq0) / liq0 * 100
            print(f"Q3 liq before={liq0} after={liq1} moved={moved:.3f}%  leverage before={lev} after={lev1}")
            check("Q3 liq_price unchanged by partial reduce (isolated, margin released pro-rata)",
                  moved < Decimal("0.05"), f"moved={moved:.3f}%")
            if moved >= Decimal("0.05"):
                check("Q3 liq_price moved by partial reduce (margin kept in position)", True, f"{liq0}->{liq1}")

        # ---- Q4: WS positions payload ----
        await asyncio.sleep(2)
    finally:
        # cleanup: flatten whatever is left, cancel our orders
        try:
            left = await _positions(s)
            for p in left:
                size = Decimal(str(p["size"]))
                side = "LONG" if size > 0 else "SHORT"
                r = await gate_client.close_position(
                    s, symbol=SYMBOL, side=side, quantity=abs(size), client_order_id=f"t-liq-clean-{tag}")
                print(f"cleanup: flatten {side} {abs(size)} -> {r.get('status')}")
            for o in await gate_client.list_open_orders(s, SYMBOL):
                if str(o.get("text", "")).startswith("t-liq"):
                    await gate_client.cancel_order(s, str(o.get("text")), exchange_order_id=str(o.get("id")))
            print("cleanup: final positions =", len(await _positions(s)))
        except Exception as exc:  # noqa: BLE001
            print("CLEANUP ERROR - check the testnet account manually:", exc)
        stop_ws.set()
        try:
            await asyncio.wait_for(ws_task, timeout=10)
        except Exception:  # noqa: BLE001
            pass

    print("\n=== WS positions payload (testnet) ===")
    evs = events.get("positions", [])
    print(f"events={len(evs)}")
    for i, e in enumerate(evs[:4]):
        print(f"  event[{i}] keys:", sorted(e.keys())[:40])
    have = set().union(*[set(e) for e in evs]) if evs else set()
    check("Q4 WS positions push received", bool(evs))
    if evs:
        want = {"contract", "size", "entry_price", "liq_price", "maintenance_rate", "leverage"}
        check("Q4 WS positions carry liq_price/maintenance_rate", want <= have,
              f"missing={sorted(want - have)}")
        if "mark_price" not in have:
            print("  note: WS positions do not carry mark_price (liq_guard reads REST positions instead)")

    bad = [r for r in RESULTS if not r[1]]
    print(f"\nRESULT: {len(RESULTS) - len(bad)}/{len(RESULTS)} checks passed")
    for n, _, d in bad:
        print("  FAILED:", n, d)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
