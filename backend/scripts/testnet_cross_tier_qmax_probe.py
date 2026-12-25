"""Testnet probe: does the liquidation math survive a REAL risk-limit tier crossing?

The cross-tier question answered by evidence instead of "not verified yet". BTC's tier 1 is 1,000,000
USDT (needs ~10k equity at testnet leverage), so the probe uses a contract whose tier 1 is small:
TOSHI_USDT (tier 1 = 1,000 @ 3% / 25x, tier 2 = 2,000 @ 4% / 20x).

Three things get checked, all with the exchange's own numbers:

  T  r_eff steps at the boundary: mm/(qty*mark) must jump from ~tier-1 mr to ~tier-2 mr when the
     position crosses `risk_limit`, otherwise "the guard recomputes r every round" is a myth.
  L  closed-form liq vs exchange liq, measured on BOTH sides of the boundary: `liq_guard.cross_liq`
     fed with the exchange's `maintenance_margin` must reproduce `liq_price` inside tier 2 too.
  R  `plan_cut` + `reduce_position_market` in tier 2: after the cut the exchange room must match the
     requested target (and, for a target that drops back into tier 1, must be no worse than asked).

Leverage has to be the tier-2 max (20x), not the tier-1 max (25x): Gate rejects a size that would
cross the limit while sitting at the higher tier's leverage (`RISK_LIMIT_EXCEEDED`).

    cd backend
    $env:PYTHONPATH=(Resolve-Path .).Path; $env:PYTHONIOENCODING="utf-8"
    .\\.venv\\Scripts\\python -m scripts.testnet_cross_tier_qmax_probe
"""
from __future__ import annotations

import asyncio
import sys
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core import liq_guard as lg
from app.core.gate_client import gate_client
from app.core.notifier import notifier
from app.core.position_closer import reduce_position_market
from app.core.shared_bus import bus
from app.database import SessionLocal
from app.models import Base, Position, SystemSetting
from scripts.testnet_qmax_probe import RESULTS, check

SYMBOL = "TOSHI_USDT"


def _d(v: Any) -> Decimal:
    return Decimal(str(v))


async def _acct(s: SystemSetting) -> dict[str, Any]:
    return await gate_client._request(s, "GET", f"/futures/{gate_client.SETTLE}/accounts", auth=True) or {}


async def _row(s: SystemSetting) -> dict[str, Any] | None:
    """Normalised position row from `gate_client.get_positions()` (`raw` nested fields included)."""
    rows = await gate_client.get_positions(s)
    rows = [p for p in (rows or []) if str(p.get("symbol")) == SYMBOL and _d(p.get("quantity") or 0) != 0]
    return rows[0] if rows else None


async def _set_lev_quiet(s: SystemSetting, lev: str) -> None:
    try:
        await _set_lev(s, lev)
    except Exception as exc:  # noqa: BLE001 - cleanup must not mask the result
        print(f"  (leverage restore to {lev}x failed: {exc})")


async def _set_lev(s: SystemSetting, lev: str) -> None:
    await gate_client._request(
        s,
        "POST",
        f"/futures/{gate_client.SETTLE}/positions/{SYMBOL}/leverage",
        query={"leverage": "0", "cross_leverage_limit": lev},
        auth=True,
    )


async def _flatten(s: SystemSetting, tag: str) -> None:
    for _ in range(5):
        p = await _row(s)
        if not p:
            return
        size = _d(p["quantity"])
        await gate_client.close_position(
            s,
            symbol=SYMBOL,
            side="LONG" if size > 0 else "SHORT",
            quantity=abs(size),
            client_order_id=f"t-ct-fl-{tag}",
        )
        await asyncio.sleep(2)


async def _open_to(s: SystemSetting, contracts: int, tag: str) -> None:
    """Market BUY until the exchange position reaches `contracts`."""
    for attempt in range(6):
        p = await _row(s)
        have = int(abs(_d(p["quantity"]))) if p else 0
        need = contracts - have
        if need <= 0:
            return
        r = await gate_client.place_order(
            s,
            symbol=SYMBOL,
            side="BUY",
            quantity=Decimal(need),
            price=None,
            client_order_id=f"t-ct-{attempt}-{tag}",
            order_type="MARKET",
            time_in_force="IOC",
            stop_loss=None,
            take_profit=None,
            stop_price_type="MARK",
            protection_expiration=86400,
        )
        if not r.get("ok"):
            print(f"  open stopped: {r.get('error_code')} {r.get('message') or ''}")
            return
        await asyncio.sleep(2)


