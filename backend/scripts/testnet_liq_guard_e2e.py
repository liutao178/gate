"""Testnet end-to-end: app.core.liq_guard.evaluate() against REAL Gate Testnet positions.

Local DB is in-memory (a matching local Position is created per scenario); the exchange is real Testnet.
  A  cross LONG sized to room ~2.9%  -> CRITICAL -> reduced to Q_max(5%)  (exchange room ~5% afterwards)
  B  cross LONG sized to room ~1.3%  -> FLATTEN  -> fully closed on the exchange, local position CLOSED
  C  isolated LONG 30x (room ~2.9%)  -> CRITICAL -> full close (isolated is never partially reduced)
  D  auto-reduce OFF                 -> CRITICAL -> alert with a plan, exchange untouched
Notifier output is captured (nothing is written to the app database / webhooks).

    cd backend
    $env:PYTHONPATH=(Resolve-Path .).Path; $env:PYTHONIOENCODING="utf-8"
    .\\.venv\\Scripts\\python -m scripts.testnet_liq_guard_e2e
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
from app.database import SessionLocal
from app.models import Base, Position, SystemSetting
from scripts.testnet_qmax_probe import RESULTS, check, q_max

SYMBOL = "BTC_USDT"
R_GUESS = Decimal("0.00475")


def _d(v: Any) -> Decimal:
    return Decimal(str(v))


async def _exch_pos(s: SystemSetting) -> dict[str, Any] | None:
    rows = await gate_client._request(s, "GET", "/futures/usdt/positions", query={"contract": SYMBOL}, auth=True)
    rows = [p for p in (rows or []) if _d(p.get("size") or 0) != 0]
    return rows[0] if rows else None


async def _total(s: SystemSetting) -> Decimal:
    return _d((await gate_client._request(s, "GET", "/futures/usdt/accounts", auth=True))["total"])


async def _last(s: SystemSetting) -> Decimal:
    tk = await gate_client._request(s, "GET", "/futures/usdt/tickers", query={"contract": SYMBOL}, auth=False)
    return _d(tk[0]["last"])


async def _flatten(s: SystemSetting, tag: str) -> None:
    for _ in range(4):
        p = await _exch_pos(s)
        if not p:
            return
        size = _d(p["size"])
        await gate_client.close_position(
            s, symbol=SYMBOL, side="LONG" if size > 0 else "SHORT", quantity=abs(size), client_order_id=f"t-lge-fl-{tag}")
        await asyncio.sleep(3)


async def _open_long(s: SystemSetting, room: Decimal, mult: Decimal, tag: str, *, isolated_lev: int | None = None) -> Decimal:
    total = await _total(s)
    last = await _last(s)
    if isolated_lev:
        # isolated: margin = notional / lev; keep it well inside the account
        contracts = ((total * Decimal("0.5") * isolated_lev) / (last * mult)).to_integral_value(rounding="ROUND_DOWN")
    else:
        contracts = (q_max("LONG", last, total, R_GUESS, room) / mult).to_integral_value(rounding="ROUND_DOWN")
    left, n = contracts, 0
    while left > 0:
        chunk = min(left, Decimal("1500"))
        n += 1
        r = await gate_client.place_order(
            s, symbol=SYMBOL, side="BUY", quantity=chunk, price=None, client_order_id=f"t-lge-{n}-{tag}",
            order_type="MARKET", time_in_force="IOC", stop_loss=None, take_profit=None, stop_price_type="MARK",
            protection_expiration=86400)
        if not check(f"open chunk {n}: {chunk}", bool(r.get("ok")), f"{r.get('status')} {r.get('message') or ''}"):
            break
        left -= chunk
    await asyncio.sleep(4)
    p = await _exch_pos(s)
    return abs(_d(p["size"])) if p else Decimal(0)


async def scenario(name: str, s: SystemSetting, Session: Any, mult: Decimal, tag: str, *, room: Decimal,
                   auto: bool, isolated_lev: int | None = None, setting_kw: dict[str, Any] | None = None,
                   local_frac: Decimal = Decimal(1)) -> None:
    print(f"\n===== {name} =====")
    await gate_client._request(
        s, "POST", f"/futures/usdt/positions/{SYMBOL}/leverage",
        query=({"leverage": str(isolated_lev)} if isolated_lev else {"leverage": "0", "cross_leverage_limit": "50"}),
        auth=True)
    size = await _open_long(s, room, mult, tag, isolated_lev=isolated_lev)
    p = await _exch_pos(s)
    if not check(f"{name}: exchange position opened", p is not None and size > 0, f"size={size}"):
        return
    print(f"exchange: size={p['size']} mark={p['mark_price']} liq={p['liq_price']} mode={p.get('pos_margin_mode')}")
    entry = _d(p["entry_price"])

    async with Session() as sess:
        settings = SystemSetting(
            execution_mode="TESTNET", mock_market=False, margin_auto_reduce=auto,
            gate_testnet_api_key_enc=s.gate_testnet_api_key_enc, gate_testnet_api_secret_enc=s.gate_testnet_api_secret_enc,
            gate_testnet_base_url=s.gate_testnet_base_url, gate_live_api_key_enc=None, gate_live_api_secret_enc=None,
            gate_live_base_url=s.gate_live_base_url, gate_rate_limit_backoff_ms=200, gate_write_min_interval_ms=50,
            protective_order_priority=True, max_price_deviation_pct=Decimal("0.05"), min_notional_usdt=Decimal("0"),
            liq_reduce_cooldown_sec=5, **(setting_kw or {}),
        )
        sess.add(settings)
        # one OPEN local row per (symbol, side): drop rows left by earlier scenarios or liq_guard would pick them up
        for old in (await sess.scalars(select(Position))).all():
            await sess.delete(old)
        local = Position(
            symbol=SYMBOL, side="LONG", quantity=(size * local_frac).to_integral_value(rounding="ROUND_DOWN"), entry_price=entry, status="OPEN", execution_mode="TESTNET",
            stop_loss_price=entry * Decimal("0.9"), take_profit_price=entry * Decimal("1.1"),
            stop_trigger_price_type="MARK", contract_multiplier=mult,
        )
        if local_frac > 0:
            sess.add(local)
        await sess.commit()
        lg._last_action_ts = 0.0
        events: list[dict[str, Any]] = []
        orig = notifier.emit

        async def fake(**kw: Any) -> None:
            events.append(kw)

        notifier.emit = fake  # type: ignore[method-assign]
        try:
            res = await lg.evaluate(sess, settings)
            await sess.commit()
        finally:
            notifier.emit = orig  # type: ignore[method-assign]
        print("evaluate ->", {k: (str(v) if v is not None else None) for k, v in res.items() if k != "plan"},
              "plan=", res.get("plan"))
        if local_frac > 0:
            await sess.refresh(local)
        await asyncio.sleep(4)
        after = await _exch_pos(s)

        if name.startswith("A"):
            check("A level CRITICAL", res["level"] == "CRITICAL", res["level"])
            check("A action LIQ_CRITICAL ok", res.get("action") == "LIQ_CRITICAL" and bool(res.get("ok")), str(res.get("action")))
            if after:
                mark, liq = _d(after["mark_price"]), _d(after["liq_price"])
                room_after = (mark - liq) / mark
                check("A exchange room after reduce above the WARN line (5%) and ~6% target",
                      Decimal("0.052") <= room_after <= Decimal("0.065"),
                      f"room={room_after * 100:.3f}% size {size}->{after['size']}")
                check("A local quantity == exchange size", local.quantity == abs(_d(after["size"])),
                      f"local={local.quantity} exchange={after['size']}")
                check("A local position still OPEN", local.status == "OPEN", local.status)
            else:
                check("A position remains after partial reduce", False, "flat")
        elif name.startswith("B"):
            check("B level FLATTEN", res["level"] == "FLATTEN", res["level"])
            check("B action LIQ_FLATTEN ok", res.get("action") == "LIQ_FLATTEN" and bool(res.get("ok")), str(res.get("action")))
            check("B exchange flat", after is None, str(after and after["size"]))
            check("B local position CLOSED", local.status == "CLOSED", local.status)
        elif name.startswith("C"):
            check("C isolated mode", p.get("pos_margin_mode") == "isolated", str(p.get("pos_margin_mode")))
            check("C level is CRITICAL or worse", lg.LEVEL_ORDER[res["level"]] >= lg.LEVEL_ORDER["CRITICAL"], res["level"])
            check("C full close (never a partial reduce)", res.get("plan", {}).get("full") is True, str(res.get("plan")))
            check("C exchange flat", after is None, str(after and after["size"]))
            check("C local position CLOSED", local.status == "CLOSED", local.status)
        elif name.startswith("E"):
            check("E level CRITICAL", res["level"] == "CRITICAL", res["level"])
            check("E acted directly on the exchange", res.get("action") == "EXCHANGE_DIRECT" and bool(res.get("ok")), str(res.get("action")))
            if after:
                mark, liq = _d(after["mark_price"]), _d(after["liq_price"])
                room_after = (mark - liq) / mark
                check("E exchange room after the direct reduce above the WARN line", room_after >= Decimal("0.052"),
                      f"room={room_after * 100:.3f}% size {size}->{after['size']}")
            else:
                check("E position remains after partial reduce", False, "flat")
            check("E alert says the books are out of sync", any("直接在交易所" in str(e.get("title")) for e in events),
                  str([e.get("title") for e in events]))
        elif name.startswith("F"):
            check("F level CRITICAL", res["level"] == "CRITICAL", res["level"])
            check("F drift alert", any(e["event_key"] == "LIQ_LOCAL_DRIFT" for e in events), str([e["event_key"] for e in events]))
            check("F local record closed (cut covered by more than the local rows)", local.status == "CLOSED", local.status)
            if after:
                mark, liq = _d(after["mark_price"]), _d(after["liq_price"])
                room_after = (mark - liq) / mark
                check("F exchange room above the WARN line after local + direct cut", room_after >= Decimal("0.052"),
                      f"room={room_after * 100:.3f}% size {size}->{after['size']}")
            else:
                check("F position remains after partial reduce", False, "flat")
        else:  # D            check("D level CRITICAL", res["level"] == "CRITICAL", res["level"])
            check("D no action while auto-reduce is off", res.get("action") is None, str(res.get("action")))
            check("D exchange untouched", after is not None and abs(_d(after["size"])) == size, str(after and after["size"]))
            check("D pending alert carries the plan", any(e["event_key"] == "LIQ_ACTION_PENDING" for e in events),
                  str([e["event_key"] for e in events]))
    await _flatten(s, tag)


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
    key, secret, base = gate_client._credentials(s)
    if "testnet" not in (base or "") or not key or not secret:
        print(f"REFUSING: not a testnet host or key missing: {base}")
        return 2
    if await _exch_pos(s):
        print("Refusing: BTC_USDT position already exists on testnet.")
        return 3
    c = await gate_client._request(s, "GET", f"/futures/usdt/contracts/{SYMBOL}", auth=False)
    mult = _d(c["quanto_multiplier"])
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    tag = uuid.uuid4().hex[:6]

    # log every close the guard sends, with the raw Gate order (finish_as / left)
    orig_close = gate_client.close_position

    async def logged_close(settings: Any, **kw: Any) -> dict[str, Any]:
        res = await orig_close(settings, **kw)
        raw = res.get("raw") or {}
        print(f"  [close_position] qty={kw.get('quantity')} -> ok={res.get('ok')} status={res.get('status')} "
              f"filled={res.get('filled_quantity')} left={res.get('left_quantity')} "
              f"raw(status={raw.get('status')}, finish_as={raw.get('finish_as')}, size={raw.get('size')}, left={raw.get('left')})")
        return res

    gate_client.close_position = logged_close  # type: ignore[method-assign]
    only = {a.upper() for a in sys.argv[1:]}
    try:
        # A: default thresholds (target 6%). B/C: a 50x cross position cannot get below ~1.5% room on a calm market,
        # so the FLATTEN / isolated-CRITICAL lines are raised through the settings instead.
        if not only or "A" in only:
            await scenario("A cross CRITICAL -> reduce", s, Session, mult, tag, room=Decimal("0.029"), auto=True)
        if not only or "B" in only:
            await scenario("B cross FLATTEN -> full close", s, Session, mult, tag, room=Decimal("0.032"), auto=True,
                       setting_kw={"liq_warn_distance_pct": Decimal("0.06"), "liq_critical_distance_pct": Decimal("0.045"),
                                   "liq_flatten_distance_pct": Decimal("0.04")})
        if not only or "C" in only:
            await scenario("C isolated 30x CRITICAL -> full close", s, Session, mult, tag, room=Decimal("0"), auto=True,
                       isolated_lev=30,
                       setting_kw={"liq_warn_distance_pct": Decimal("0.06"), "liq_critical_distance_pct": Decimal("0.035"),
                                   "liq_flatten_distance_pct": Decimal("0.01")})
        if not only or "E" in only:
            await scenario("E no local row -> direct exchange reduce", s, Session, mult, tag, room=Decimal("0.029"), auto=True,
                           local_frac=Decimal(0))
        if not only or "F" in only:
            await scenario("F local row smaller than exchange -> local close + direct rest", s, Session, mult, tag,
                           room=Decimal("0.029"), auto=True, local_frac=Decimal("0.25"))
        if not only or "D" in only:
            await scenario("D auto-reduce OFF -> alert only", s, Session, mult, tag, room=Decimal("0.029"), auto=False)
    finally:
        await _flatten(s, tag)
        await gate_client._request(
            s, "POST", f"/futures/usdt/positions/{SYMBOL}/leverage",
            query={"leverage": "0", "cross_leverage_limit": "50"}, auth=True)
        print("cleanup: exchange position =", await _exch_pos(s))
        await engine.dispose()
    bad = [r for r in RESULTS if not r[1]]
    print(f"\nRESULT: {len(RESULTS) - len(bad)}/{len(RESULTS)} checks passed")
    for n, _, d in bad:
        print("  FAILED:", n, d)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
