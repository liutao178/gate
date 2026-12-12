"""Reset trading history without touching configuration.

What this does:

* clears every trade-history and runtime table (orders, fills, positions, stops, intents,
  runs, metrics, audits, alerts, reconciliation runs) and the NewsIntel capture tables
* zeroes the per-strategy counters (`total_trades` / `win_trades` / `realized_pnl`)
* keeps API keys, execution mode, risk thresholds, strategy definitions and the news
  calendar — so nothing has to be re-entered afterwards

Why not just delete the .db file: `system_settings` holds the Gate and OpenAI credentials
(stored in plain text, see CLAUDE.md §5). Recreating the database would drop them and the
news calendar along with the rows you actually wanted gone.

Usage:

    cd backend
    .\\.venv\\Scripts\\python -m scripts.reset_trading_data              # dry run
    .\\.venv\\Scripts\\python -m scripts.reset_trading_data --yes        # do it
    .\\.venv\\Scripts\\python -m scripts.reset_trading_data --yes --keep-news

Stop the backend first (``.\\stop-all.ps1``) so no background task writes mid-reset.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = BACKEND_ROOT / "data" / "gate_ai_trader.db"

# Trade history + runtime state.
HISTORY_TABLES = [
    "trade_orders",
    "trade_fills",
    "positions",
    "position_stops",
    "order_intents",
    "strategy_runs",
    "strategy_metrics",
    "audit_logs",
    "alerts",
    "reconciliation_runs",
]

# NewsIntel captured data. Calendar and settings are deliberately NOT in this list.
NEWS_TABLES = [
    "ni_news_items",
    "ni_window_state",
    "ni_constraint_snapshots",
    "ni_confirm_metrics",
    "ni_source_health",
    "ni_nonce",
    "ni_order_class",
    "ni_raw_payload",
    "ni_reduce_progress",
]

KEEP_TABLES = [
    "strategies",
    "system_settings",
    "ni_settings",
    "ni_calendar_events",
    "alembic_version",
]


def _counts(conn: sqlite3.Connection, tables: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for t in tables:
        try:
            out[t] = conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        except sqlite3.OperationalError:
            out[t] = -1  # table missing in this schema version
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Reset trading history, keep configuration.")
    ap.add_argument("--yes", action="store_true", help="actually delete (default is a dry run)")
    ap.add_argument("--keep-news", action="store_true", help="leave NewsIntel capture tables alone")
    ap.add_argument("--db", default=str(DEFAULT_DB), help="database path")
    ap.add_argument("--no-backup", action="store_true", help="skip the safety copy")
    args = ap.parse_args(argv)

    db = Path(args.db)
    if not db.exists():
        print(f"database not found: {db}", file=sys.stderr)
        return 1

    targets = list(HISTORY_TABLES) + ([] if args.keep_news else list(NEWS_TABLES))

    conn = sqlite3.connect(db)
    try:
        before = _counts(conn, targets)
        kept = _counts(conn, KEEP_TABLES)
        total = sum(v for v in before.values() if v > 0)

        print(f"database: {db}")
        print("\nwill clear:")
        for t, n in before.items():
            if n > 0:
                print(f"  {t:26} {n:>6}")
        print(f"  {'TOTAL':26} {total:>6}")

        print("\nwill keep:")
        for t, n in kept.items():
            if n >= 0:
                print(f"  {t:26} {n:>6}")

        if total == 0:
            print("\nnothing to clear.")
            return 0

        if not args.yes:
            print("\ndry run — re-run with --yes to delete.")
            return 0

        if not args.no_backup:
            bdir = db.parent / "backups"
            bdir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup = bdir / f"{db.stem}.pre_reset_{stamp}.db"
            src = sqlite3.connect(db)
            dst = sqlite3.connect(backup)
            src.backup(dst)
            dst.close()
            src.close()
            print(f"\nbackup: {backup}")

        for t in targets:
            try:
                conn.execute(f'DELETE FROM "{t}"')
            except sqlite3.OperationalError:
                pass
        conn.execute(
            "UPDATE strategies SET total_trades=0, win_trades=0, realized_pnl=0, last_run_at=NULL"
        )
        conn.commit()
        conn.execute("VACUUM")
        conn.commit()

        after = _counts(conn, targets)
        leftover = {t: n for t, n in after.items() if n > 0}
        print(f"\ncleared {total} rows. remaining: {leftover or 'none'}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
