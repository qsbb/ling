"""IM conversation workbench phase 2: read cursor, reply link, attachments, reactions."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0119_im_chat_phase2"
down_revision = "0118_merge_attach_labels"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("windows", sa.Column("last_read_sequence", sa.Integer(), nullable=True))

    op.add_column(
        "messages",
        sa.Column("reply_to_message_id", sa.String(64), nullable=True),
    )
    op.create_foreign_key(
        "fk_messages_reply_to_message_id",
        "messages",
        "messages",
        ["reply_to_message_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_messages_reply_to_message_id",
        "messages",
        ["reply_to_message_id"],
    )
    op.add_column(
        "messages",
        sa.Column("attachments_json", sa.JSON(none_as_null=True), nullable=True),
    )

    op.create_table(
        "message_reactions",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "window_id",
            sa.String(64),
            sa.ForeignKey("windows.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "message_id",
            sa.String(64),
            sa.ForeignKey("messages.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("subject_id", sa.String(64), nullable=False),
        sa.Column("emoji", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "message_id",
            "subject_id",
            "emoji",
            name="uq_message_reactions_msg_subj_emoji",
        ),
    )
    op.create_index("ix_message_reactions_window_id", "message_reactions", ["window_id"])
    op.create_index("ix_message_reactions_message_id", "message_reactions", ["message_id"])
    op.create_index(
        "ix_message_reactions_window_msg",
        "message_reactions",
        ["window_id", "message_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_message_reactions_window_msg", table_name="message_reactions")
    op.drop_index("ix_message_reactions_message_id", table_name="message_reactions")
    op.drop_index("ix_message_reactions_window_id", table_name="message_reactions")
    op.drop_table("message_reactions")

    op.drop_index("ix_messages_reply_to_message_id", table_name="messages")
    op.drop_constraint("fk_messages_reply_to_message_id", "messages", type_="foreignkey")
    op.drop_column("messages", "attachments_json")
    op.drop_column("messages", "reply_to_message_id")

    op.drop_column("windows", "last_read_sequence")
