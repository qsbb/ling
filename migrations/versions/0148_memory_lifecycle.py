"""Separate historical consolidation, revocable impressions and confirmed summaries."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0148_memory_lifecycle"
down_revision = "0147_memory_gists"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("memory_gist_batches", sa.Column("kind", sa.String(16), nullable=False, server_default="live"))
    op.add_column("memory_gist_batches", sa.Column("basis", pg.JSONB(), nullable=True))
    op.create_table(
        "memory_gist_sweeps",
        sa.Column("subject_id", sa.String(64), primary_key=True),
        sa.Column("run_id", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("through", sa.DateTime(timezone=True), nullable=False),
        sa.Column("cursor_at", sa.DateTime(timezone=True)),
        sa.Column("cursor_id", sa.String(64)),
        sa.Column("queued", sa.Integer, nullable=False),
        sa.Column("skipped", sa.Integer, nullable=False),
        sa.Column("step", sa.Integer, nullable=False),
    )


def downgrade() -> None:
    # A reader that predates impressions cannot validate their input revisions.
    # Retain the original episodes and removed-source markers.
    op.execute("DELETE FROM memory_gist_batches WHERE kind = 'period'")
    op.drop_table("memory_gist_sweeps")
    op.drop_column("memory_gist_batches", "basis")
    op.drop_column("memory_gist_batches", "kind")
