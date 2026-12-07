"""Testnet end-to-end check of the order / protection / WS paths the P0 work depends on.

SAFETY
  * Refuses to run unless the resolved base URL is a Gate testnet host (contains "testnet").
  * Uses a transient SystemSetting (mode=TESTNET); never persists anything and never touches LIVE.
  * Opens ONE minimum-size position on the testnet account and always cleans up (flatten + cancel).

    cd backend
    $env:PYTHONPATH=(Resolve-Path .).Path
    .\\.venv\\Scripts\\python -m scripts.testnet_e2e [--symbol BTC_USDT] [--qty 1]

Prints only field names / ids / statuses (never keys or balances).
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import time
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from app.core.gate_client import GateClient, gate_client
from app.core.gate_endpoints import futures_ws_host
from app.database import SessionLocal
from app.models import SystemSetting

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail else ""))
    return ok


class _EmptySession:
    """Stand-in session for kill_switch.cancel_entry_orders (no local orders in this harness)."""

    async def scalars(self, *_a: Any, **_k: Any):
        class _R:
            def all(self) -> list:
                return []

        return _R()


async def _price_orders(s: SystemSetting, status: str, symbol: str) -> list[dict[str, Any]]:
    rows = await gate_client._request(
        s, "GET", "/futures/usdt/price_orders", query={"status": status, "contract": symbol, "limit": 50}, auth=True
    )
    return list(rows or [])


async def _position_size(s: SystemSetting, symbol: str) -> Decimal:
    rows = await gate_client._request(s, "GET", "/futures/usdt/positions", auth=True)
    for p in rows or []:
        if p.get("contract") == symbol:
            return Decimal(str(p.get("size") or 0))
    return Decimal(0)


async def _ws_listener(s: SystemSetting, events: dict[str, list[dict[str, Any]]], stop: asyncio.Event) -> None:
    from gate_ws import Configuration, Connection
    from gate_ws.futures import FuturesOrderChannel, FuturesPositionsChannel, FuturesUserTradesChannel

    key, secret, _ = gate_client._credentials(s)
    conf = Configuration(
        app="futures", settle="usdt", test_net=True, host=futures_ws_host(True),
        api_key=key, api_secret=secret, max_retry=2, ping_interval=5,
    )
    conn = Connection(conf)

    def mk(kind: str):
        def cb(_c: Any, resp: Any) -> None:
            res = getattr(resp, "result", None) or resp
            rows = res if isinstance(res, list) else [res]
            for r in rows:
                if isinstance(r, dict):
                    events.setdefault(kind, []).append(r)
        return cb

    FuturesOrderChannel(conn, mk("orders")).subscribe(["!all"])
    FuturesPositionsChannel(conn, mk("positions")).subscribe(["!all"])
    FuturesUserTradesChannel(conn, mk("usertrades")).subscribe(["!all"])
    run = asyncio.create_task(conn.run())
    await stop.wait()
    run.cancel()
    try:
        await run
    except BaseException:  # noqa: BLE001
        pass


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="BTC_USDT")
    ap.add_argument("--qty", default="1")
    args = ap.parse_args()
    symbol = args.symbol
    qty = Decimal(args.qty)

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
    if "testnet" not in (base or ""):
        print(f"REFUSING: base url is not a testnet host: {base}")
        return 2
    if not key or not secret:
        print("testnet key/secret missing")
        return 2
    print(f"base={base} symbol={symbol} qty={qty}")

    events: dict[str, list[dict[str, Any]]] = {}
    stop_ws = asyncio.Event()
    ws_task = asyncio.create_task(_ws_listener(s, events, stop_ws))
    await asyncio.sleep(3)

    tag = uuid.uuid4().hex[:6]
    entry_id = f"t-e2e-{tag}"
    sl_id = tp_id = trig_id = None
    traded = False
    try:
        # ---- 0. pre-flight: flat? (never touch a position this script did not open) ----
        pre = await _position_size(s, symbol)
        if not check("pre-flight: no existing position", pre == 0, f"size={pre}"):
            print("Refusing to trade on top of an existing testnet position; close it first.")
            return 3
        traded = True

        tk = await gate_client._request(s, "GET", "/futures/usdt/tickers", query={"contract": symbol}, auth=False)
        last = Decimal(str(tk[0]["last"]))
        mark = Decimal(str(tk[0].get("mark_price") or last))
        check("public ticker readable", last > 0, f"last={last}")

        meta = await gate_client._request(s, "GET", f"/futures/usdt/contracts/{symbol}", auth=False)
        print("contract fields:", sorted(k for k in (meta or {}) if k in (
            "quanto_multiplier", "order_size_min", "order_price_round", "mark_price_round", "leverage_max")))

        # ---- 1. entry LIMIT GTC (marketable) + SL + TP through the system's own code path ----
        px = (last * Decimal("1.002")).quantize(Decimal("0.1"))
        sl = (mark * Decimal("0.95")).quantize(Decimal("0.1"))
        tp = (mark * Decimal("1.05")).quantize(Decimal("0.1"))
        res = await gate_client.place_order(
            s, symbol=symbol, side="BUY", quantity=qty, price=px, client_order_id=entry_id,
            order_type="LIMIT", time_in_force="GTC", stop_loss=sl, take_profit=tp,
            stop_price_type="MARK", protection_expiration=86400,
        )
        check("place_order ok", bool(res.get("ok")), f"status={res.get('status')} err={res.get('message')}")
        sl_id, tp_id = res.get("stop_order_id"), res.get("tp_order_id")
        check("stop order id returned", bool(sl_id), str(sl_id))
        check("take-profit order id returned", bool(tp_id), f"{tp_id} err={res.get('tp_error')}")
        await asyncio.sleep(2)

        # ---- 2. position + protection visible on exchange ----
        size = await _position_size(s, symbol)
        check("position opened (long)", size > 0, f"size={size}")
        positions = await gate_client.get_positions(s)
        check("get_positions parses it", any(p["symbol"] == symbol and p["side"] == "LONG" for p in positions))
        for label, oid in (("SL", sl_id), ("TP", tp_id)):
            po = await gate_client.get_price_order(s, str(oid)) if oid else None
            check(f"get_price_order({label}) status=open", bool(po) and po.get("status") == "open",
                  f"status={(po or {}).get('status')} auto_size={((po or {}).get('initial') or {}).get('auto_size')}")

        # ---- 3. conditional order that fires immediately: validates finished/succeeded + position_close ----
        # Gate rejects triggers that are already satisfied, so straddle the current mark very tightly:
        # whichever way the price ticks, one leg fires and closes the position (reduce-only auto_size).
        tk2 = await gate_client._request(s, "GET", "/futures/usdt/tickers", query={"contract": symbol}, auth=False)
        m2 = Decimal(str(tk2[0].get("mark_price") or tk2[0]["last"]))
        up = await gate_client.place_price_order(
            s, symbol=symbol, side="LONG", quantity=qty, trigger_price=(m2 * Decimal("1.0001")).quantize(Decimal("0.1")),
            price_type="MARK", rule=1, expiration=86400, text=f"t-e2e-up-{tag}",
        )
        dn = await gate_client.place_price_order(
            s, symbol=symbol, side="LONG", quantity=qty, trigger_price=(m2 * Decimal("0.9999")).quantize(Decimal("0.1")),
            price_type="MARK", rule=2, expiration=86400, text=f"t-e2e-dn-{tag}",
        )
        check("straddle trigger orders placed", bool(up.get("ok")) and bool(dn.get("ok")),
              f"up={up.get('message') or up.get('id')} dn={dn.get('message') or dn.get('id')}")
        check("  ... via auto_size (not fallback)", up.get("auto_size") == "close_long" and dn.get("auto_size") == "close_long")
        legs = [str(x["id"]) for x in (up, dn) if x.get("ok")]
        trig_id = None
        if legs:
            fin = None
            deadline = time.time() + 300
            while time.time() < deadline and trig_id is None:
                await asyncio.sleep(3)
                for lid in legs:
                    po = await gate_client.get_price_order(s, lid)
                    if po and po.get("status") == "finished":
                        fin, trig_id = po, lid
                        break
            check("a straddle leg triggered within 5 min", trig_id is not None, f"leg={trig_id}")
            check("triggered order: status=finished", bool(fin) and fin.get("status") == "finished",
                  f"status={(fin or {}).get('status')} finish_as={(fin or {}).get('finish_as')}")
            check("triggered order: finish_as=succeeded", bool(fin) and fin.get("finish_as") == "succeeded",
                  str((fin or {}).get("finish_as")))
            await asyncio.sleep(2)
            check("position flat after trigger", await _position_size(s, symbol) == 0)
            pc = await gate_client.get_position_close(s, symbol) if hasattr(gate_client, "get_position_close") else None
            check("get_position_close returns the close", bool(pc), str(sorted(pc[0].keys()))[:160] if pc else "")

        # ---- 4. residual protection cleanup (what finalize_close does) ----
        open_po = await _price_orders(s, "open", symbol)
        mine = [o for o in open_po if str((o.get("initial") or {}).get("text", "")).startswith("t-")]
        check("SL/TP stay open after exchange-side close (residual risk confirmed)", len(mine) > 0, f"{len(mine)} residual")
        for o in mine:
            r = await gate_client.cancel_price_order(s, str(o.get("id")))
            check(f"cancel_price_order {o.get('id')}", bool(r.get("ok")), str(r.get("message") or ""))

        # ---- 5. kill-switch style cancel of a resting entry order ----
        rest_px = (last * Decimal("0.80")).quantize(Decimal("0.1"))
        rest_id = f"t-e2e-rst-{tag}"
        rres = await gate_client.place_order(
            s, symbol=symbol, side="BUY", quantity=qty, price=rest_px, client_order_id=rest_id,
            order_type="LIMIT", time_in_force="GTC", stop_loss=None, take_profit=None,
            stop_price_type="MARK", protection_expiration=86400,
        )
        check("resting entry order placed", bool(rres.get("ok")), f"status={rres.get('status')} {rres.get('message') or ''}")
        await asyncio.sleep(1)
        from app.core.kill_switch import cancel_entry_orders

        summary = await cancel_entry_orders(_EmptySession(), s)
        check("kill switch cancels our t- entry order on exchange", summary.get("remote_canceled", 0) >= 1, str(summary))
        left = [o for o in await gate_client.list_open_orders(s, symbol) if str(o.get("text", "")).startswith("t-e2e")]
        check("no resting e2e order left", not left, f"{len(left)} left")

        # ---- 6. history endpoints now have data ----
        await asyncio.sleep(2)
        od = await gate_client._request(s, "GET", "/futures/usdt/orders",
                                        query={"status": "finished", "contract": symbol, "limit": 5}, auth=True)
        check("orders(finished) has data", bool(od), str(sorted((od or [{}])[0].keys()))[:200])
        mt = await gate_client._request(s, "GET", "/futures/usdt/my_trades", query={"contract": symbol, "limit": 5}, auth=True)
        check("my_trades has data (fee field present)", bool(mt) and "fee" in mt[0], str(sorted((mt or [{}])[0].keys()))[:200])
        acct = await gate_client.get_account(s)
        check("get_account after trading", acct.get("equity", Decimal(0)) > 0)
    finally:
        # ---- cleanup: never leave risk on the account ----
        try:
            size = await _position_size(s, symbol) if traded else 0
            if size != 0:
                side = "LONG" if size > 0 else "SHORT"
                r = await gate_client.close_position(
                    s, symbol=symbol, side=side, quantity=abs(size), client_order_id=f"t-e2e-clean-{tag}")
                print(f"cleanup: flatten {side} {abs(size)} -> {r.get('status')}")
            if traded:
                for o in await _price_orders(s, "open", symbol):
                    if str(o.get("initial", {}).get("text", "") or o.get("text", "")).startswith("t-"):
                        await gate_client.cancel_price_order(s, str(o.get("id")))
                for o in await gate_client.list_open_orders(s, symbol):
                    if str(o.get("text", "")).startswith("t-e2e"):
                        await gate_client.cancel_order(s, str(o.get("text")), exchange_order_id=str(o.get("id")))
                print("cleanup: done; final size =", await _position_size(s, symbol))
        except Exception as exc:  # noqa: BLE001
            print("CLEANUP ERROR - check the testnet account manually:", exc)

        stop_ws.set()
        await asyncio.wait_for(ws_task, timeout=10) if not ws_task.done() else None

    # ---- WS report ----
    print("\n=== WS (private, testnet host) ===")
    print("host:", futures_ws_host(True))
    for kind in ("orders", "usertrades", "positions"):
        evs = events.get(kind, [])
        print(f"{kind}: {len(evs)} events", sorted(evs[0].keys())[:30] if evs else "")
    ev_o = events.get("orders", [])
    need_o = {"id", "text", "contract", "size", "left", "status", "finish_as", "fill_price"}
    check("WS futures.orders received", bool(ev_o))
    if ev_o:
        have = set().union(*[set(e) for e in ev_o])
        check("WS orders carry fields ingest needs", need_o <= have, f"missing={sorted(need_o - have)}")
    ev_t = events.get("usertrades", [])
    check("WS futures.usertrades received", bool(ev_t))
    if ev_t:
        have = set().union(*[set(e) for e in ev_t])
        need_t = {"id", "order_id", "contract", "size", "price", "fee"}
        check("WS usertrades carry fields ingest needs", need_t <= have, f"missing={sorted(need_t - have)}")

    bad = [r for r in RESULTS if not r[1]]
    print(f"\nRESULT: {len(RESULTS) - len(bad)}/{len(RESULTS)} checks passed")
    for n, _, d in bad:
        print("  FAILED:", n, d)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
