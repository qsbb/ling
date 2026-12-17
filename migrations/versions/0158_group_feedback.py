"""Keep original event time and confirmed speech audience separate from receipt order."""

import sqlalchemy as sa
from alembic import op

revision = "0158_group_feedback"
down_revision = "0157_body_episodes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "messages", sa.Column("platform_event_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("messages", sa.Column("group_feedback_binding", sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column("messages", "group_feedback_binding")
    op.drop_column("messages", "platform_event_at")
