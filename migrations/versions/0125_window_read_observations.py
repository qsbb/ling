"""Keep attachment read summaries in the existing expiring window context."""

import sqlalchemy as sa
from alembic import op

revision = "0125_window_read_observations"
down_revision = "0124_activity_continuity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("window_contexts", sa.Column("read_observations", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("window_contexts", "read_observations")
