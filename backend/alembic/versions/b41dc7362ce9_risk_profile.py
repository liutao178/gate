"""Preserve existing limits as the custom risk profile."""

import sqlalchemy as sa
from alembic import op

revision = "b41dc7362ce9"
down_revision = "c7b1e4a20d58"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("system_settings", sa.Column("risk_profile", sa.String(16), nullable=False, server_default="CUSTOM"))


def downgrade() -> None:
    op.drop_column("system_settings", "risk_profile")
