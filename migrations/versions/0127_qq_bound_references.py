"""Opaque account- and audience-bound source references for QQ operations."""

import sqlalchemy as sa
from alembic import op

revision = "0127_qq_bound_references"
down_revision = "0126_bound_tool_grants"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "qq_bound_references",
        sa.Column("id", sa.String(48), primary_key=True),
        sa.Column("actor", sa.String(64), nullable=False),
        sa.Column("instance", sa.String(128), nullable=False),
        sa.Column("receiver", sa.String(128), nullable=False),
        sa.Column("window_id", sa.String(64), nullable=False),
        sa.Column("subject", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("target", sa.String(128), nullable=False),
        sa.Column("source_message", sa.String(64), nullable=True),
        sa.Column("ciphertext", sa.Text(), nullable=False),
        sa.Column("expires", sa.DateTime(timezone=True), nullable=False),
        sa.Column("claimed_by", sa.String(64), nullable=True),
    )
    op.create_index(
        "ix_qq_ref_account_kind", "qq_bound_references", ["actor", "instance", "receiver", "kind"]
    )
    op.create_index("ix_qq_ref_expiry", "qq_bound_references", ["expires"])


def downgrade() -> None:
    # Keep the check and table removal in one PostgreSQL transaction: new real
    # sources must not appear after the emptiness check but before the DROP.
    op.execute("LOCK TABLE qq_bound_references IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM qq_bound_references)")):
        raise RuntimeError("QQ 来源凭据仍存在；保留当前数据库结构回滚应用，不删除来源。")
    op.drop_table("qq_bound_references")
