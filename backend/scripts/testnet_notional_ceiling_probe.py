"""Testnet probe: how much notional can this account actually stack?

Opens a LONG at the contract's max cross leverage, chunked, until the margin runs out (or the target
is hit), and reports what was achieved: contracts, notional, margin used, effective maintenance rate
and the risk-limit tier it landed in. Then it flattens and restores cross leverage.

Why this exists: the cross-tier `Q_max` question needs a position that changes tier. Whether that is
reachable at all depends on (equity x max leverage) vs the contract's tier-1 `risk_limit` — measure
instead of guessing (docs/Gate-v1.0.10 §2.11).

    cd backend
    $env:PYTHONPATH=(Resolve-Path .).Path; $env:PYTHONIOENCODING="utf-8"
    .\\.venv\\Scripts\\python -m scripts.testnet_notional_ceiling_probe            # BTC_USDT
    .\\.venv\\Scripts\\python -m scripts.testnet_notional_ceiling_probe DOGE_USDT

SAFETY: testnet only (refuses otherwise), refuses if the contract already has a position, keeps the
exposure window to seconds, and flattens in `finally`.
"""
from __future__ import annotations

import asyncio
import math
import sys
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from app.core.gate_client import gate_client
from app.core.notifier import notifier
from app.database import SessionLocal
from app.models import SystemSetting
from scripts.testnet_qmax_probe import RESULTS, check

_settle = gate_client.SETTLE


def _d(v: Any) -> Decimal:
    return Decimal(str(v))


async def _account(s: SystemSetting) -> dict[str, Any]:
    return await gate_client._request(s, "GET", f"/futures/{_settle}/accounts", auth=True) or {}


async def _position(s: SystemSetting, symbol: str) -> dict[str, Any] | None:
    rows = await gate_client._request(
        s, "GET", f"/futures/{_settle}/positions", query={"contract": symbol}, auth=True
    )
    rows = [p for p in (rows or []) if _d(p.get("size") or 0) != 0]
    return rows[0] if rows else None


async def _set_leverage(s: SystemSetting, symbol: str, leverage: str) -> None:
    await gate_client._request(
        s,
        "POST",
        f"/futures/{_settle}/positions/{symbol}/leverage",
        query={"leverage": "0", "cross_leverage_limit": leverage},
        auth=True,
    )


async def _flatten(s: SystemSetting, symbol: str, tag: str) -> None:
    for _ in range(5):
        p = await _position(s, symbol)
        if not p:
            return
        size = _d(p["size"])
        await gate_client.close_position(
            s,
            symbol=symbol,
            side="LONG" if size > 0 else "SHORT",
            quantity=abs(size),
            client_order_id=f"t-nc-fl-{tag}",
        )
        await asyncio.sleep(2)


def _tier_of(notional: Decimal, tiers: list[dict[str, Any]]) -> dict[str, Any] | None:
    for t in sorted(tiers, key=lambda x: int(x.get("tier") or 0)):
        if notional <= _d(t.get("risk_limit") or 0):
            return t
    return tiers[-1] if tiers else None


def _rate_eff(pos: dict[str, Any], mult: Decimal) -> Decimal | None:
    qty = abs(_d(pos.get("size") or 0)) * mult
    mark = _d(pos.get("mark_price") or 0)
    mm = _d(pos.get("maintenance_margin") or 0)
    if qty <= 0 or mark <= 0 or mm <= 0:
        return None
    return mm / (qty * mark)


