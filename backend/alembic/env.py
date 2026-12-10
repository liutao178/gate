"""Alembic environment for Gate AI Trader.

Schema source of truth is `app.models.Base`. The connection URL comes from
`app.config.get_settings()` so the app and the migration tool can never disagree about
which database they mean. Set `ALEMBIC_DATABASE_URL` to point a one-off command at a
different file (used to generate the baseline against an empty database).

Two settings matter on SQLite:

* ``render_as_batch=True`` — SQLite cannot ``ALTER COLUMN`` or ``DROP COLUMN``. Batch mode
  rewrites the table (create new → copy rows → drop old → rename) instead of emitting SQL
  the dialect rejects.
* ``compare_type=True`` — without it, changing ``NUMERIC(18,8)`` to ``NUMERIC(28,12)`` is
  silently ignored by ``--autogenerate``.
"""

from __future__ import annotations

import os
import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import engine_from_config, pool

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.config import get_settings  # noqa: E402
from app.models import Base  # noqa: E402

config = context.config

if config.config_file_name is not None and not config.attributes.get("skip_logging_config", False):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _sync_url() -> str:
    """The app runs on aiosqlite; Alembic needs a synchronous driver."""
    url = (
        config.attributes.get("database_url")
        or os.environ.get("ALEMBIC_DATABASE_URL")
        or get_settings().database_url
    )
    return str(url).replace("+aiosqlite", "").replace("+asyncpg", "+psycopg2")


# ConfigParser treats '%' as interpolation; escape it so odd paths survive.
config.set_main_option("sqlalchemy.url", _sync_url().replace("%", "%%"))


def _configure(**kwargs: object) -> None:
    context.configure(
        target_metadata=target_metadata,
        render_as_batch=True,
        compare_type=True,
        **kwargs,
    )


def run_migrations_offline() -> None:
    _configure(
        url=_sync_url(),
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        _configure(connection=connection)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
