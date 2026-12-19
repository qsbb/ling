"""Keep per-item vision retries separate from download failures."""

import sqlalchemy as sa
from alembic import op

revision = "0165_media_vision_retry"
down_revision = "0164_message_platform_mentions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("media_evidence", sa.Column("vision_failures", sa.Integer(), server_default="0", nullable=False))
    op.add_column("media_evidence", sa.Column("vision_retry_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("media_evidence", "vision_retry_at")
    op.drop_column("media_evidence", "vision_failures")
