"""Persist automatic download attempts separately from invalid media references."""

import sqlalchemy as sa
from alembic import op

revision = "0159_media_download_retry"
down_revision = "0158_group_feedback"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("media_evidence", sa.Column("download_failures", sa.Integer(), server_default="0", nullable=False))
    op.add_column("media_evidence", sa.Column("download_retry_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("media_evidence", "download_retry_at")
    op.drop_column("media_evidence", "download_failures")
