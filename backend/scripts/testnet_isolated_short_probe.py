"""Testnet probe: ISOLATED short liquidation (docs/Gate-v1.0.9-防爆仓专项.md §23.2.2).

Isolated positions do not share margin, so each liq uses only its own margin M:
    long  X:  liq = (E*Q - M) / (Q * (1 - r))
    short X:  liq = (E*Q + M) / (Q * (1 + r))
    r = mm_X / (Q * mark_X),  M = positions[].margin (own isolated margin)

Q1  BTC_USDT SHORT + ETH_USDT LONG, both isolated: exchange liq vs formula.
Q2  Close ETH: BTC (isolated) liq must not move (independence).

SAFETY
  * Testnet host only; refuses if BTC_USDT / ETH_USDT positions already exist.
  * Opens ~3000 USDT notional per leg, closes what it opened, cancels its own orders.
  * Never reads or copies LIVE credentials.

    cd backend
    $env:PYTHONPATH=(Resolve-Path .).Path; $env:PYTHONIOENCODING="utf-8"
    .\\.venv\\Scripts\\python -m scripts.testnet_isolated_short_probe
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
ISO_LEVERAGE = 10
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


def _isolated_formula(p: dict[str, Any], mult: Decimal) -> Decimal | None:
    E, mark, M = _d(p.get("entry_price")), _d(p.get("mark_price")), _d(p.get("margin"))
    mm = _d(p.get("maintenance_margin"))
    size = Decimal(str(p["size"]))
    if not (E and mark and M and mm) or size == 0:
        return None
    Q = abs(size) * mult
    r = mm / (Q * mark)
    if size > 0:
        return (E * Q - M) / (Q * (1 - r))
    return (E * Q + M) / (Q * (1 + r))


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
        # isolated: leverage > 0 with no cross_leverage_limit
        for sym in SYMBOLS:
            await gate_client._request(
                s, "POST", f"/futures/usdt/positions/{sym}/leverage",
                query={"leverage": str(ISO_LEVERAGE)}, auth=True)

        sides = {"BTC_USDT": "SELL", "ETH_USDT": "BUY"}  # BTC short, ETH long, both isolated
        for sym in SYMBOLS:
            tk = await gate_client._request(s, "GET", "/futures/usdt/tickers", query={"contract": sym}, auth=False)
            last = Decimal(str(tk[0]["last"]))
            contracts = max((TARGET_NOTIONAL / (last * mult[sym])).to_integral_value(), Decimal("1"))
            r = await gate_client.place_order(
                s, symbol=sym, side=sides[sym], quantity=contracts, price=None,
                client_order_id=f"t-iso-{sym[:3]}-{tag}", order_type="MARKET", time_in_force="IOC",
                stop_loss=None, take_profit=None, stop_price_type="MARK", protection_expiration=86400,
            )
            check(f"open {contracts} {sym} {'short' if sides[sym] == 'SELL' else 'long'} (isolated)",
                  bool(r.get("ok")), f"status={r.get('status')} {r.get('message') or ''}")
        await asyncio.sleep(4)

        pos = await _all_positions(s)
        if not check("both positions visible", set(pos) == set(SYMBOLS), str(sorted(pos))):
            return 1
        for sym in SYMBOLS:
            check(f"{sym} is isolated", pos[sym].get("pos_margin_mode") == "isolated",
                  f"mode={pos[sym].get('pos_margin_mode')} leverage={pos[sym].get('leverage')}")
            check(f"{sym} has own margin > 0", (_d(pos[sym].get("margin")) or 0) > 0,
                  f"margin={pos[sym].get('margin')}")
        for sym in SYMBOLS:
            p = pos[sym]
            print(f"  {sym} size={p['size']} entry={p['entry_price']} mark={p['mark_price']} "
                  f"liq={p.get('liq_price')} margin={p.get('margin')} mm={p.get('maintenance_margin')}")

        # ---- Q1 ----
        btc_liq_before = _d(pos["BTC_USDT"].get("liq_price"))
        for sym in SYMBOLS:
            p = pos[sym]
            liq_ex = _d(p.get("liq_price"))
            f = _isolated_formula(p, mult[sym])
            d = _pct(f, liq_ex)
            print(f"[isolated] {sym}: exchange={liq_ex} formula={f and round(f, 2)} diff={d and round(d, 4)}%")
            check(f"Q1 {sym} isolated formula matches exchange within 0.05%",
                  d is not None and d < Decimal("0.05"), f"diff={d and round(d, 4)}%")

        # ---- Q2: close ETH long, BTC isolated short must not move ----
        eth_size = abs(Decimal(str(pos["ETH_USDT"]["size"])))
        r = await gate_client.close_position(s, symbol="ETH_USDT", side="LONG", quantity=eth_size,
                                             client_order_id=f"t-iso-cl-{tag}")
        check("close ETH_USDT", bool(r.get("ok")), f"status={r.get('status')}")
        await asyncio.sleep(4)
        pos2 = await _all_positions(s)
        if "BTC_USDT" in pos2:
            b2 = pos2["BTC_USDT"]
            liq_after = _d(b2.get("liq_price"))
            move = _pct(liq_after, btc_liq_before)
            f2 = _isolated_formula(b2, mult["BTC_USDT"])
            d2 = _pct(f2, liq_after)
            print(f"[independence] BTC liq before={btc_liq_before} after={liq_after} move={move and round(move, 4)}% "
                  f"formula={f2 and round(f2, 2)} diff={d2 and round(d2, 4)}%")
            check("Q2 BTC isolated liq unchanged after closing ETH (within 0.01%)",
                  move is not None and move < Decimal("0.01"), f"move={move and round(move, 4)}%")
            check("Q2 BTC isolated formula still matches within 0.05%",
                  d2 is not None and d2 < Decimal("0.05"), f"diff={d2 and round(d2, 4)}%")
        else:
            check("Q2 BTC still open after closing ETH", False, "BTC missing")
    finally:
        try:
            for sym, p in (await _all_positions(s)).items():
                size = Decimal(str(p["size"]))
                side = "LONG" if size > 0 else "SHORT"
                r = await gate_client.close_position(s, symbol=sym, side=side, quantity=abs(size),
                                                     client_order_id=f"t-iso-clean-{tag}")
                print(f"cleanup: flatten {sym} {side} {abs(size)} -> {r.get('status')}")
            for sym in SYMBOLS:
                for o in await gate_client.list_open_orders(s, sym):
                    if str(o.get("text", "")).startswith("t-iso"):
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
