"""Store private event projections separately from the underlying records."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0147_memory_gists"
down_revision = "0146_work"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "memory_gist_batches",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("subject_id", sa.String(64), nullable=False),
        sa.Column("window_id", sa.String(64), sa.ForeignKey("windows.id", ondelete="CASCADE"), nullable=False),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("visibility", sa.String(32), nullable=False),
        sa.Column("persona_id", sa.String(64), nullable=False),
        sa.Column("channel", sa.String(32), nullable=False),
        sa.Column("account_ref", sa.String(128)),
        sa.Column("identity_ref", sa.String(64)),
        sa.Column("access_revision", sa.Integer(), nullable=False),
        sa.Column("message_ids", pg.ARRAY(sa.String(64)), nullable=False),
        sa.Column("fingerprints", pg.JSONB(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("processed", sa.Integer(), nullable=False),
        sa.Column("sealed", sa.Boolean(), nullable=False),
        sa.Column("last_sequence", sa.BigInteger(), nullable=False),
        sa.Column("last_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("valid_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("recent", pg.JSONB(), nullable=True),
        sa.Column("recent_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_gist_scope", "memory_gist_batches", ["subject_id", "window_id", "last_sequence"])
    op.create_index("ix_gist_messages", "memory_gist_batches", ["message_ids"], postgresql_using="gin")
    op.create_table(
        "memory_gists",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("batch_id", sa.String(64), sa.ForeignKey("memory_gist_batches.id", ondelete="CASCADE"), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("gist", sa.Text(), nullable=False),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("evidence", pg.JSONB(), nullable=False),
        sa.Column("mentioned_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("edited", sa.Boolean(), nullable=False),
        sa.Column("muted", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_memory_gists_batch_id", "memory_gists", ["batch_id"])


def downgrade() -> None:
    db = op.get_bind()
    db.execute(sa.text("LOCK TABLE memory_gist_batches, memory_gists IN ACCESS EXCLUSIVE MODE"))
    if db.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM memory_gist_batches)")):
        raise RuntimeError("仍有经历或待整理的对话，旧版无法保留这些记录，请使用兼容版本回退")
    op.drop_table("memory_gists")
    op.drop_table("memory_gist_batches")
