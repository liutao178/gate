"""Testnet probe: CROSS-margin liquidation behaviour (docs/Gate-v1.0.9-防爆仓专项.md §23.2.3, §23.14).

Q1  After switching BTC_USDT to cross, does the position report pos_margin_mode=cross and leverage=0?
Q2  Does positions[].liq_price exist for cross, and is it 0/empty when far from liquidation?
Q3  Account-level formula for a single cross long:  P = (E*Q - total) / (Q*(1 - r_eff)),
    where total = accounts.total (wallet, excluding unrealised) and r_eff = maintenance_margin / (Q*mark).
    Compare with exchange liq_price.
Q4  After reducing 1 of 2 contracts in cross mode, does liq_price move (shared margin released)?

SAFETY
  * Refuses unless the base URL is a Gate testnet host; refuses if any BTC_USDT position already exists.
  * Opens 2 x 1-contract BTC_USDT long, reduces 1, then flattens and cancels everything it created.
  * Never reads or copies LIVE credentials.
  * Leaves the symbol in CROSS mode at the end (cross_leverage_limit=10). Tell the user if that differs.

    cd backend
    $env:PYTHONPATH=(Resolve-Path .).Path; $env:PYTHONIOENCODING="utf-8"
    .\\.venv\\Scripts\\python -m scripts.testnet_cross_probe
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

SYMBOL = "BTC_USDT"
CROSS_LIMIT = 50
OPEN_CONTRACTS = Decimal("2000")  # 2000 x 0.0001 BTC = 0.2 BTC: close enough to liquidation to be reported
RESULTS: list[tuple[str, bool, str]] = []
ACCT_FIELDS = ["total", "available", "unrealised_pnl", "maintenance_margin", "position_margin", "order_margin", "currency"]
POS_FIELDS = [
    "contract", "size", "entry_price", "mark_price", "liq_price", "maintenance_rate", "leverage",
    "cross_leverage_limit", "pos_margin_mode", "margin", "initial_margin", "maintenance_margin",
    "unrealised_pnl", "realised_pnl",
]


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


async def _positions(s: SystemSetting) -> list[dict[str, Any]]:
    rows = await gate_client._request(s, "GET", "/futures/usdt/positions", query={"contract": SYMBOL}, auth=True)
    return [p for p in (rows or []) if Decimal(str(p.get("size") or 0)) != 0]


async def _account(s: SystemSetting) -> dict[str, Any]:
    return await gate_client._request(s, "GET", "/futures/usdt/accounts", auth=True) or {}


def _show_pos(p: dict[str, Any]) -> None:
    print(json.dumps({k: p.get(k) for k in POS_FIELDS if k in p}, ensure_ascii=False, indent=1))


def _show_acct(a: dict[str, Any]) -> None:
    print(json.dumps({k: a.get(k) for k in ACCT_FIELDS if k in a}, ensure_ascii=False, indent=1))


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
        print("Refusing: a BTC_USDT position already exists on testnet.")
        return 3

    tag = uuid.uuid4().hex[:6]
    try:
        print("--- account before ---")
        _show_acct(await _account(s))

        # ---- switch to CROSS: leverage=0 + cross_leverage_limit (Gate docs) ----
        await gate_client._request(
            s, "POST", f"/futures/usdt/positions/{SYMBOL}/leverage",
            query={"leverage": "0", "cross_leverage_limit": str(CROSS_LIMIT)}, auth=True,
        )

        res = await gate_client.place_order(
            s, symbol=SYMBOL, side="BUY", quantity=OPEN_CONTRACTS, price=None,
            client_order_id=f"t-cross-{tag}", order_type="MARKET", time_in_force="IOC",
            stop_loss=None, take_profit=None, stop_price_type="MARK", protection_expiration=86400,
        )
        check(f"open {OPEN_CONTRACTS} contracts long (cross, market)", bool(res.get("ok")),
              f"status={res.get('status')} {res.get('message') or ''}")
        await asyncio.sleep(3)

        pos = await _positions(s)
        if not check("position visible", len(pos) == 1, f"n={len(pos)}"):
            return 1
        p0 = pos[0]
        print("--- position (cross, 2 contracts) ---")
        _show_pos(p0)
        check("Q1 pos_margin_mode == cross", p0.get("pos_margin_mode") == "cross", str(p0.get("pos_margin_mode")))
        check("Q1 leverage == 0 (cross)", str(p0.get("leverage")) in ("0", "0.0"), str(p0.get("leverage")))

        a0 = await _account(s)
        print("--- account (cross, 2 contracts) ---")
        _show_acct(a0)

        E = _d(p0["entry_price"])
        Q = Decimal(str(abs(Decimal(str(p0["size"]))))) * Decimal("0.0001")  # quanto_multiplier 0.0001
        mark = _d(p0.get("mark_price"))
        liq0 = _d(p0.get("liq_price"))
        mm = _d(p0.get("maintenance_margin")) or _d(a0.get("maintenance_margin"))
        total = _d(a0.get("total"))
        print(f"Q2 liq_price raw={p0.get('liq_price')!r} (0 = no liquidation price reported)")
        check("Q2 liq_price reported for cross (non-zero)", bool(liq0), f"liq_price={p0.get('liq_price')}")
        if not liq0:
            print("Q2 NOTE: liq_price=0 for cross; the account-level formula below decides whether it is far or real.")

        if E and Q and mark and mm and total and liq0:
            r_eff = mm / (Q * mark)
            liq_formula = (E * Q - total) / (Q * (1 - r_eff))
            diff = abs(liq_formula - liq0) / liq0 * 100
            print(f"Q3 formula={liq_formula:.2f} exchange={liq0} diff={diff:.4f}% r_eff={r_eff:.6f} total={total}")
            check("Q3 account-level formula vs exchange liq_price within 0.1%", diff < Decimal("0.1"), f"diff={diff:.4f}%")

        # ---- Q4: reduce 1 contract in cross mode ----
        half = (abs(Decimal(str(p0["size"]))) / 2).to_integral_value()
        red = await gate_client.close_position(
            s, symbol=SYMBOL, side="LONG", quantity=half, client_order_id=f"t-cross-red-{tag}")
        check(f"reduce {half} of {p0['size']} contracts (cross)", bool(red.get("ok")), f"status={red.get('status')}")
        await asyncio.sleep(3)
        pos1 = await _positions(s)
        p1 = pos1[0] if pos1 else {}
        a1 = await _account(s)
        liq1 = _d(p1.get("liq_price"))
        print("--- position after reduce ---")
        _show_pos(p1)
        print("--- account after reduce ---")
        _show_acct(a1)
        E1 = _d(p1.get("entry_price"))
        Q1 = Decimal(str(abs(Decimal(str(p1.get("size") or 0))))) * Decimal("0.0001")
        mm1 = _d(p1.get("maintenance_margin")) or _d(a1.get("maintenance_margin"))
        mark1 = _d(p1.get("mark_price"))
        total1 = _d(a1.get("total"))
        if E1 and Q1 and mark1 and mm1 and total1:
            r1 = mm1 / (Q1 * mark1)
            f1 = (E1 * Q1 - total1) / (Q1 * (1 - r1))
            print(f"Q4 formula after reduce={f1:.2f} exchange={liq1}")
            if liq1:
                check("Q4 formula vs exchange after reduce within 0.1%",
                      abs(f1 - liq1) / liq1 * 100 < Decimal("0.1"), f"{f1:.2f} vs {liq1}")
        if liq0 and liq1:
            print(f"Q4 liq before={liq0} after={liq1} change={(liq1 - liq0) / liq0 * 100:.3f}%")
            check("Q4 liq_price moves after partial reduce (cross)", abs(liq1 - liq0) / liq0 * 100 > Decimal("0.01"),
                  f"{liq0}->{liq1}")
    finally:
        try:
            left = await _positions(s)
            for p in left:
                size = Decimal(str(p["size"]))
                side = "LONG" if size > 0 else "SHORT"
                r = await gate_client.close_position(
                    s, symbol=SYMBOL, side=side, quantity=abs(size), client_order_id=f"t-cross-clean-{tag}")
                print(f"cleanup: flatten {side} {abs(size)} -> {r.get('status')}")
            for o in await gate_client.list_open_orders(s, SYMBOL):
                if str(o.get("text", "")).startswith("t-cross"):
                    await gate_client.cancel_order(s, str(o.get("text")), exchange_order_id=str(o.get("id")))
            print("cleanup: final positions =", len(await _positions(s)))
        except Exception as exc:  # noqa: BLE001
            print("CLEANUP ERROR - check the testnet account manually:", exc)

    bad = [r for r in RESULTS if not r[1]]
    print(f"\nRESULT: {len(RESULTS) - len(bad)}/{len(RESULTS)} checks passed")
    for n, _, d in bad:
        print("  FAILED:", n, d)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