async def _snapshot(s: SystemSetting, mult: Decimal) -> dict[str, Any]:
    """Everything the formulas need, read from one exchange round-trip."""
    p = await _row(s)
    if p is None:
        return {}
    acct = await _acct(s)
    total = _d(acct.get("total") or 0)
    available = _d(acct.get("available") or 0)
    pos = lg.from_exchange(p, mult)
    cross = [pos] if pos.mode == "cross" else []
    isolated = [pos] if pos.mode == "isolated" else []
    equity = lg.cross_equity(total, cross, pos, isolated) if pos.mode == "cross" else None
    est = lg.cross_liq(pos, equity) if equity is not None else None
    notional = pos.notional
    diff = None
    if est is not None and pos.liq and pos.liq > 0:
        diff = abs(est - pos.liq) / pos.liq
    return {
        "pos": pos,
        "contracts": pos.contracts,
        "notional": notional,
        "total": total,
        "available": available,
        "equity": equity,
        "rate": pos.rate,
        "mark": pos.mark,
        "liq": pos.liq,
        "liq_est": est,
        "liq_diff": diff,
        "room": ((pos.mark - pos.liq) / pos.mark) if (pos.mark and pos.liq and pos.liq > 0) else None,
    }


def _tier(notional: Decimal, tiers: list[dict[str, Any]]) -> dict[str, Any]:
    for t in sorted(tiers, key=lambda x: int(x["tier"])):
        if notional <= _d(t["risk_limit"]):
            return t
    return tiers[-1]


