"""Record OneBot socket boundaries independently of a user's private identity."""

import sqlalchemy as sa
from alembic import op

revision = "0195_onebot_connections"
down_revision = "0194_attachment_retention"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "onebot_connections",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("instance_id", sa.String(16), nullable=False),
        sa.Column("receiver", sa.String(32)),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True)),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
        sa.Column("reason", sa.String(40)),
        sa.Column("unprocessed", sa.Integer(), nullable=False),
    )
    op.create_index("ix_onebot_connection_time", "onebot_connections", ["actor_id", "instance_id", "opened_at"])


def downgrade() -> None:
    op.drop_table("onebot_connections")
