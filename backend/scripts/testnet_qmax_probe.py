"""Testnet probe: validate the cross-margin Q_max sizing formula (docs/Gate-v1.0.9-防爆仓专项.md §23.6.2, §23.14 item D).

For each side (LONG, SHORT), single cross position, BTC_USDT:
  1. Open a position sized so that room ~= 3% (CRITICAL zone), using the formula itself.
  2. Compute Q_max(d_t = 5%) from the CURRENT state (mark, r = mm / (Q * mark), equity = total + upl):
         long : Q_max = equity / (mark - P_t * (1 - r)),  P_t = mark * (1 - d_t)
         short: Q_max = equity / (P_t * (1 + r) - mark),  P_t = mark * (1 + d_t)
     (the entry price cancels once the realised pnl of the closed part is accounted for; the older
      E-based form `free / (E - P_t*(1-r))` over-sizes when the position carries unrealised pnl)
  3. Reduce the position down to floor(Q_max / multiplier) contracts.
  4. Compare with the EXCHANGE liq_price after the reduce:
         - exchange liq vs target P_t (the formula's promise)
         - exchange room = |mark - liq| / mark must be ~= 5% (>= 4.9%, <= 5.4%; contract rounding + mark drift)
         - post-reduce general formula vs exchange liq (<= 0.05%)
     r may change with tier when Q shrinks; this is exactly what is tested.

SAFETY
  * Testnet host only; refuses if a BTC_USDT position already exists.
  * Never reads or copies LIVE credentials.
  * Flattens everything it opened and cancels its own orders. Leaves BTC_USDT in CROSS mode (limit 50).

    cd backend
    $env:PYTHONPATH=(Resolve-Path .).Path; $env:PYTHONIOENCODING="utf-8"
    .\\.venv\\Scripts\\python -m scripts.testnet_qmax_probe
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

SYMBOL = "BTC_USDT"
CROSS_LIMIT = 50
OPEN_ROOM = Decimal("0.03")
TARGET_ROOM = Decimal("0.05")
MAX_CHUNK = Decimal("2000")
R_GUESS = Decimal("0.00475")  # only used to size the initial position; real r is read from the exchange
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


async def _positions(s: SystemSetting) -> list[dict[str, Any]]:
    rows = await gate_client._request(s, "GET", "/futures/usdt/positions", query={"contract": SYMBOL}, auth=True)
    return [p for p in (rows or []) if Decimal(str(p.get("size") or 0)) != 0]


async def _account(s: SystemSetting) -> dict[str, Any]:
    return await gate_client._request(s, "GET", "/futures/usdt/accounts", auth=True) or {}


async def _last(s: SystemSetting) -> Decimal:
    tk = await gate_client._request(s, "GET", "/futures/usdt/tickers", query={"contract": SYMBOL}, auth=False)
    return Decimal(str(tk[0]["last"]))


def q_max_entry_based(side: str, E: Decimal, mark: Decimal, free: Decimal, r: Decimal, d: Decimal) -> Decimal | None:
    """OLD draft formula (kept only to show why it is wrong): assumes `free` stays constant after reducing.

    Reducing realises pnl on the closed part, so total changes by dQ*(mark-E). Wrong whenever mark != entry.
    """
    p_t = mark * (1 - d) if side == "LONG" else mark * (1 + d)
    den = E - p_t * (1 - r) if side == "LONG" else p_t * (1 + r) - E
    return free / den if den > 0 else None


def q_max(side: str, mark: Decimal, equity: Decimal, r: Decimal, d: Decimal) -> Decimal | None:
    """Largest quantity (base units) such that room >= d at the current mark.

    equity = free + unrealised_pnl_X (single position: total + upl).
    Derivation: after reducing to Q', total' = total + (Q - Q')*(m - E) (long), and the liq formula
    collapses to  Q' * (m - P_t*(1-r)) <= total + Q*(m-E) = equity   (E cancels).
    """
    if side == "LONG":
        p_t = mark * (1 - d)
        den = mark - p_t * (1 - r)
    else:
        p_t = mark * (1 + d)
        den = p_t * (1 + r) - mark
    return equity / den if den > 0 else None


def liq_formula(side: str, E: Decimal, Q: Decimal, free: Decimal, r: Decimal) -> Decimal:
    if side == "LONG":
        return (E * Q - free) / (Q * (1 - r))
    return (E * Q + free) / (Q * (1 + r))


def room_of(side: str, mark: Decimal, liq: Decimal) -> Decimal:
    return (mark - liq) / mark if side == "LONG" else (liq - mark) / mark


async def run_side(s: SystemSetting, side: str, mult: Decimal, tag: str) -> None:
    print(f"\n===== {side} =====")
    open_side = "BUY" if side == "LONG" else "SELL"
    total = _d((await _account(s))["total"])
    last = await _last(s)
    q0 = q_max(side, last, total, R_GUESS, OPEN_ROOM)
    if not q0:
        check(f"{side} initial sizing", False, "Q_max undefined")
        return
    contracts = (q0 / mult).to_integral_value(rounding="ROUND_DOWN")
    print(f"total={total} last={last} initial contracts={contracts} (~{contracts * mult} BTC, room target {OPEN_ROOM:.0%})")

    left = contracts
    n = 0
    attempts = 0
    while left > 0 and attempts < 20:
        attempts += 1
        chunk = min(left, MAX_CHUNK)
        n += 1
        res = await gate_client.place_order(
            s, symbol=SYMBOL, side=open_side, quantity=chunk, price=None,
            client_order_id=f"t-qm-{side[0]}{n}-{tag}", order_type="MARKET", time_in_force="IOC",
            stop_loss=None, take_profit=None, stop_price_type="MARK", protection_expiration=86400,
        )
        # IOC orders can fill partially (ok=True, filled_quantity < chunk): count what really executed.
        filled = _d(res.get("filled_quantity")) or Decimal(0)
        if not check(f"{side} open chunk {n}: {chunk} contracts", bool(res.get("ok")),
                     f"status={res.get('status')} filled={filled} {res.get('message') or ''}"):
            return
        left -= filled if filled > 0 else chunk
    if left > 0:
        print(f"{side}: opening stopped with {left} contracts still unfilled")
        return
    await asyncio.sleep(4)

    pos = await _positions(s)
    if not check(f"{side} position visible", len(pos) == 1, f"n={len(pos)}"):
        return
    p0 = pos[0]
    size0 = Decimal(str(p0["size"]))
    check(f"{side} direction", (size0 > 0) == (side == "LONG"), f"size={size0}")
    check(f"{side} pos_margin_mode == cross", p0.get("pos_margin_mode") == "cross", str(p0.get("pos_margin_mode")))
    acct0 = await _account(s)
    E = _d(p0["entry_price"])
    mark = _d(p0["mark_price"])
    mm = _d(p0["maintenance_margin"])
    liq0 = _d(p0.get("liq_price"))
    total0 = _d(acct0["total"])
    Q0 = abs(size0) * mult
    r0 = mm / (Q0 * mark)
    room0 = room_of(side, mark, liq0) if liq0 else None
    print(f"before: size={size0} E={E} mark={mark} liq={liq0} mm={mm} r={r0:.6f} total={total0} room={room0 and round(room0 * 100, 3)}%")
    check(f"{side} initial room in 2%..4%", bool(room0) and Decimal("0.02") <= room0 <= Decimal("0.04"),
          f"room={room0 and round(room0 * 100, 3)}%")

    # ---- the formula under test ----
    upl0 = _d(p0.get("unrealised_pnl")) or Decimal(0)
    equity0 = total0 + upl0
    qm = q_max(side, mark, equity0, r0, TARGET_ROOM)
    qm_old = q_max_entry_based(side, E, mark, total0, r0, TARGET_ROOM)
    p_t = mark * (1 - TARGET_ROOM) if side == "LONG" else mark * (1 + TARGET_ROOM)
    keep = (qm / mult).to_integral_value(rounding="ROUND_DOWN")
    reduce_n = abs(size0) - keep
    print(f"upl={upl0} equity={equity0:.4f}; Q_max(5%) equity-based={qm:.6f} BTC "
          f"(old entry-based={qm_old and round(qm_old, 6)}) -> keep {keep} contracts, reduce {reduce_n}; "
          f"target liq P_t={p_t:.2f} (sizing mark={mark})")
    if not check(f"{side} reduction positive", reduce_n > 0, f"reduce={reduce_n}"):
        return

    red = await gate_client.close_position(
        s, symbol=SYMBOL, side=side, quantity=reduce_n, client_order_id=f"t-qm-red-{side[0]}-{tag}")
    check(f"{side} reduce {reduce_n}", bool(red.get("ok")), f"status={red.get('status')} {red.get('message') or ''}")
    await asyncio.sleep(4)

    pos1 = await _positions(s)
    if not check(f"{side} position after reduce", len(pos1) == 1, f"n={len(pos1)}"):
        return
    p1 = pos1[0]
    acct1 = await _account(s)
    size1 = Decimal(str(p1["size"]))
    E1 = _d(p1["entry_price"])
    mark1 = _d(p1["mark_price"])
    mm1 = _d(p1["maintenance_margin"])
    liq1 = _d(p1.get("liq_price"))
    total1 = _d(acct1["total"])
    Q1 = abs(size1) * mult
    r1 = mm1 / (Q1 * mark1)
    print(f"after:  size={size1} E={E1} mark={mark1} liq={liq1} mm={mm1} r={r1:.6f} total={total1}")
    check(f"{side} remaining == keep", abs(size1) == keep, f"{abs(size1)} vs {keep}")
    if not liq1:
        check(f"{side} liq_price after reduce reported", False, f"liq={p1.get('liq_price')}")
        return

    room1 = room_of(side, mark1, liq1)
    room_ref = room_of(side, mark, liq1)  # relative to the mark used for sizing (removes mark drift)
    print(f"exchange room after reduce = {room1 * 100:.3f}% at current mark, {room_ref * 100:.3f}% at sizing mark "
          f"(target {TARGET_ROOM:.0%}); r {r0:.6f} -> {r1:.6f}; mark drift {(mark1 - mark) / mark * 100:+.3f}%")
    # Realised pnl of the closed part uses the execution price, which drifts from the sizing mark;
    # drift effect on liq ~ dQ/Q' * drift, so allow +-0.15 pt around 5% at the sizing mark.
    check(f"{side} room at sizing mark in 4.85%..5.4% (rounding is conservative)",
          Decimal("0.0485") <= room_ref <= Decimal("0.054"), f"room={room_ref * 100:.3f}%")
    check(f"{side} room at current mark >= 4.5%", room1 >= Decimal("0.045"), f"room={room1 * 100:.3f}%")
    dev = abs(liq1 - p_t) / p_t * 100
    check(f"{side} exchange liq within 0.15% of target P_t", dev < Decimal("0.15"),
          f"liq={liq1} P_t={p_t:.2f} dev={dev:.4f}%")
    f1 = liq_formula(side, E1, Q1, total1, r1)
    d1 = abs(f1 - liq1) / liq1 * 100
    check(f"{side} post-reduce general formula vs exchange within 0.05%", d1 < Decimal("0.05"),
          f"formula={f1:.2f} exchange={liq1} diff={d1:.4f}%")

    # flatten for the next side
    r = await gate_client.close_position(
        s, symbol=SYMBOL, side=side, quantity=abs(size1), client_order_id=f"t-qm-fl-{side[0]}-{tag}")
    check(f"{side} flatten", bool(r.get("ok")), f"status={r.get('status')}")
    await asyncio.sleep(3)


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
    print(f"base={base} symbol={SYMBOL}")
    if await _positions(s):
        print("Refusing: a BTC_USDT position already exists on testnet.")
        return 3

    c = await gate_client._request(s, "GET", f"/futures/usdt/contracts/{SYMBOL}", auth=False)
    mult = Decimal(str(c["quanto_multiplier"]))
    tag = uuid.uuid4().hex[:6]
    try:
        await gate_client._request(
            s, "POST", f"/futures/usdt/positions/{SYMBOL}/leverage",
            query={"leverage": "0", "cross_leverage_limit": str(CROSS_LIMIT)}, auth=True)
        for side in ("LONG", "SHORT"):
            await run_side(s, side, mult, tag)
    finally:
        try:
            for p in await _positions(s):
                size = Decimal(str(p["size"]))
                side = "LONG" if size > 0 else "SHORT"
                r = await gate_client.close_position(
                    s, symbol=SYMBOL, side=side, quantity=abs(size), client_order_id=f"t-qm-clean-{tag}")
                print(f"cleanup: flatten {side} {abs(size)} -> {r.get('status')}")
            for o in await gate_client.list_open_orders(s, SYMBOL):
                if str(o.get("text", "")).startswith("t-qm"):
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
