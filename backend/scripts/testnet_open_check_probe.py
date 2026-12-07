"""Testnet-only: verify the PRE-OPEN isolated liquidation estimate used by RiskGuard rules 19/20 (docs §23.5).

It opens a small isolated position through the real code path (`gate_client.set_leverage` -> market order) at
several leverages, long and short, and compares Gate's `liq_price` with `liq_guard.projected_isolated_liq`.

  - with the position's own effective r (= maintenance_margin / (Q * mark)) the formula must match Gate closely
  - with the conservative assumed r (default 0.5%) the estimate must be on the dangerous side (closer to entry)

Refuses to run on a non-testnet host or if BTC_USDT already has a position. Flattens at the end.
"""
from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from app.core import liq_guard as lg
from app.core.gate_client import gate_client
from app.database import SessionLocal
from app.models import SystemSetting
from scripts.testnet_qmax_probe import RESULTS, check

SYMBOL = "BTC_USDT"
CONTRACTS = Decimal("150")  # 5x needs ~144 USDT margin; the Testnet account is small
R_ASSUMED = Decimal("0.005")


def _d(v: Any) -> Decimal:
    return Decimal(str(v))


async def _pos(s: SystemSetting) -> dict[str, Any] | None:
    rows = await gate_client._request(s, "GET", "/futures/usdt/positions", query={"contract": SYMBOL}, auth=True)
    rows = [p for p in (rows or []) if _d(p.get("size") or 0) != 0]
    return rows[0] if rows else None


async def _flatten(s: SystemSetting, tag: str) -> None:
    for i in range(4):
        p = await _pos(s)
        if not p:
            return
        size = _d(p["size"])
        await gate_client.close_position(
            s, symbol=SYMBOL, side="LONG" if size > 0 else "SHORT", quantity=abs(size),
            client_order_id=f"t-oc-fl{i}-{tag}")
        await asyncio.sleep(3)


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
    if await _pos(s):
        print("Refusing: BTC_USDT position already exists on testnet.")
        return 3
    tag = uuid.uuid4().hex[:6]
    n = 0
    try:
        for side in ("LONG", "SHORT"):
            for lev in (5, 10, 20):
                n += 1
                print(f"\n== {side} {lev}x ==")
                await gate_client.set_leverage(s, SYMBOL, Decimal(lev))
                res = await gate_client.place_order(
                    s, symbol=SYMBOL, side="BUY" if side == "LONG" else "SELL", quantity=CONTRACTS, price=None,
                    client_order_id=f"t-oc-{n}-{tag}", order_type="MARKET", time_in_force="IOC",
                    stop_loss=None, take_profit=None, stop_price_type="MARK", protection_expiration=86400)
                if not check(f"{side} {lev}x opened", bool(res.get("ok")), f"{res.get('status')} {res.get('message') or ''}"):
                    continue
                await asyncio.sleep(3)
                p = await _pos(s)
                if not check(f"{side} {lev}x position visible", p is not None, ""):
                    continue
                entry, mark, liq = _d(p["entry_price"]), _d(p["mark_price"]), _d(p["liq_price"])
                mm, size = _d(p["maintenance_margin"]), abs(_d(p["size"]))
                mult = _d("0.0001")
                r_eff = mm / (size * mult * mark)
                print(f"exchange: entry={entry} mark={mark} liq={liq} mode={p.get('pos_margin_mode')} lev={p.get('leverage')} r_eff={r_eff:.6f}")
                check(f"{side} {lev}x is isolated", str(p.get("pos_margin_mode")) == "isolated", str(p.get("pos_margin_mode")))
                exact = lg.projected_isolated_liq(side, entry, Decimal(lev), r_eff)
                err = abs(exact - liq) / liq
                check(f"{side} {lev}x formula(r_eff) vs exchange liq", err < Decimal("0.001"), f"{exact:.2f} vs {liq} err={err:.5%}")
                cons = lg.projected_isolated_liq(side, entry, Decimal(lev), R_ASSUMED)
                safe = (cons >= liq) if side == "LONG" else (cons <= liq)
                check(f"{side} {lev}x assumed r={R_ASSUMED} is conservative", safe, f"{cons:.2f} vs exchange {liq}")
                print(f"projected room (assumed r) = {lg.projected_room(side, entry, Decimal(lev), R_ASSUMED):.4%}")
                await _flatten(s, f"{tag}{n}")
    finally:
        await _flatten(s, tag)
        await gate_client.set_leverage(s, SYMBOL, Decimal(5))
        print("cleanup: exchange position =", await _pos(s))
    bad = [r for r in RESULTS if not r[1]]
    print(f"\nRESULT: {len(RESULTS) - len(bad)}/{len(RESULTS)} checks passed")
    for name, _, d in bad:
        print("  FAILED:", name, d)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
