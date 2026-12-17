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
    # Dropping a replacement would expose its superseded parents again.
    # Older readers also cannot verify account bindings or resume scans.
    db = op.get_bind()
    db.execute(sa.text("LOCK TABLE memory_gist_sweeps, memory_gist_batches IN ACCESS EXCLUSIVE MODE"))
    if db.scalar(sa.text("""
        SELECT EXISTS (SELECT 1 FROM memory_gist_batches WHERE kind <> 'live' OR basis IS NOT NULL)
            OR EXISTS (SELECT 1 FROM memory_gist_sweeps WHERE state IN ('running', 'paused'))
    """)):
        raise RuntimeError("仍有依赖新版授权、阶段整理或回填进度的经历，请使用兼容版本回退")
    op.drop_table("memory_gist_sweeps")
    op.drop_column("memory_gist_batches", "basis")
    op.drop_column("memory_gist_batches", "kind")
