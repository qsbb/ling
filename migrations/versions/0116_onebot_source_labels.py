"""Retain opaque origin labels only on newly admitted OneBot archive receipts."""

import sqlalchemy as sa
from alembic import op

revision = "0116_onebot_source_labels"
down_revision = "0115_recovery_archive_acl"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("onebot_recovery_inputs", sa.Column("source_labels", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("onebot_recovery_inputs", "source_labels")