async def main() -> int:
    symbol = (sys.argv[1] if len(sys.argv) > 1 else "BTC_USDT").upper()
    async with SessionLocal() as sess:
        row = await sess.scalar(select(SystemSetting).limit(1))
    if row is None:
        print("REFUSING: no settings row")
        return 2
    s = SystemSetting(
        execution_mode="TESTNET",
        mock_market=False,
        gate_testnet_api_key_enc=row.gate_testnet_api_key_enc,
        gate_testnet_api_secret_enc=row.gate_testnet_api_secret_enc,
        gate_testnet_base_url=row.gate_testnet_base_url,
        gate_live_api_key_enc=None,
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
    if await _position(s, symbol):
        print(f"Refusing: {symbol} position already exists on testnet.")
        return 3

    acct = await _account(s)
    total = _d(acct.get("total") or 0)
    available = _d(acct.get("available") or 0)
    contract = await gate_client._request(
        s, "GET", f"/futures/{_settle}/contracts/{symbol}", auth=False
    )
    mult = _d(contract.get("quanto_multiplier") or 1)
    lev_max = int(_d(contract.get("leverage_max") or 1))
    size_min = int(_d(contract.get("order_size_min") or 1))
    size_max = int(_d(contract.get("order_size_max") or 1_000_000))
    mark = _d(contract.get("mark_price") or 0)
    tiers = await gate_client._request(
        s, "GET", f"/futures/{_settle}/risk_limit_tiers", query={"contract": symbol}, auth=True
    )
    tiers = sorted(tiers or [], key=lambda t: int(t.get("tier") or 0))
    tier1 = tiers[0] if tiers else {}
    theoretical = available * lev_max
    per_contract = mark * mult

    print(f"\nsymbol            : {symbol}  (mark {mark}, {per_contract:.4f} USDT/contract)")
    print(f"account           : total {total} USDT, available {available} USDT")
    print(f"max leverage      : {lev_max}x   -> theoretical ceiling {theoretical:.2f} USDT notional")
    print(f"tier 1 risk limit : {tier1.get('risk_limit')} USDT @ maintenance {tier1.get('maintenance_rate')}")
    print(
        "tier crossing     : "
        + (
            f"REACHABLE (ceiling is {theoretical / _d(tier1.get('risk_limit') or 1) * 100:.0f}% of tier 1)"
            if theoretical > _d(tier1.get("risk_limit") or 0)
            else f"NOT reachable (ceiling is {theoretical / _d(tier1.get('risk_limit') or 1) * 100:.0f}% of tier 1)"
        )
    )

    tag = uuid.uuid4().hex[:6]
    orig_emit = notifier.emit

    async def quiet(**kw: Any) -> None:
        return None

    notifier.emit = quiet  # type: ignore[method-assign]
    try:
        await _set_leverage(s, symbol, str(lev_max))
        # Aim slightly below the theoretical ceiling: taker fees and the tier initial rate eat into it.
        target_notional = theoretical * Decimal("0.95")
        target_contracts = int((target_notional / per_contract).to_integral_value(rounding="ROUND_DOWN"))
        chunks = max(1, min(10, math.ceil(target_contracts / 400) or 1))
        chunk = max(size_min, min(size_max, target_contracts // chunks))
        print(f"\nplan              : ~{target_contracts} contracts in {chunks} x {chunk}\n")

        done = 0
        overflow_error = ""
        while done < target_contracts:
            qty = min(chunk, target_contracts - done)
            r = await gate_client.place_order(
                s,
                symbol=symbol,
                side="BUY",
                quantity=Decimal(qty),
                price=None,
                client_order_id=f"t-nc-{done}-{tag}",
                order_type="MARKET",
                time_in_force="IOC",
                stop_loss=None,
                take_profit=None,
                stop_price_type="MARK",
                protection_expiration=86400,
            )
            filled = _d(r.get("filled_quantity") or 0)
            if not r.get("ok") or filled <= 0:
                overflow_error = f"{r.get('error_code') or r.get('status')}: {r.get('message') or ''}"
                print(f"  stop at {done} contracts -> {overflow_error}")
                break
            done += int(filled)
            p = await _position(s, symbol)
            if p:
                notional = abs(_d(p["size"])) * mult * _d(p.get("mark_price") or mark)
                tier = _tier_of(notional, tiers)
                r_eff = _rate_eff(p, mult)
                print(
                    f"  +{int(filled):>6} -> {abs(_d(p['size'])):>8.0f} contracts, "
                    f"notional {notional:>10.2f} USDT, tier {tier.get('tier') if tier else '?'} "
                    f"(limit {tier.get('risk_limit') if tier else '?'}), r_eff "
                    f"{float(r_eff) * 100:.4f}%"
                    if r_eff is not None
                    else f"  +{int(filled):>6} -> notional {notional:.2f}"
                )
            if filled < qty:
                print(f"  chunk partially filled ({filled}/{qty}); continuing")

        p = await _position(s, symbol)
        if p is None:
            check("position opened", False, "no position on the exchange")
            return 1
        contracts = abs(_d(p["size"]))
        notional = contracts * mult * _d(p.get("mark_price") or mark)
        acct_after = await _account(s)
        margin_used = _d(acct_after.get("total") or 0) - _d(acct_after.get("available") or 0)
        r_eff = _rate_eff(p, mult)
        tier = _tier_of(notional, tiers)

        eff_multiple = notional / total if total else Decimal(0)
        need_for_tier1 = (
            _d(tier1.get("risk_limit") or 0) / eff_multiple if eff_multiple else Decimal(0)
        )
        print("\nachieved:")
        print(f"  contracts       : {contracts:.0f}")
        print(f"  notional        : {notional:.2f} USDT")
        print(f"  margin used     : {margin_used:.2f} USDT (effective {notional / margin_used:.1f}x)")
        print(
            f"  effective x     : {eff_multiple:.1f}x of total equity "
            f"(contract max leverage says {lev_max}x)"
        )
        print(f"  tier            : {tier.get('tier') if tier else '?'} / limit {tier.get('risk_limit') if tier else '?'}")
        print(f"  r_eff           : {float(r_eff) * 100:.4f}%" if r_eff is not None else "  r_eff           : n/a")
        if overflow_error:
            print(f"  first refusal   : {overflow_error}")
        print(f"  to cross tier 1 : needs ~{need_for_tier1:.0f} USDT equity at this leverage")
        check(
            "ceiling measured",
            notional > 0,
            f"{notional:.0f} USDT at {notional / margin_used:.1f}x effective",
        )
        # Gate reserves more than 1/leverage (tier initial_rate + fee buffer), so "max leverage" is
        # never reached in practice: measure it instead of trusting `leverage_max`. The probe is done
        # when the exchange refuses the next chunk for lack of margin, not when the target is hit.
        check(
            "the ceiling was hit (margin ran out, not the target)",
            "INSUFFICIENT" in overflow_error.upper() or margin_used >= available * Decimal("0.8"),
            f"used {margin_used:.2f} of {available:.2f} USDT; refusal={overflow_error or '-'}",
        )
    finally:
        notifier.emit = orig_emit  # type: ignore[method-assign]
        await _flatten(s, symbol, tag)
        await _set_leverage(s, symbol, "50")
        print("cleanup: position =", await _position(s, symbol))

    bad = [r for r in RESULTS if not r[1]]
    print(f"\nRESULT: {len(RESULTS) - len(bad)}/{len(RESULTS)} checks passed")
    for n, _, d in bad:
        print("  FAILED:", n, d)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
