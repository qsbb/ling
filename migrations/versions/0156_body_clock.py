"""Preserve fractions and the current simulated rest interval across restarts."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0156_body_clock"
down_revision = "0155_handoff_use"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "presence_states",
        sa.Column("body", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )


def downgrade() -> None:
    op.drop_column("presence_states", "body")
