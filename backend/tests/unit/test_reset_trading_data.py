"""Contract tests for `scripts/reset_trading_data.py`, the only script that deletes data.

Two properties are worth guarding, and neither is enforced by anything at runtime:

1. **Table coverage.** The script's behaviour is defined by three explicit lists
   (`HISTORY_TABLES` / `NEWS_TABLES` / `KEEP_TABLES`). A table added to `app/models.py` but not
   filed into one of them is either **silently under-deleted** (rows survive a "reset") or
   **silently over-deleted** (configuration dies with the history). Today the three lists happen
   to cover every model table exactly once — this pins that "happens to".
2. **What "keep" means.** `system_settings` holds the Gate / OpenAI credentials in plain text
   (CLAUDE.md §5), so a reset that drops or rewrites that row costs a manual re-entry and, if the
   values drift, a live key nobody can verify. The end-to-end test runs the real `--yes` path
   against a migrated temp database and diffs the surviving configuration.

The script is invoked through `main(argv)` instead of `sys.argv`, so no extra process is needed.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from app.database import run_migrations_sync
from app.models import Base
from scripts import reset_trading_data as reset

SECRET_KEY = "gate-live-key-must-survive-reset"
SECRET_VALUE = "gate-live-secret-must-survive-reset"


def test_every_model_table_is_classified() -> None:
    history = set(reset.HISTORY_TABLES)
    news = set(reset.NEWS_TABLES)
    keep = set(reset.KEEP_TABLES)
    model_tables = set(Base.metadata.tables)

    unclassified = model_tables - (history | news | keep)
    assert not unclassified, (
        f"table(s) {sorted(unclassified)} exist in app.models but appear in none of "
        "HISTORY_TABLES / NEWS_TABLES / KEEP_TABLES — reset_trading_data would leave their rows "
        "behind (or delete them) without saying so. File them into one of the three lists."
    )

    stale = (history | news | keep) - model_tables - {"alembic_version"}
    assert not stale, (
        f"table(s) {sorted(stale)} are listed in reset_trading_data but no longer exist in "
        "app.models — the list rotted after a rename/removal and now hides a real gap."
    )

    # A table in two lists is deleted *and* reported as kept: the "will keep" printout would lie.
    assert not (history & news), f"classified as both history and news: {sorted(history & news)}"
    assert not (history & keep), f"classified as both history and keep: {sorted(history & keep)}"
    assert not (news & keep), f"classified as both news and keep: {sorted(news & keep)}"


def _seed(db: Path) -> None:
    """Minimal rows in one table per category: history, news, and all four keep tables."""
    tables = Base.metadata.tables
    engine = create_engine(f"sqlite:///{db.as_posix()}")
    try:
        with engine.begin() as conn:
            conn.execute(
                tables["system_settings"].insert().values(
                    execution_mode="LIVE",
                    gate_live_api_key_enc=SECRET_KEY,
                    gate_live_api_secret_enc=SECRET_VALUE,
                    daily_max_loss_usdt=Decimal("777.77"),
                    allowed_symbols_json=["BTC_USDT"],
                )
            )
            conn.execute(
                tables["strategies"].insert().values(
                    name="alpha",
                    strategy_type="ema_cross",
                    symbol="BTC_USDT",
                    status="RUNNING",
                    total_trades=9,
                    win_trades=6,
                    realized_pnl=Decimal("42.5"),
                    last_run_at=datetime(2025, 1, 2, 3, 4, 5),
                )
            )
            conn.execute(tables["ni_settings"].insert().values(key="probe", value_json={"a": 1}))
            conn.execute(
                tables["ni_calendar_events"].insert().values(
                    external_id="evt-1",
                    source="manual",
                    title="FOMC",
                    scheduled_at=datetime(2025, 2, 1, 18, 0),
                )
            )

            conn.execute(
                tables["trade_orders"].insert().values(
                    client_order_id="c-1", symbol="BTC_USDT", side="LONG"
                )
            )
            conn.execute(
                tables["positions"].insert().values(symbol="BTC_USDT", side="LONG")
            )
            conn.execute(
                tables["order_intents"].insert().values(
                    client_order_id="c-1", symbol="BTC_USDT", side="LONG"
                )
            )
            conn.execute(
                tables["position_stops"].insert().values(
                    position_id=1, symbol="BTC_USDT", side="LONG", stop_price=Decimal("100")
                )
            )
            conn.execute(tables["ni_news_items"].insert().values(title="headline"))
            conn.execute(
                tables["ni_raw_payload"].insert().values(source="rss", payload_blob="{}")
            )
    finally:
        engine.dispose()


def _counts(db: Path, tables: list[str]) -> dict[str, int]:
    conn = sqlite3.connect(db)
    try:
        return {
            t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables
        }
    finally:
        conn.close()


def _row(db: Path, sql: str) -> dict[str, object]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(sql).fetchone()
        assert row is not None, f"expected one row from {sql!r}"
        return dict(row)
    finally:
        conn.close()


@pytest.fixture()
def seeded_db(tmp_path: Path) -> Path:
    db = tmp_path / "reset.db"
    run_migrations_sync(f"sqlite+aiosqlite:///{db.as_posix()}")
    _seed(db)
    return db


def test_dry_run_deletes_nothing(seeded_db: Path) -> None:
    before = _counts(seeded_db, reset.HISTORY_TABLES + reset.NEWS_TABLES)
    assert sum(before.values()) > 0, "seed failed — the dry run below would prove nothing"

    assert reset.main(["--db", str(seeded_db)]) == 0

    assert _counts(seeded_db, reset.HISTORY_TABLES + reset.NEWS_TABLES) == before


def test_yes_clears_history_and_preserves_configuration(seeded_db: Path) -> None:
    assert reset.main(["--db", str(seeded_db), "--yes", "--no-backup"]) == 0

    # Every target table is empty — including the ones that hold no seed rows (a table that the
    # script forgot would only show up as an unfailed count, so assert the whole set).
    remaining = _counts(seeded_db, reset.HISTORY_TABLES + reset.NEWS_TABLES)
    assert {t: n for t, n in remaining.items() if n} == {}

    # Credentials and execution mode must survive byte-for-byte.
    settings = _row(seeded_db, "SELECT * FROM system_settings")
    assert settings["gate_live_api_key_enc"] == SECRET_KEY
    assert settings["gate_live_api_secret_enc"] == SECRET_VALUE
    assert settings["execution_mode"] == "LIVE"
    assert Decimal(str(settings["daily_max_loss_usdt"])) == Decimal("777.77")
    assert json.loads(settings["allowed_symbols_json"]) == ["BTC_USDT"]

    # Strategy definitions survive; only the counters are zeroed.
    strategy = _row(seeded_db, "SELECT * FROM strategies")
    assert strategy["name"] == "alpha"
    assert strategy["symbol"] == "BTC_USDT"
    assert strategy["status"] == "RUNNING"
    assert strategy["total_trades"] == 0
    assert strategy["win_trades"] == 0
    assert Decimal(str(strategy["realized_pnl"])) == Decimal("0")
    assert strategy["last_run_at"] is None

    # News configuration and the calendar are not capture data.
    assert _counts(seeded_db, ["ni_settings", "ni_calendar_events"]) == {
        "ni_settings": 1,
        "ni_calendar_events": 1,
    }


def test_keep_news_leaves_capture_tables_alone(tmp_path: Path) -> None:
    db = tmp_path / "keep_news.db"
    run_migrations_sync(f"sqlite+aiosqlite:///{db.as_posix()}")
    _seed(db)

    assert reset.main(["--db", str(db), "--yes", "--no-backup", "--keep-news"]) == 0

    assert {t: n for t, n in _counts(db, reset.HISTORY_TABLES).items() if n} == {}
    assert _counts(db, ["ni_news_items", "ni_raw_payload"]) == {
        "ni_news_items": 1,
        "ni_raw_payload": 1,
    }, "--keep-news deleted NewsIntel capture tables"
