"""Persist sticker learning candidates independently of the sticker library."""

import sqlalchemy as sa
from alembic import op

revision = "0105_sticker_candidates"
down_revision = "0104_attention_tickets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sticker_candidates",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("storage_key", sa.String(64), nullable=False),
        sa.Column("mime_type", sa.String(64), nullable=False),
        sa.Column("source_group_id", sa.String(64), nullable=False),
        sa.Column("seen_count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("status", sa.String(24), nullable=False, server_default="pending_tag"),
        sa.Column("emotion_tags", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("scene_hint", sa.Text(), nullable=False, server_default=""),
        sa.Column("caption", sa.Text(), nullable=False, server_default=""),
        sa.Column("confidence", sa.Float()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('pending_tag', 'pending_review', 'approved', 'rejected', 'blocked')",
            name="ck_sticker_candidates_status",
        ),
        sa.CheckConstraint("confidence BETWEEN 0 AND 1", name="ck_sticker_candidates_confidence"),
        if_not_exists=True,
    )
    op.create_index(
        "uq_sticker_candidates_sha256", "sticker_candidates", ["sha256"],
        unique=True, if_not_exists=True,
    )
    op.create_index(
        "ix_sticker_candidates_created_at", "sticker_candidates", ["created_at"], if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_table("sticker_candidates")
