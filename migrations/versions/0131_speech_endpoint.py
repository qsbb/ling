"""Keep the selected speech purpose across retries of a Web call."""

import sqlalchemy as sa
from alembic import op

revision = "0131_speech_endpoint"
down_revision = "0130_console_operations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("turns", sa.Column("speech_endpoint", sa.String(160), nullable=True))


def downgrade() -> None:
    op.drop_column("turns", "speech_endpoint")
