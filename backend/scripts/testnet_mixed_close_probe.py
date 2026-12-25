"""Testnet probe: close the ISOLATED leg for real, check the remaining CROSS leg's liquidation room.

docs/Gate-v1.0.9-防爆仓专项.md §23.14.2 C left this uncovered: `liq_guard.simulate_remove` assumes
that closing an isolated leg moves its unrealised PnL into `total` and stops deducting its margin,
but only the "margin not deducted" half was measured (testnet_mixed_margin_probe). This probe
opens ETH isolated + BTC cross, asks `simulate_remove` for the predicted BTC room after the
isolated leg is gone, closes the ETH leg on the exchange, and compares the prediction with the
exchange's own BTC liq_price afterwards.

SAFETY: Testnet host only; refuses if BTC/ETH positions already exist; flattens everything.

    cd backend
    $env:PYTHONPATH=(Resolve-Path .).Path; $env:PYTHONIOENCODING="utf-8"
    .\\.venv\\Scripts\\python -m scripts.testnet_mixed_close_probe
"""
from __future__ import annotations

import asyncio
import sys
import uuid
from decimal import Decimal

from sqlalchemy import select

from app.core import liq_guard as lg
from app.core.gate_client import gate_client
from app.database import SessionLocal
from app.models import SystemSetting
from scripts.testnet_qmax_multi_probe import BTC, ETH, _flatten, _last, _open, _positions, _total
from scripts.testnet_qmax_probe import RESULTS, _d, check, q_max

ISO_LEV = 10
OPEN_ROOM = Decimal("0.05")
R_GUESS = Decimal("0.00475")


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

    def liq_positions(rows: dict[str, dict]) -> list[lg.LiqPos]:
        wrapped = [
            {"symbol": p["contract"], "side": "LONG", "quantity": str(abs(_d(p["size"]))),
             "entry_price": p["entry_price"], "pos_margin_mode": p.get("pos_margin_mode"), "raw": p}
            for p in rows.values()
        ]
        return [lg.from_exchange(x, mult[x["symbol"]]) for x in wrapped]

    tag = uuid.uuid4().hex[:6]
    try:
        total0 = await _total(s)

        # ETH isolated anchor (~20% of total as margin)
        await gate_client.set_leverage(s, ETH, Decimal(ISO_LEV))
        eth_last = await _last(s, ETH)
        eth_n = ((total0 * Decimal("0.2") * ISO_LEV) / (eth_last * mult[ETH])).to_integral_value(rounding="ROUND_DOWN")
        print(f"ETH isolated {ISO_LEV}x anchor: {eth_n} contracts")
        if not await _open(s, ETH, "BUY", eth_n, tag):
            return 1
        await asyncio.sleep(3)
        pos = await _positions(s)
        if not check("ETH isolated visible", ETH in pos, str(sorted(pos))):
            return 1
        pe0 = pos[ETH]
        check("ETH is isolated", str(pe0.get("pos_margin_mode")) == "isolated", str(pe0.get("pos_margin_mode")))

        # BTC cross long sized so the room stays measurable
        await gate_client._request(
            s, "POST", f"/futures/usdt/positions/{BTC}/leverage",
            query={"leverage": "0", "cross_leverage_limit": "50"}, auth=True)
        total = await _total(s)
        iso_margin = _d(pe0.get("margin")) or Decimal(0)
        btc_last = await _last(s, BTC)
        q0 = q_max("LONG", btc_last, total - iso_margin, R_GUESS, OPEN_ROOM)
        contracts = (q0 / mult[BTC]).to_integral_value(rounding="ROUND_DOWN")
        print(f"BTC cross long {contracts} contracts for room ~{OPEN_ROOM:.0%}")
        if not await _open(s, BTC, "BUY", contracts, tag):
            return 1
        await asyncio.sleep(4)

        pos = await _positions(s)
        if not check("both positions visible", set(pos) == {BTC, ETH}, str(sorted(pos))):
            return 1
        total1 = await _total(s)
        lps = liq_positions(pos)
        check("BTC is cross", lps[[p.symbol for p in lps].index(BTC)].mode == "cross", "cross")

        eth_idx = next(i for i, p in enumerate(lps) if p.symbol == ETH)
        predicted_room = lg.simulate_remove(lps, total1, eth_idx)
        btc_before = next(p for p in lps if p.symbol == BTC)
        status_before, room_before = lg.room_status(btc_before)
        print(f"before: BTC room={room_before:.4%} status={status_before}, ETH upl={lps[eth_idx].upl}")
        print(f"simulate_remove(ETH) predicted BTC room after close = {predicted_room:.4%}")

        # close the ISOLATED leg for real
        eth_size = abs(_d(pos[ETH]["size"]))
        res = await gate_client.close_position(
            s, symbol=ETH, side="LONG", quantity=eth_size, client_order_id=f"t-mcp-{tag}")
        check("ETH isolated closed", bool(res.get("ok")) and str(res.get("status")) == "FILLED",
              f"status={res.get('status')} filled={res.get('filled_quantity')} {res.get('message') or ''}")
        await asyncio.sleep(4)

        pos2 = await _positions(s)
        if not check("only BTC remains", set(pos2) == {BTC}, str(sorted(pos2))):
            return 1
        total2 = await _total(s)
        lps2 = liq_positions(pos2)
        btc_after = lps2[0]
        status_after, room_after = lg.room_status(btc_after)
        print(f"after : BTC room={room_after:.4%} status={status_after}, account total {total1} -> {total2}")

        if room_after is None or room_before is None or predicted_room is None:
            check("rooms computable", False, f"{room_before} -> {room_after}, predicted {predicted_room}")
            return 1
        check(
            "closing the isolated leg did not shrink the cross leg's room",
            room_after >= room_before - Decimal("0.002"),
            f"{room_before:.4%} -> {room_after:.4%}",
        )
        # Prediction is pre-close (uses ETH upl); realised close adds realised PnL (≈upl) minus fees, so allow 0.5pp.
        diff = abs(room_after - predicted_room)
        check(
            "exchange room after close matches simulate_remove within 0.5pp",
            diff <= Decimal("0.005"),
            f"predicted {predicted_room:.4%} vs exchange {room_after:.4%} (diff {diff:.4%})",
        )
        # And the closed form on the post-close state reproduces the exchange liq exactly.
        if btc_after.liq and btc_after.liq > 0 and btc_after.mark:
            eq2 = lg.cross_equity(total2, [btc_after], btc_after, [])
            est = lg.cross_liq(btc_after, eq2)
            err = abs(est - btc_after.liq) / btc_after.liq if est else None
            check(
                "cross_liq matches exchange liq after the isolated leg is gone (0.05%)",
                err is not None and err < Decimal("0.0005"),
                f"est={est} exchange={btc_after.liq} diff={(err or 0) * 100:.4f}%",
            )
    finally:
        await _flatten(s, tag)
        await gate_client.set_leverage(s, ETH, Decimal(5))
        await gate_client._request(
            s, "POST", f"/futures/usdt/positions/{BTC}/leverage",
            query={"leverage": "0", "cross_leverage_limit": "50"}, auth=True)
        print("cleanup: final positions =", len(await _positions(s)))

    bad = [x for x in RESULTS if not x[1]]
    print(f"\nRESULT: {len(RESULTS) - len(bad)}/{len(RESULTS)} checks passed")
    for name, _, detail in bad:
        print("  FAILED:", name, detail)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
