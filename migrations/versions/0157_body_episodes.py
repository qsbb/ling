"""Private, source-linked simulated actions and observations."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0157_body_episodes"
down_revision = "0156_body_clock"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "body_episodes",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("persona_id", sa.String(64), nullable=False),
        sa.Column("segment_id", sa.String(64), nullable=False),
        sa.Column("activity_id", sa.String(64)),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("until", sa.DateTime(timezone=True)),
        sa.Column("proposal", JSONB, nullable=False),
        sa.Column("result", JSONB, nullable=False),
        sa.Column("invalidated_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_body_actor_time", "body_episodes", ["actor_id", "occurred_at"])


def downgrade() -> None:
    op.drop_table("body_episodes")
