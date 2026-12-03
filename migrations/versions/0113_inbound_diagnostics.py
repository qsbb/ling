"""Bounded inbound status projection; no historical backfill."""

import sqlalchemy as sa
from alembic import op

revision = "0113_inbound_diagnostics"
down_revision = "0112_profile_organizer"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "inbound_diagnostics",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "message_id",
            sa.String(64),
            sa.ForeignKey("messages.id", ondelete="CASCADE"),
            unique=True,
        ),
        sa.Column("channel", sa.String(24), nullable=False),
        sa.Column("is_group", sa.Boolean()),
        sa.Column("ticket_id", sa.String(64)),
        sa.Column("defer_id", sa.String(64)),
        sa.Column("pending_id", sa.String(64)),
        sa.Column("asr_id", sa.String(64)),
        sa.Column("phases", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_inbound_diagnostics_updated_at", "inbound_diagnostics", ["updated_at"])


def downgrade() -> None:
    op.drop_table("inbound_diagnostics")
