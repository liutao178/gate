"""enable margin_auto_reduce

Revision ID: c7b1e4a20d58
Revises: 9f0f32b973b3
Create Date: 2026-12-11 10:12:00.000000

Product decision (docs/Gate-v1.0.10-行情可靠性.md §2.5): automatic liquidation-distance reduction
ships ON. The model default covers new installs; this data migration flips the already-existing
row, which would otherwise keep the old default forever (column default is Python-side only).

Deliberately unconditional: an install that had it off gets it on. Turning protection off is still
allowed through 系统设置 → 强平距离防护, and `liq_guard` then alerts once per process
(`LIQ_AUTO_REDUCE_OFF`) so the choice stays visible.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c7b1e4a20d58'
down_revision: Union[str, Sequence[str], None] = '9f0f32b973b3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Turn the automatic liquidation guard on for existing installs."""
    settings_tbl = sa.table("system_settings", sa.column("margin_auto_reduce", sa.Boolean))
    # Lightweight table + bound True keeps this portable across SQLite (0/1) and boolean dialects.
    op.execute(settings_tbl.update().values(margin_auto_reduce=True))


def downgrade() -> None:
    """Restore the pre-v1.0.10 default (alert only, no automatic orders)."""
    settings_tbl = sa.table("system_settings", sa.column("margin_auto_reduce", sa.Boolean))
    op.execute(settings_tbl.update().values(margin_auto_reduce=False))
