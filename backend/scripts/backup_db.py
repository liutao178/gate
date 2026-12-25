"""WAL-safe backup of the Gate trading database, with verification and retention.

    cd backend
    .\\.venv\\Scripts\\python -m scripts.backup_db
    .\\.venv\\Scripts\\python -m scripts.backup_db --keep 30

Why sqlite3.backup() and not a file copy: the DB runs in WAL mode, new writes live in the -wal
file until checkpointed, so copying only the .db silently loses them. Connection.backup() is
WAL-safe and works while the backend is writing.

Writes data/backups/gate_ai_trader.auto_<stamp>.db, verifies `pragma integrity_check` and the
row counts of the core tables, then keeps only the newest --keep auto backups. Manual backups
(gate_ai_trader.pre_*, gate_ai_trader.safe_upgrade_*) are never touched.

Prints one JSON line; exits non-zero when the backup or its verification fails.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
DB_PATH = BACKEND_DIR / "data" / "gate_ai_trader.db"
BACKUP_DIR = BACKEND_DIR / "data" / "backups"
AUTO_PREFIX = "gate_ai_trader.auto_"
CORE_TABLES = ("strategies", "positions", "order_intents", "trade_orders", "system_settings", "alembic_version")


def _counts(path: Path) -> dict[str, int]:
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        existing = {row[0] for row in con.execute("select name from sqlite_master where type='table'")}
        return {table: con.execute(f"select count(*) from {table}").fetchone()[0]
                for table in CORE_TABLES if table in existing}
    finally:
        con.close()


def _integrity(path: Path) -> str:
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        return str(con.execute("pragma integrity_check").fetchone()[0])
    finally:
        con.close()


def prune_auto_backups(backup_dir: Path, keep: int) -> list[str]:
    """Delete the oldest gate_ai_trader.auto_*.db beyond `keep`; returns deleted names."""
    if keep < 1:
        return []
    files = sorted(backup_dir.glob(f"{AUTO_PREFIX}*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    deleted: list[str] = []
    for path in files[keep:]:
        for suffix in ("", "-wal", "-shm"):
            target = path.with_name(path.name + suffix)
            if target.exists():
                target.unlink()
        deleted.append(path.name)
    return deleted


def backup(db_path: Path = DB_PATH, backup_dir: Path = BACKUP_DIR, keep: int = 30) -> dict:
    if not db_path.exists():
        raise FileNotFoundError(f"database not found: {db_path}")
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = backup_dir / f"{AUTO_PREFIX}{stamp}.db"
    suffix = 1
    while dest.exists():
        dest = backup_dir / f"{AUTO_PREFIX}{stamp}-{suffix}.db"
        suffix += 1

    src = sqlite3.connect(str(db_path), timeout=30)
    dst = sqlite3.connect(str(dest))
    try:
        src.backup(dst)
        # The source is WAL mode, so the copy inherits it and would sprout -shm/-wal siblings on
        # first read. A backup should be one self-contained file.
        dst.execute("pragma journal_mode=DELETE")
    finally:
        dst.close()
        src.close()

    integrity = _integrity(dest)
    if integrity != "ok":
        raise RuntimeError(f"integrity_check failed on backup: {integrity}")
    copied = _counts(dest)
    live = _counts(db_path)
    missing = sorted(set(live) - set(copied))
    if missing:
        raise RuntimeError(f"backup is missing tables present in the live database: {missing}")
    behind = {table: (copied[table], live[table]) for table in copied if copied[table] > live[table]}
    if behind:
        raise RuntimeError(f"backup has more rows than the live database: {behind}")

    deleted = prune_auto_backups(backup_dir, keep)
    # Backups are self-contained (DELETE journal). Any -wal/-shm sibling left by an older copy is stale.
    for stale in list(backup_dir.glob(f"{AUTO_PREFIX}*.db-wal")) + list(backup_dir.glob(f"{AUTO_PREFIX}*.db-shm")):
        try:
            stale.unlink()
        except OSError:
            pass
    kept = len(list(backup_dir.glob(f"{AUTO_PREFIX}*.db")))
    return {
        "ok": True,
        "path": str(dest),
        "bytes": dest.stat().st_size,
        "integrity": integrity,
        "rows": copied,
        "live_rows": live,
        "kept": kept,
        "pruned": deleted,
        "time": datetime.now().isoformat(timespec="seconds"),
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="WAL-safe backup of the Gate database")
    parser.add_argument("--keep", type=int, default=30, help="how many newest auto backups to keep (default 30)")
    args = parser.parse_args()
    started = time.time()
    try:
        result = backup(keep=args.keep)
    except Exception as exc:  # noqa: BLE001 - the scheduled task needs a machine-readable failure
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    result["seconds"] = round(time.time() - started, 2)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
