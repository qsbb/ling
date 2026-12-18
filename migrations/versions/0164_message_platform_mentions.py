"""Keep verified native OneBot group @ references on the original message."""

import sqlalchemy as sa
from alembic import op

revision = "0164_message_platform_mentions"
down_revision = "0163_original_expression"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("messages", sa.Column("platform_mentions", sa.JSON(none_as_null=True), nullable=True))


def downgrade() -> None:
    op.drop_column("messages", "platform_mentions")
