"""Tests for scripts/backup_db.py: WAL-safe copy, verification, retention."""

from __future__ import annotations

import os
import sqlite3

import pytest

from scripts import backup_db


def _make_db(path):
    con = sqlite3.connect(str(path))
    con.execute("pragma journal_mode=WAL")
    con.execute("create table strategies (id integer primary key)")
    con.execute("create table alembic_version (version_num text)")
    con.execute("insert into alembic_version values ('rev-1')")
    con.execute("insert into strategies default values")
    con.commit()
    con.close()


def test_backup_captures_uncheckpointed_wal_writes(tmp_path):
    db = tmp_path / "gate_ai_trader.db"
    _make_db(db)
    writer = sqlite3.connect(str(db))
    writer.execute("insert into strategies default values")
    writer.commit()
    assert (tmp_path / "gate_ai_trader.db-wal").exists()  # the write is still in the WAL
    try:
        result = backup_db.backup(db_path=db, backup_dir=tmp_path / "backups", keep=30)
    finally:
        writer.close()
    assert result["ok"] is True
    assert result["integrity"] == "ok"
    assert result["rows"]["strategies"] == 2
    assert result["rows"]["alembic_version"] == 1
    assert not list((tmp_path / "backups").glob("*.db-wal"))


def test_prune_keeps_newest_auto_backups_and_never_touches_manual_ones(tmp_path):
    for i in range(4):
        path = tmp_path / f"gate_ai_trader.auto_2026120{i}-000000.db"
        path.write_bytes(b"x")
        os.utime(path, (1000 + i, 1000 + i))
    manual = tmp_path / "gate_ai_trader.pre_unknown_cleanup.db"
    manual.write_bytes(b"x")
    os.utime(manual, (1, 1))

    deleted = backup_db.prune_auto_backups(tmp_path, keep=2)

    assert sorted(deleted) == [
        "gate_ai_trader.auto_20261200-000000.db",
        "gate_ai_trader.auto_20261201-000000.db",
    ]
    assert manual.exists()
    assert len(list(tmp_path.glob("gate_ai_trader.auto_*.db"))) == 2


def test_backup_rejects_missing_database(tmp_path):
    with pytest.raises(FileNotFoundError):
        backup_db.backup(db_path=tmp_path / "missing.db", backup_dir=tmp_path / "backups")
