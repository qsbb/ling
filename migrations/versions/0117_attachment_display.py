"""Separate the platform display label from words a sender actually said."""

import sqlalchemy as sa
from alembic import op

revision = "0117_attachment_display"
down_revision = "0116_message_attachments"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("messages", sa.Column("attachment_display", sa.Text, nullable=True))


def downgrade() -> None:
    op.drop_column("messages", "attachment_display")
