"""Alembic migration contract tests.

1. Upgrading an empty DB to `head` matches `app.models.Base.metadata` with zero drift
   (fails immediately if someone edits `models.py` without creating a migration).
2. `run_migrations_sync()` is idempotent on an already-migrated DB.
3. Legacy pre-Alembic DBs (tables exist, no `alembic_version`) are auto-stamped at
   `BASELINE_REVISION` and upgraded to `head` without losing data.
4. `downgrade base` -> `upgrade head` round-trips cleanly.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from alembic.config import Config as AlembicConfig
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import NullPool

from alembic import command as alembic_command
from app.config import BACKEND_ROOT
from app.database import BASELINE_REVISION, run_migrations_sync
from app.models import Base


def _alembic_cfg(db_path: Path) -> AlembicConfig:
    cfg = AlembicConfig(str(BACKEND_ROOT / "alembic.ini"))
    cfg.attributes["database_url"] = f"sqlite:///{db_path.as_posix()}"
    cfg.attributes["skip_logging_config"] = True
    return cfg


def test_fresh_db_upgrade_matches_models(tmp_path: Path) -> None:
    db = tmp_path / "fresh.db"
    run_migrations_sync(f"sqlite+aiosqlite:///{db.as_posix()}")

    # Idempotent second pass
    run_migrations_sync(f"sqlite+aiosqlite:///{db.as_posix()}")

    # All model tables must exist + alembic_version
    eng = create_engine(f"sqlite:///{db.as_posix()}", poolclass=NullPool)
    try:
        with eng.connect() as conn:
            tables = set(inspect(conn).get_table_names())
    finally:
        eng.dispose()
    expected = set(Base.metadata.tables.keys()) | {"alembic_version"}
    assert expected.issubset(tables)

    # Zero schema drift between Alembic head and app.models.Base
    alembic_command.check(_alembic_cfg(db))


def test_downgrade_and_reupgrade_roundtrip(tmp_path: Path) -> None:
    db = tmp_path / "roundtrip.db"
    cfg = _alembic_cfg(db)

    alembic_command.upgrade(cfg, "head")
    alembic_command.downgrade(cfg, "base")
    alembic_command.upgrade(cfg, "head")
    alembic_command.check(cfg)


def test_profile_migration_preserves_limits(tmp_path: Path) -> None:
    from sqlalchemy.orm import Session

    from app.models import SystemSetting

    db = tmp_path / "profiles.db"
    cfg = _alembic_cfg(db)
    alembic_command.upgrade(cfg, "head")
    engine = create_engine(f"sqlite:///{db.as_posix()}", poolclass=NullPool)
    with Session(engine) as session:
        session.add(SystemSetting(max_leverage=2, daily_loss_limit_pct=0.015, margin_auto_reduce=False))
        session.commit()
    alembic_command.downgrade(cfg, "c7b1e4a20d58")
    alembic_command.upgrade(cfg, "head")
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute(
            "SELECT risk_profile, max_leverage, daily_loss_limit_pct, margin_auto_reduce FROM system_settings"
        ).fetchone() == ("CUSTOM", 2, 0.015, 0)


def test_legacy_pre_alembic_db_upgrades_cleanly(tmp_path: Path) -> None:
    """A pre-Alembic DB (like v1.0.8) has tables & rows but no `alembic_version`.

    Requires a real database to copy from: synthesising one with `create_all` produces the
    *current* schema, which is not the legacy shape this test is about.
    """
    real_db = BACKEND_ROOT / "data" / "gate_ai_trader.db"
    if not real_db.exists():
        pytest.skip("needs backend/data/gate_ai_trader.db; run init_db first")

    db = tmp_path / "legacy.db"
    with closing(sqlite3.connect(f"file:{real_db.as_posix()}?mode=ro", uri=True)) as source, \
            closing(sqlite3.connect(db)) as target:
        source.backup(target)
        if "risk_profile" in {column[1] for column in target.execute("PRAGMA table_info(system_settings)")}:
            target.execute("ALTER TABLE system_settings DROP COLUMN risk_profile")
    # Ensure we test the pre-Alembic state even if the real DB gets stamped later.
    conn = sqlite3.connect(db)
    conn.execute("DROP TABLE IF EXISTS alembic_version")
    before_settings = conn.execute("SELECT COUNT(*) FROM system_settings").fetchone()[0]
    before_orders = conn.execute("SELECT COUNT(*) FROM trade_orders").fetchone()[0]
    conn.commit()
    conn.close()

    run_migrations_sync(f"sqlite+aiosqlite:///{db.as_posix()}")

    # Verify version table was created at head and rows survived intact
    conn = sqlite3.connect(db)
    rev = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    after_settings = conn.execute("SELECT COUNT(*) FROM system_settings").fetchone()[0]
    after_orders = conn.execute("SELECT COUNT(*) FROM trade_orders").fetchone()[0]
    conn.close()

    assert rev != BASELINE_REVISION  # upgraded past baseline to head
    assert after_settings == before_settings
    assert after_orders == before_orders

    # After upgrade, legacy DB has zero drift from models.py
    alembic_command.check(_alembic_cfg(db))
