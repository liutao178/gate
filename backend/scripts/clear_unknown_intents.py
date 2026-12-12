"""Inspect (and, if asked, release) order intents stuck in `UNKNOWN`.

Why this exists - `reconciler` blocks **every** new open while any intent is `UNKNOWN`
(`risk_guard` returns `RECONCILE_REQUIRED`). An intent becomes `UNKNOWN` when the send was
attempted but no *open* order on the exchange matches it; two cases hide there:

* the order reached Gate and filled while the process was down -> resolvable, the reconciler
  finds it in `/orders?status=finished` and marks it FILLED/CANCELED;
* the send never landed -> nothing exists anywhere -> after 5 minutes, with local and remote
  positions in agreement, the reconciler marks it FAILED (`docs/Gate-v1.0.10 §2.6`).

This script shows what the reconciler would decide, and is the escape hatch for when it cannot:
either trigger one pass (`--yes`, safe: runs the normal rules) or mark what is left FAILED
(`--yes --force`, only when you are sure the order never reached the exchange).

Usage:

    cd backend
    .\\.venv\\Scripts\\python -m scripts.clear_unknown_intents              # report only
    .\\.venv\\Scripts\\python -m scripts.clear_unknown_intents --yes        # run one reconcile pass
    .\\.venv\\Scripts\\python -m scripts.clear_unknown_intents --yes --force

Stop the backend first (``.\\stop-all.ps1``) - two writers on the same intent is how you get a
local record that disagrees with the exchange.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = BACKEND_ROOT / "data" / "gate_ai_trader.db"

if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))


def _backup(db: Path) -> Path:
    """WAL-safe copy (CLAUDE.md §3: shutil.copy loses the -wal writes)."""
    bdir = db.parent / "backups"
    bdir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    target = bdir / f"{db.stem}.pre_intent_clear_{stamp}.db"
    src = sqlite3.connect(db)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return target


def _use_database(db: Path) -> None:
    """Point the app modules at `--db` instead of the configured default database."""
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{db.resolve().as_posix()}"


def _rows(db: Path) -> list[tuple]:
    conn = sqlite3.connect(db)
    try:
        return list(
            conn.execute(
                "SELECT id, client_order_id, symbol, side, status, attempts, "
                "exchange_order_id, created_at, last_error "
                "FROM order_intents WHERE status = 'UNKNOWN' ORDER BY created_at"
            )
        )
    finally:
        conn.close()


async def _verdicts(rows: list[tuple]) -> list[str]:
    """Ask the exchange what happened to each intent (read-only)."""
    from types import SimpleNamespace

    from app.core.gate_client import gate_client
    from app.core.reconciler import UNKNOWN_INTENT_RELEASE_SEC, _order_matches_intent, reconciler
    from app.database import SessionLocal, get_system_settings

    out: list[str] = []
    async with SessionLocal() as session:
        settings = await get_system_settings(session)
        positions: dict[str, list[dict]] = {}
        for _id, cid, symbol, side, _status, _attempts, oid, created, _err in rows:
            if isinstance(created, datetime):
                created_at = created
            else:
                try:
                    created_at = datetime.fromisoformat(str(created))
                except ValueError:
                    created_at = None
            age_min = (
                (datetime.now(timezone.utc).replace(tzinfo=None) - created_at).total_seconds() / 60 if created_at else None
            )
            if symbol not in positions:
                try:
                    positions[symbol] = await gate_client.get_positions(settings)
                except Exception as exc:  # noqa: BLE001
                    out.append(f"{cid} {symbol} {side}: 无法读取交易所持仓（{exc}）-> 保持阻断")
                    continue
            try:
                finished = await gate_client.list_finished_orders(settings, symbol)
            except Exception as exc:  # noqa: BLE001
                out.append(f"{cid} {symbol} {side}: 无法读取已结束订单（{exc}）-> 保持阻断")
                continue

            intended = SimpleNamespace(client_order_id=cid, exchange_order_id=oid)
            hit = next((o for o in finished if _order_matches_intent(o, intended)), None)
            age = f"{age_min:.0f} 分钟前" if age_min is not None else "创建时间未知"
            if hit is not None:
                out.append(
                    f"{cid} {symbol} {side}（{age}）: 交易所已有该单 id={hit.get('id')} "
                    f"size={hit.get('size')} left={hit.get('left')} -> 对账会置 FILLED/CANCELED"
                )
                continue
            if age_min is not None and age_min * 60 < UNKNOWN_INTENT_RELEASE_SEC:
                out.append(f"{cid} {symbol} {side}（{age}）: 还太新，等对账（>{UNKNOWN_INTENT_RELEASE_SEC // 60} 分钟才可释放）")
                continue
            agree = await reconciler._positions_agree(session, symbol, positions[symbol])
            out.append(
                f"{cid} {symbol} {side}（{age}）: 交易所无此单、无成交；"
                + ("持仓一致 -> 对账会置 FAILED" if agree else "但持仓不一致 -> 保持阻断")
            )
    return out


def _mark_failed(db: Path, ids: list[int], reason: str) -> int:
    conn = sqlite3.connect(db)
    try:
        cur = conn.executemany(
            "UPDATE order_intents SET status = 'FAILED', last_error = ? WHERE id = ? AND status = 'UNKNOWN'",
            [(reason, i) for i in ids],
        )
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="Report or release order intents stuck in UNKNOWN.")
    ap.add_argument("--yes", action="store_true", help="apply (default is a dry run)")
    ap.add_argument(
        "--force",
        action="store_true",
        help="after the normal pass, mark anything still UNKNOWN as FAILED (needs --yes)",
    )
    ap.add_argument("--db", default=str(DEFAULT_DB), help="database path")
    args = ap.parse_args()

    db = Path(args.db)
    if not db.exists():
        print(f"database not found: {db}", file=sys.stderr)
        return 1

    _use_database(db)
    rows = _rows(db)
    print(f"database: {db}")
    if not rows:
        print("no UNKNOWN intents: opens are not blocked by intents.")
        return 0

    print(f"\n{len(rows)} UNKNOWN intent(s) - every new open is blocked while any of them remain:")
    for _id, cid, symbol, side, _status, attempts, oid, created, err in rows:
        print(f"  #{_id} {cid} {symbol} {side} attempts={attempts} oid={oid or '-'} created={created}")
        if err:
            print(f"      last_error: {err}")

    print("\nexchange verdict:")
    for line in asyncio.run(_verdicts(rows)):
        print(f"  {line}")

    if not args.yes:
        print("\ndry run - re-run with --yes to run one reconcile pass.")
        return 0

    backup = _backup(db)
    print(f"\nbackup: {backup}")

    # One normal pass: applies exactly the rules the running system uses (no second implementation).
    from app.core.reconciler import reconciler

    result = asyncio.run(reconciler.run(trigger="MANUAL"))
    print(
        f"reconcile pass: ok={result.get('ok')} drift={result.get('drift_count')} "
        f"block_open={result.get('block_open')}"
    )
    for action in result.get("actions") or []:
        print(f"  {action}")

    if args.force:
        left = _rows(db)
        if left:
            reason = "released by scripts.clear_unknown_intents --force"
            n = _mark_failed(db, [r[0] for r in left], reason)
            print(f"\nforce: marked {n} remaining intent(s) FAILED ({reason})")
        else:
            print("\nforce: nothing left to do")

    left = _rows(db)
    print(f"\nremaining UNKNOWN: {len(left)}")
    for _id, cid, symbol, side, *_rest in left:
        print(f"  #{_id} {cid} {symbol} {side}")
    if left:
        print("opens stay blocked until these are resolved (see the verdicts above).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
