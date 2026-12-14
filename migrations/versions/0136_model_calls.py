"""Keep message and activity model call evidence separate from generated content."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0136_model_calls"
down_revision = "0135_speech_window"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "model_call_evidence",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("reference", sa.String(128), nullable=False, index=True),
        sa.Column("attempt", sa.Integer),
        sa.Column("sources", ARRAY(sa.String(64)), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("delivery", sa.String(32)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, index=True),
    )


def downgrade() -> None:
    op.drop_table("model_call_evidence")
