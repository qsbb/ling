"""Bounded diagnostic events and guarded maintenance requests."""

import sqlalchemy as sa
from alembic import op

revision = "0130_console_operations"
down_revision = "0129_profile_usage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "console_events",
        sa.Column("cursor", sa.BigInteger, primary_key=True),
        sa.Column("levelno", sa.Integer, nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
    )
    op.create_table(
        "console_maintenance",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("owner", sa.String(64), nullable=False),
        sa.Column("target", sa.String(64), nullable=False),
        sa.Column("snapshot", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("detail", sa.Text, nullable=False),
    )
    op.create_index("ix_console_maintenance_created_at", "console_maintenance", ["created_at"])


def downgrade() -> None:
    op.drop_table("console_maintenance")
    op.drop_table("console_events")
