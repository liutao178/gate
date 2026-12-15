"""One-off: exercise `margin_auto_reduce` on TESTNET without waiting for a real price move.

At 40x the liquidation price sits ~2% from the mark, i.e. CRITICAL (<=3%). `liq_guard.evaluate` runs
every 5s and, with `margin_auto_reduce` ON (the default), must act on its own through the real code
path. The stop/tp are placed far away so the local/exchange protection cannot be what closes it.

Restores: leverage back to 2, any remaining position closed, residual conditionals cancelled.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import urllib.request
import uuid
from decimal import Decimal

from app.core.gate_client import gate_client
from app.database import SessionLocal, get_system_settings

DB = "data/gate_ai_trader.db"


def rows(sql: str, *args):
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


async def market(sym: str):
    async with SessionLocal() as s:
        st = await get_system_settings(s)
    meta = await gate_client.get_market_meta(sym, settings=st)
    raw = meta.get("raw") or {}
    return st, meta, Decimal(str(raw.get("last_price") or raw.get("mark_price") or 0))


async def main() -> int:
    base_order = rows("select coalesce(max(id),0) m from trade_orders")[0]["m"]
    base_alert = rows("select coalesce(max(id),0) m from alerts")[0]["m"]
    sym = "ETH_USDT"
    try:
        st, meta, mark = await market(sym)
        tick = Decimal(str(meta.get("price_tick") or "0.05"))
        print("mark=%s tick=%s" % (mark, tick), flush=True)

        lev = await gate_client.set_leverage(st, sym, Decimal("40"))
        print("set_leverage 40 ->", lev.get("ok"), flush=True)

        entry = ((mark * Decimal("1.002")) / tick).to_integral_value() * tick
        sl = ((mark * Decimal("0.80")) / tick).to_integral_value() * tick
        tp = ((mark * Decimal("1.30")) / tick).to_integral_value() * tick
        cid = f"t-gat-liq-{uuid.uuid4().hex[:8]}"
        res = await gate_client.place_order(
            st, symbol=sym, side="BUY", quantity=Decimal("1"), price=entry,
            client_order_id=cid, order_type="LIMIT", time_in_force="GTC",
            stop_loss=sl, take_profit=tp, stop_price_type="MARK",
            protection_expiration=604800, protective=False, reduce_only=False,
        )
        print("entry ->", {k: res.get(k) for k in ("ok", "status", "error_code", "message")}, flush=True)

        acted = False
        for i in range(24):  # 2 minutes
            time.sleep(5)
            pos = await gate_client.get_positions(st)
            alerts = rows("select level,event_key,message from alerts where id>? order by id", base_alert)
            new_orders = rows(
                "select id,client_order_id,status,quantity,realized_pnl from trade_orders where id>? order by id",
                base_order,
            )
            print("[%ds] exchange positions=%s" % (
                (i + 1) * 5, [(p["symbol"], p["side"], p["quantity"]) for p in pos]), flush=True)
            for a in alerts:
                print("   ALERT %s %s %s" % (a["level"], a["event_key"], (a["message"] or "")[:120]), flush=True)
            for o in new_orders:
                print("   ORDER #%s %s %s qty=%s pnl=%s" % (
                    o["id"], o["client_order_id"], o["status"], o["quantity"], o["realized_pnl"]), flush=True)
            if any(a["event_key"] == "MARGIN_AUTO_REDUCE" for a in alerts):
                acted = True
                break
        print("acted:", acted, flush=True)

        pos = await gate_client.get_positions(st)
        print("final exchange positions:", [(p["symbol"], p["side"], p["quantity"]) for p in pos], flush=True)
        print("local positions:", [dict(r) for r in rows(
            "select id,symbol,side,quantity,status,close_reason,realized_pnl from positions order by id desc limit 3")], flush=True)
        print("audit:", [dict(r) for r in rows(
            "select id,final_action,risk_reason from audit_logs order by id desc limit 5")], flush=True)
    finally:
        # cleanup: close anything left, cancel conditionals, restore leverage
        try:
            async with SessionLocal() as s:
                st = await get_system_settings(s)
            for p in await gate_client.get_positions(st):
                if p["symbol"] == sym:
                    r = await gate_client.close_position(
                        st, symbol=sym, side=p["side"], quantity=Decimal(str(p["quantity"])),
                        client_order_id=f"t-man-liqclean-{uuid.uuid4().hex[:6]}", protective=True,
                    )
                    print("cleanup close ->", r.get("status"), flush=True)
            try:
                po = await gate_client._request(
                    st, "GET", f"/futures/{gate_client.SETTLE}/price_orders",
                    query={"contract": sym, "status": "open"}, auth=True)
                for o in (po or []):
                    await gate_client.cancel_price_order(st, str(o.get("id")))
                print("cancelled conditionals:", len(po or []), flush=True)
            except Exception as exc:  # noqa: BLE001
                print("conditional cleanup failed:", exc, flush=True)
            r = await gate_client.set_leverage(st, sym, Decimal("2"))
            print("leverage restored 2 ->", r.get("ok"), flush=True)
        except Exception as exc:  # noqa: BLE001
            print("cleanup failed:", exc, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
