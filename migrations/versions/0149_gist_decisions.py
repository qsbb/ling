"""Content-free decisions for safe reconstruction and restore."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0149_gist_decisions"
down_revision = "0148_memory_lifecycle"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "memory_gist_decisions",
        sa.Column("event_id", sa.String(64), primary_key=True),
        sa.Column("batch_id", sa.String(64), nullable=False),
        sa.Column("subject_id", sa.String(64), nullable=False),
        sa.Column("window_id", sa.String(64), nullable=False),
        sa.Column("through", sa.Integer, nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("sources", pg.ARRAY(sa.String(64)), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_memory_gist_decisions_subject_id", "memory_gist_decisions", ["subject_id"])
    op.create_index("ix_gist_decision_sources", "memory_gist_decisions", ["sources"], postgresql_using="gin")


def downgrade() -> None:
    # An older binary would neither honor nor export these decisions.
    db = op.get_bind()
    db.execute(sa.text("LOCK TABLE memory_gist_decisions IN ACCESS EXCLUSIVE MODE"))
    if db.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM memory_gist_decisions)")):
        raise RuntimeError("cannot downgrade while memory decisions protect restored or re-indexed records")
    op.drop_table("memory_gist_decisions")
