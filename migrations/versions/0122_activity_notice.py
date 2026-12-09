"""Link an activity to a delivered promise in its original conversation."""

import sqlalchemy as sa
from alembic import op

revision = "0122_activity_notice"
down_revision = "0121_intent_handoffs"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "activity_completion_notices",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "activity_id",
            sa.String(64),
            sa.ForeignKey("activities.id", ondelete="CASCADE"),
            nullable=False,
        ),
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
        sa.Column("target_fingerprint", sa.String(64), nullable=False),
        sa.UniqueConstraint("activity_id", "window_id", name="uq_activity_notice_recipient"),
    )


def downgrade():
    op.drop_table("activity_completion_notices")
