"""Keep the notification schedule separate from the work that may fulfil it."""
import sqlalchemy as sa
from alembic import op

revision = "0124_activity_continuity"
down_revision = "0123_activity_attention"
branch_labels = None
depends_on = None


def upgrade():
    for name in ("not_before", "cancelled_at", "amended_at"):
        op.add_column("activity_completion_notices", sa.Column(name, sa.DateTime(timezone=True)))
    # The provenance of old deadlines is unknown. Preserve them.
    op.add_column("intents", sa.Column("explicit_deadline", sa.Boolean(), nullable=False, server_default=sa.true()))


def downgrade():
    op.drop_column("intents", "explicit_deadline")
    op.drop_column("activity_completion_notices", "amended_at")
    op.drop_column("activity_completion_notices", "cancelled_at")
    op.drop_column("activity_completion_notices", "not_before")