async def main() -> int:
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
        account_equity_usdt=Decimal("1000"),
    )
    key, secret, base = gate_client._credentials(s)
    if "testnet" not in (base or "") or not key or not secret:
        print(f"REFUSING: not a testnet host or key missing: {base}")
        return 2
    if await _row(s):
        print(f"Refusing: {SYMBOL} position already exists on testnet.")
        return 3

    contract = await gate_client._request(
        s, "GET", f"/futures/{gate_client.SETTLE}/contracts/{SYMBOL}", auth=False
    )
    mult = _d(contract.get("quanto_multiplier") or 1)
    mark0 = _d(contract.get("mark_price") or 0)
    per_contract = mark0 * mult
    tiers = await gate_client._request(
        s, "GET", f"/futures/{gate_client.SETTLE}/risk_limit_tiers", query={"contract": SYMBOL}, auth=True
    )
    tiers = sorted(tiers or [], key=lambda t: int(t["tier"]))
    t1, t2 = tiers[0], tiers[1]
    lim1 = _d(t1["risk_limit"])
    lev2 = int(_d(t2["leverage_max"]))
    acct = await _acct(s)
    available = _d(acct.get("available") or 0)
    max_notional = available / _d(t2["initial_rate"])

    print(f"\nsymbol     : {SYMBOL}  mark {mark0}  {per_contract:.4f} USDT/contract")
    print(f"account    : available {available} USDT")
    print(
        f"tier 1     : limit {lim1} @ mr {t1['maintenance_rate']} / {t1['leverage_max']}x\n"
        f"tier 2     : limit {t2['risk_limit']} @ mr {t2['maintenance_rate']} / {t2['leverage_max']}x"
    )
    print(f"reachable  : ~{max_notional:.0f} USDT notional at {lev2}x (tier-2 initial rate)")
    # Gate holds margin for the pending order on top of the position, so a bare `limit x initial_rate`
    # is not enough: require a 25% buffer before spending anything.
    need_equity = lim1 * Decimal("1.05") * _d(t2["initial_rate"]) * Decimal("1.25")
    print(f"to cross   : >= {need_equity:.2f} USDT equity (tier-1 limit + 5% + 25% order buffer)")
    if available < need_equity:
        print(
            "REFUSING: balance too low to cross tier 1 safely "
            f"({available} available, needs {need_equity:.2f}). Top up the Testnet balance and re-run."
        )
        return 4

    def contracts_for(notional: Decimal) -> int:
        return int((notional / per_contract).to_integral_value(rounding="ROUND_DOWN"))

    tag = uuid.uuid4().hex[:6]
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    orig_emit = notifier.emit

    async def quiet(**kw: Any) -> None:
        return None

    notifier.emit = quiet  # type: ignore[method-assign]
    try:
        # Tier-2 leverage, not tier-1: sitting at 25x hard-blocks any size above the tier-1 limit.
        await _set_lev(s, str(lev2))

        # ---------------- T / L: walk across the boundary ----------------
        print(f"\n===== walking across the tier-1 limit ({lim1} USDT) =====")
        # Small steps: each chunk re-margins the WHOLE position at the new tier's initial rate, so a
        # big jump needs far more free margin than the chunk itself.
        marks = [lim1 * Decimal(f) for f in ("0.60", "0.90", "1.02")]
        snaps: list[dict[str, Any]] = []
        for target in marks:
            await _open_to(s, contracts_for(target), tag)
            snap = await _snapshot(s, mult)
            if not snap:
                check(f"position opened for {target:.0f} USDT", False, "no position")
                continue
            tier = _tier(snap["notional"], tiers)
            rate = snap["rate"]
            print(
                f"  notional {snap['notional']:>8.2f}  tier {tier['tier']}  avail {snap['available']:>7.2f}  "
                f"r_eff {float(rate) * 100 if rate else float('nan'):.4f}%  "
                f"room {(float(snap['room']) * 100) if snap['room'] is not None else float('nan'):.3f}%  "
                f"liq {snap['liq']}  cross_liq {snap['liq_est']}  diff "
                f"{float(snap['liq_diff']) * 100 if snap['liq_diff'] is not None else float('nan'):.4f}%"
            )
            snaps.append({**snap, "tier": tier})

        below = [x for x in snaps if x["notional"] <= lim1]
        above = [x for x in snaps if x["notional"] > lim1]
        below_n = [round(float(x["notional"])) for x in below]
        above_n = [round(float(x["notional"])) for x in above]
        check(
            "T straddled the boundary (positions on both sides of the limit)",
            bool(below) and bool(above),
            f"below={below_n} above={above_n}",
        )
        if below and above:
            r_low = below[-1]["rate"]
            r_high = above[0]["rate"]
            # Measured 2026-12-25: Gate charges the tiers progressively (the part above the limit
            # is billed at the next tier's rate), so r_eff rises only marginally instead of jumping
            # from mr1 to mr2. The full tier-2 rate only applies to positions far above the limit.
            check(
                "T r_eff rises across the boundary (marginal tier, not a full jump)",
                r_low is not None and r_high is not None and r_high > r_low,
                f"tier1 {float(r_low) * 100:.4f}% -> tier2 {float(r_high) * 100:.4f}%",
            )
            nom = above[0]["notional"]
            mr1, mr2 = _d(t1["maintenance_rate"]), _d(t2["maintenance_rate"])
            expected = (lim1 * mr1 + (nom - lim1) * mr2) / nom + Decimal("0.00075")
            check(
                "T r_eff matches the marginal tier blend (+0.075pp buffer)",
                r_high is not None and abs(r_high - expected) < Decimal("0.002"),
                f"observed {float(r_high) * 100:.4f}% vs blend {float(expected) * 100:.4f}%",
            )
        tick = _d(contract.get("order_price_round") or 0) or Decimal(0)
        for snap in snaps:
            if snap.get("liq_diff") is None:
                continue
            # A cheap contract's liq price is only a few ticks: rounding to the tick alone can be
            # ~0.6% of the value (TOSHI tick 1e-7 vs liq 1.55e-5), so allow for it.
            tolerance = max(Decimal("0.005"), (tick / snap["liq"]) * Decimal("1.5") if snap["liq"] else Decimal(0))
            check(
                f"L cross_liq matches exchange liq at {snap['notional']:.0f} USDT notional",
                snap["liq_diff"] <= tolerance,
                f"est={snap['liq_est']} exchange={snap['liq']} diff={float(snap['liq_diff']) * 100:.4f}% tol={float(tolerance) * 100:.3f}%",
            )

        if not snaps:
            return 1

        # ---------------- R: plan_cut from tier 2, target lands back in tier 1 ----------------
        print("\n===== R: plan_cut from the tier-2 position (target crosses back down) =====")
        snap = snaps[-1]
        if not check("R position is in tier 2", snap["notional"] > lim1, f"{snap['notional']:.0f}"):
            return 1
        equity = snap["equity"]
        rate = snap["rate"]
        if equity is None or rate is None:
            check("R formulas need equity and r_eff", False, f"equity={equity} rate={rate}")
            return 1
        target_room = Decimal("0.04")
        print(
            f"  equity {equity}  r_eff {float(rate) * 100:.4f}%  notional {snap['notional']:.2f}  "
            f"target room {float(target_room) * 100:.2f}%"
        )

        async with Session() as sess:
            sess.add(s)
            pos = Position(
                symbol=SYMBOL,
                side="LONG",
                quantity=snap["contracts"],
                entry_price=snap["pos"].entry,
                status="OPEN",
                execution_mode="TESTNET",
                stop_loss_price=snap["mark"] * Decimal("0.8"),
                stop_trigger_price_type="MARK",
                contract_multiplier=mult,
            )
            sess.add(pos)
            await sess.commit()
            from app.core.liq_guard import plan_cut  # local: keeps the module import list tidy

            step = Decimal(1)
            cut, full = plan_cut(snap["pos"], equity, target_room, step, step, Decimal("0.5"))
            cut = min(cut, Decimal(str(pos.quantity)))
            keep_notional = (snap["contracts"] - cut) * per_contract
            print(
                f"  plan_cut -> cut {cut} of {snap['contracts']} (full={full}); "
                f"keeps ~{keep_notional:.0f} USDT notional"
            )
            bus.latest_marks[SYMBOL] = snap["mark"]
            bus.latest_prices[SYMBOL] = snap["mark"]
            out = await reduce_position_market(sess, s, pos, cut, reason="probe_tier_x", channel="PROBE")
            await sess.commit()
            await sess.refresh(pos)
            check("R the cut executed", out["filled"] > 0, f"filled={out['filled']}")
            await asyncio.sleep(4)
            after = await _snapshot(s, mult)
            if not after:
                check("R position survives the cut (partial)", False, "flat")
            else:
                room_txt = f"{float(after['room']) * 100:.3f}%" if after["room"] is not None else "n/a (liq=0)"
                print(
                    f"  after reduce: notional {after['notional']:.2f} "
                    f"tier {_tier(after['notional'], tiers)['tier']} "
                    f"r_eff {float(after['rate']) * 100:.4f}% room {room_txt}"
                )
                if after["room"] is None:
                    # Gate reports liq_price=0 for a cross position that is far from liquidation.
                    check("R position after the cut is far from liquidation (liq_price=0)", True, "liq 0")
                else:
                    check(
                        "R room after the cut is at least the target (tier change can only help)",
                        after["room"] >= target_room - Decimal("0.003"),
                        f"target {float(target_room) * 100:.2f}% vs actual {float(after['room']) * 100:.3f}%",
                    )
                if after["liq_diff"] is not None:
                    check(
                        "R exchange liq still matches the closed form after the cut",
                        after["liq_diff"] <= Decimal("0.005"),
                        f"diff {float(after['liq_diff']) * 100:.4f}%",
                    )
                if after["notional"] <= lim1 and after.get("rate") is not None:
                    check(
                        "R tier fell back to tier 1 and r_eff followed",
                        abs(after["rate"] - _d(t1["maintenance_rate"])) < Decimal("0.003"),
                        f"r_eff {float(after['rate']) * 100:.4f}% vs tier-1 mr {t1['maintenance_rate']}",
                    )
    finally:
        notifier.emit = orig_emit  # type: ignore[method-assign]
        await _flatten(s, tag)
        await _set_lev_quiet(s, str(min(50, int(_d(contract.get("leverage_max") or 1)))))
        print("cleanup: position =", await _row(s))
        await engine.dispose()

    bad = [r for r in RESULTS if not r[1]]
    print(f"\nRESULT: {len(RESULTS) - len(bad)}/{len(RESULTS)} checks passed")
    for n, _, d in bad:
        print("  FAILED:", n, d)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
