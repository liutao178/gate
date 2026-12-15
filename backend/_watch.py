import sqlite3, time

DB = "data/gate_ai_trader.db"
def one(sql, *a):
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=10)
    try:
        return con.execute(sql, a).fetchone()
    finally:
        con.close()

last_audit = one("select coalesce(max(id),0) from audit_logs")[0]
last_order = one("select coalesce(max(id),0) from trade_orders")[0]
print("watching from audit", last_audit, "order", last_order, flush=True)
deadline = time.time() + 420
seen = last_audit
while time.time() < deadline:
    time.sleep(15)
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        for r in con.execute("select id,final_action,risk_reason,symbol,ai_approved from audit_logs where id>? order by id", (seen,)):
            print("AUDIT #%s %s %s %s ai=%s" % (r["id"], r["final_action"], r["risk_reason"], r["symbol"], r["ai_approved"]), flush=True)
            seen = r["id"]
        o = con.execute("select id,client_order_id,symbol,side,status,quantity from trade_orders where id>? order by id", (last_order,)).fetchall()
        if o:
            for r in o:
                print("ORDER #%s %s %s %s %s qty=%s" % (r["id"], r["client_order_id"], r["symbol"], r["side"], r["status"], r["quantity"]), flush=True)
            p = con.execute("select id,symbol,side,quantity,status,protection_order_id,take_profit_order_id from positions order by id desc limit 1").fetchone()
            print("LAST POSITION:", dict(p) if p else None, flush=True)
            break
    finally:
        con.close()
print("watch done", flush=True)
