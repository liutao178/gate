"""Testnet probe: what a REAL partially-filled IOC looks like, and whether the books survive it.

The unit tests (`test_order_fill_report.py`, `test_tier1_safety.py`) cover the accounting with
synthetic responses. This probe checks the half they cannot: Gate's actual field values for an IOC
that ran out of liquidity, fed through `parse_order_fill` and the two booking functions.

How a partial fill is forced deterministically: a reduce-only SELL **LIMIT** IOC priced at the best
bid only matches bids at or above that price, i.e. the top level. Asking for more than the top
level's size guarantees `left > 0` — no reliance on market volatility or book depth.

  P1  real partial IOC        -> raw shows finish_as=ioc / left>0; parse_order_fill arithmetic holds
  P2  real zero-fill IOC      -> NO_FILL, exchange position untouched
  P3  reduce_position_market  -> books only the filled part, keeps the position OPEN
  P4  close_position_market   -> does NOT mark the position closed (goes to reconciliation)

Usage:

    cd backend
    $env:PYTHONPATH=(Resolve-Path .).Path; $env:PYTHONIOENCODING="utf-8"
    .\\.venv\\Scripts\\python -m scripts.testnet_partial_fill_probe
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

from app.core.gate_client import gate_client
from app.core.notifier import notifier
from app.core.position_closer import close_position_market, reduce_position_market
from app.core.shared_bus import HardStop, bus
from app.database import SessionLocal
from app.models import Base, OrderIntent, Position, SystemSetting, TradeOrder
from scripts.testnet_qmax_probe import RESULTS, check

SYMBOL = "BTC_USDT"


def _d(v: Any) -> Decimal:
    return Decimal(str(v))


async def _exch_pos(s: SystemSetting) -> dict[str, Any] | None:
    rows = await gate_client._request(
        s, "GET", "/futures/usdt/positions", query={"contract": SYMBOL}, auth=True
    )
    rows = [p for p in (rows or []) if _d(p.get("size") or 0) != 0]
    return rows[0] if rows else None


async def _top_bid(s: SystemSetting) -> tuple[Decimal, Decimal]:
    book = await gate_client._request(
        s,
        "GET",
        "/futures/usdt/order_book",
        query={"contract": SYMBOL, "limit": "5", "with_id": "false"},
        auth=False,
    )
    bids = (book or {}).get("bids") or []
    if not bids:
        return Decimal(0), Decimal(0)
    return _d(bids[0]["p"]), abs(_d(bids[0]["s"]))


async def _last(s: SystemSetting) -> Decimal:
    tk = await gate_client._request(
        s, "GET", "/futures/usdt/tickers", query={"contract": SYMBOL}, auth=False
    )
    return _d(tk[0]["last"])


async def _flatten(s: SystemSetting, tag: str) -> None:
    for _ in range(4):
        p = await _exch_pos(s)
        if not p:
            return
        size = _d(p["size"])
        await gate_client.close_position(
            s,
            symbol=SYMBOL,
            side="LONG" if size > 0 else "SHORT",
            quantity=abs(size),
            client_order_id=f"t-pfp-fl-{tag}",
        )
        await asyncio.sleep(3)


async def _open_long(s: SystemSetting, contracts: Decimal, tag: str) -> Decimal:
    left, n = contracts, 0
    while left > 0:
        chunk = min(left, Decimal("1500"))
        n += 1
        r = await gate_client.place_order(
            s,
            symbol=SYMBOL,
            side="BUY",
            quantity=chunk,
            price=None,
            client_order_id=f"t-pfp-{n}-{tag}",
            order_type="MARKET",
            time_in_force="IOC",
            stop_loss=None,
            take_profit=None,
            stop_price_type="MARK",
            protection_expiration=86400,
        )
        if not check(f"open chunk {n}: {chunk}", bool(r.get("ok")), f"{r.get('status')} {r.get('message') or ''}"):
            break
        left -= chunk
    await asyncio.sleep(4)
    p = await _exch_pos(s)
    return abs(_d(p["size"])) if p else Decimal(0)


async def _partial_ioc(
    s: SystemSetting, tag: str
) -> tuple[dict[str, Any], Decimal, dict[str, Any], Decimal] | None:
    """Send a reduce-only SELL LIMIT IOC at the best bid, sized above the top level.

    A limit price only matches bids at or above it, so asking for more than that level holds
    guarantees a remainder - but the book moves between reading and ordering, so retry.

    Returns (raw_response, requested, parsed_fill, position_before) or None if it never split.
    """
    for attempt in range(4):
        p_now = await _exch_pos(s)
        position = abs(_d(p_now["size"])) if p_now else Decimal(0)
        price, top = await _top_bid(s)
        if position <= 0 or price <= 0 or top <= 0:
            return None
        want = min(position, max(top * 2, Decimal("20")))
        if want <= top:
            print(f"  attempt {attempt + 1}: book deeper than the position (top={top} pos={position})")
            await asyncio.sleep(2)
            continue
        res = await gate_client.place_order(
            s,
            symbol=SYMBOL,
            side="SELL",
            quantity=want,
            price=price,
            client_order_id=f"t-pfp-p1-{attempt}-{tag}",
            order_type="LIMIT",
            time_in_force="IOC",
            reduce_only=True,
            stop_loss=None,
            take_profit=None,
            stop_price_type="MARK",
            protection_expiration=86400,
        )
        raw = res.get("raw") or {}
        fill = gate_client.parse_order_fill(raw, want)
        print(
            f"  attempt {attempt + 1}: asked={want} @ {price} (top={top}) -> "
            f"status={raw.get('status')} finish_as={raw.get('finish_as')} size={raw.get('size')} "
            f"left={raw.get('left')} fill_price={raw.get('fill_price')}"
        )
        if fill["filled"] > 0 and fill["left"] > 0:
            return raw, want, fill, position
        await asyncio.sleep(2)
    return None


async def main() -> int:
    async with SessionLocal() as sess:
        row = await sess.scalar(select(SystemSetting).limit(1))
    if row is None:
        print("REFUSING: no settings row (configure the app once first)")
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
    if await _exch_pos(s):
        print("Refusing: BTC_USDT position already exists on testnet.")
        return 3

    tag = uuid.uuid4().hex[:6]
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    orig_close = gate_client.close_position
    orig_emit = notifier.emit
    events: list[dict[str, Any]] = []

    async def quiet_emit(**kw: Any) -> None:
        events.append(kw)

    notifier.emit = quiet_emit  # type: ignore[method-assign]
    try:
        await gate_client._request(
            s,
            "POST",
            f"/futures/usdt/positions/{SYMBOL}/leverage",
            query={"leverage": "0", "cross_leverage_limit": "50"},
            auth=True,
        )

        # ---------------- P1: real partial IOC ----------------
        print("\n===== P1 real partial IOC =====")
        _, top = await _top_bid(s)
        target = min(Decimal("2000"), max(Decimal("200"), top * 3))
        size = await _open_long(s, target, tag)
        if not check("P1 position opened", size > 0, f"size={size}"):
            return 1
        captured = await _partial_ioc(s, tag)
        if not check("P1 forced a partial IOC fill", captured is not None, "could not split the book"):
            return 1
        raw, requested, fill, position_before = captured
        filled, left = fill["filled"], fill["left"]
        check(
            "P1 exchange reports finish_as=ioc with a remainder",
            raw.get("status") == "finished" and raw.get("finish_as") == "ioc" and left > 0,
            f"status={raw.get('status')} finish_as={raw.get('finish_as')} left={left}",
        )
        check(
            "P1 parse_order_fill matches the exchange (|size| - |left|)",
            fill["filled"] == abs(_d(raw["size"])) - abs(_d(raw.get("left") or 0))
            and fill["left"] == abs(_d(raw.get("left") or 0))
            and abs(_d(raw["size"])) == requested,
            f"parsed={filled}/{left} size={raw.get('size')} left={raw.get('left')} requested={requested}",
        )
        check("P1 ioc_short_fill flag set", fill["ioc_short_fill"] is True, str(fill))
        await asyncio.sleep(4)
        after = await _exch_pos(s)
        residual = abs(_d(after["size"])) if after else Decimal(0)
        check(
            "P1 exchange position shrank by exactly the filled quantity",
            residual == position_before - filled,
            f"before={position_before} filled={filled} after={residual}",
        )

        # ---------------- P2: real zero-fill IOC ----------------
        print("\n===== P2 real zero-fill IOC =====")
        mark = await _last(s)
        res0 = await gate_client.place_order(
            s,
            symbol=SYMBOL,
            side="SELL",
            quantity=residual,
            price=(mark * Decimal("1.05")).quantize(Decimal("0.1")),
            client_order_id=f"t-pfp-p2-{tag}",
            order_type="LIMIT",
            time_in_force="IOC",
            reduce_only=True,
            stop_loss=None,
            take_profit=None,
            stop_price_type="MARK",
            protection_expiration=86400,
        )
        raw0 = res0.get("raw") or {}
        fill0 = gate_client.parse_order_fill(raw0, residual)
        print(
            f"  raw: status={raw0.get('status')} finish_as={raw0.get('finish_as')} "
            f"size={raw0.get('size')} left={raw0.get('left')}"
        )
        check(
            "P2 unfillable IOC is reported as NO_FILL",
            res0.get("ok") is False and res0.get("error_code") == "NO_FILL",
            f"{res0.get('ok')} {res0.get('error_code')}",
        )
        check(
            "P2 nothing filled, whole size left",
            fill0["filled"] == 0 and fill0["left"] == residual,
            f"filled={fill0['filled']} left={fill0['left']}",
        )
        await asyncio.sleep(3)
        still = await _exch_pos(s)
        check(
            "P2 exchange position untouched",
            still is not None and abs(_d(still["size"])) == residual,
            str(still and still["size"]),
        )

        # ---------------- P3: reduce booking with the REAL response ----------------
        print("\n===== P3 reduce_position_market books the real partial fill =====")
        book_filled = min(filled, residual - 1) if residual > 1 else filled
        partial_result = {
            "ok": False,
            "status": "PARTIAL",
            "error_code": "CLOSE_PARTIAL",
            "exchange_order_id": str(raw.get("id") or "probe"),
            "average_fill_price": str(raw.get("fill_price") or mark),
            "filled_quantity": str(book_filled),
            "left_quantity": str(residual - book_filled),
            "raw": raw,
        }

        async def fake_close_partial(_s: Any, **kw: Any) -> dict[str, Any]:
            return partial_result

        gate_client.close_position = fake_close_partial  # type: ignore[method-assign]
        async with Session() as sess:
            settings = SystemSetting(
                execution_mode="TESTNET",
                mock_market=False,
                account_equity_usdt=Decimal("1000"),
                gate_testnet_api_key_enc=s.gate_testnet_api_key_enc,
                gate_testnet_api_secret_enc=s.gate_testnet_api_secret_enc,
                gate_testnet_base_url=s.gate_testnet_base_url,
            )
            sess.add(settings)
            pos = Position(
                symbol=SYMBOL,
                side="LONG",
                quantity=residual,
                entry_price=mark,
                status="OPEN",
                execution_mode="TESTNET",
                stop_loss_price=mark * Decimal("0.9"),
                take_profit_price=mark * Decimal("1.1"),
                stop_trigger_price_type="MARK",
                contract_multiplier=Decimal("0.0001"),
            )
            sess.add(pos)
            await sess.commit()
            bus.hard_stops[pos.id] = HardStop(
                position_id=pos.id,
                symbol=SYMBOL,
                side="LONG",
                stop_price=mark * Decimal("0.9"),
                price_type="MARK",
                quantity=residual,
            )
            out = await reduce_position_market(
                sess, settings, pos, residual, reason="probe_partial", channel="PROBE"
            )
            await sess.commit()
            await sess.refresh(pos)
            check(
                "P3 reports not-ok (caller retries/escalates)",
                out["ok"] is False and out["filled"] == book_filled,
                f"ok={out['ok']} filled={out['filled']} expected={book_filled}",
            )
            check(
                "P3 position stays OPEN with the remainder",
                pos.status == "OPEN" and pos.quantity == residual - book_filled,
                f"status={pos.status} qty={pos.quantity} expected={residual - book_filled}",
            )
            order = out["order"]
            check(
                "P3 order books the executed part, not the request",
                order.status == "PARTIALLY_FILLED"
                and order.filled_quantity == book_filled
                and order.requested_quantity == residual,
                f"{order.status} filled={order.filled_quantity} requested={order.requested_quantity}",
            )
            hs = bus.hard_stops.get(pos.id)
            check(
                "P3 hard stop follows the reduced quantity",
                hs is not None and hs.quantity == residual - book_filled,
                str(hs and hs.quantity),
            )
            fills = (await sess.scalars(select(TradeOrder).where(TradeOrder.id == order.id))).all()
            check("P3 the order row is persisted once", len(fills) == 1, str(len(fills)))

            # ---------------- P4: full close must NOT close the books on a partial ----------------
            print("\n===== P4 close_position_market survives a partial fill =====")
            pos2 = Position(
                symbol=SYMBOL,
                side="LONG",
                quantity=residual,
                entry_price=mark,
                status="OPEN",
                execution_mode="TESTNET",
                stop_loss_price=mark * Decimal("0.9"),
                stop_trigger_price_type="MARK",
                contract_multiplier=Decimal("0.0001"),
            )
            sess.add(pos2)
            await sess.commit()
            out2 = await close_position_market(
                sess, settings, pos2, reason="probe_full_partial", channel="PROBE"
            )
            await sess.commit()
            await sess.refresh(pos2)
            check("P4 reports failure", out2["ok"] is False, str(out2["ok"]))
            check(
                "P4 local position is NOT closed (reconciliation takes over)",
                pos2.status == "RECONCILIATION_REQUIRED",
                pos2.status,
            )
            check("P4 close order left in UNKNOWN", out2["order"].status == "UNKNOWN", out2["order"].status)
            intents = (
                await sess.scalars(
                    select(OrderIntent).where(OrderIntent.client_order_id == out2["order"].client_order_id)
                )
            ).all()
            check(
                "P4 the close intent is terminal (FAILED), so it cannot block opens",
                len(intents) == 1 and intents[0].status == "FAILED",
                str([i.status for i in intents]),
            )
    finally:
        gate_client.close_position = orig_close  # type: ignore[method-assign]
        notifier.emit = orig_emit  # type: ignore[method-assign]
        await _flatten(s, tag)
        await gate_client._request(
            s,
            "POST",
            f"/futures/usdt/positions/{SYMBOL}/leverage",
            query={"leverage": "0", "cross_leverage_limit": "50"},
            auth=True,
        )
        print("cleanup: exchange position =", await _exch_pos(s))
        await engine.dispose()

    bad = [r for r in RESULTS if not r[1]]
    print(f"\nRESULT: {len(RESULTS) - len(bad)}/{len(RESULTS)} checks passed")
    for n, _, d in bad:
        print("  FAILED:", n, d)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
