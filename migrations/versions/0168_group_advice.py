"""Store the owner's optional group background separately from remembered experiences."""

import sqlalchemy as sa
from alembic import op

revision = "0168_group_advice"
down_revision = "0167_actor_revisions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "group_window_advice",
        sa.Column("window_id", sa.String(64), sa.ForeignKey("windows.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("scope", sa.String(16), nullable=False),
        sa.Column("instance_id", sa.String(16), nullable=False),
        sa.Column("group_ref", sa.String(256), nullable=False),
        sa.Column("text", sa.String(400), nullable=False),
        sa.Column("revision", sa.String(64), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("group_window_advice")
