"""Typed, scoped attachments belonging to an admitted platform message."""

import sqlalchemy as sa
from alembic import op

revision = "0116_message_attachments"
down_revision = "0115_recovery_archive_acl"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "message_attachments",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("message_id", sa.String(64), sa.ForeignKey("messages.id", ondelete="CASCADE"), nullable=False),
        sa.Column("window_id", sa.String(64), nullable=False),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("ordinal", sa.Integer, nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("display_name", sa.String(200)),
        sa.Column("size_bytes", sa.BigInteger),
        sa.Column("platform_ref", sa.JSON, nullable=False),
        sa.Column("evidence_id", sa.String(64), sa.ForeignKey("media_evidence.id", ondelete="SET NULL")),
        sa.Column("read_state", sa.String(32), nullable=False, server_default="not_requested"),
        sa.Column("read_reason", sa.String(48)),
        sa.Column("text_excerpt", sa.Text),
        sa.Column("text_chars_total", sa.Integer),
        sa.Column("content_sha256", sa.String(64)),
        sa.Column("read_at", sa.DateTime(timezone=True)),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("message_id", "ordinal", name="uq_attachment_message_ordinal"),
    )


def downgrade() -> None:
    op.drop_table("message_attachments")
