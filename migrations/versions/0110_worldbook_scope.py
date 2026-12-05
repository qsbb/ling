"""Create the separately authorized ordinary Web chat worldbook ledger."""

import sqlalchemy as sa
from alembic import op

revision = "0110_worldbook_scope"
down_revision = "0109_memory_preference_values"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "worldbook_chat_grants",
        sa.Column("window_id", sa.String(64), sa.ForeignKey("windows.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("batch_id", sa.String(64), primary_key=True),
        sa.Column("claim_id", sa.String(64), primary_key=True),
        *[sa.Column(key, sa.String(64), nullable=False) for key in (
            "actor_id", "owner_user_id", "subject_id", "persona_id", "worldline", "model_ref",
        )],
        *[sa.Column(key, sa.Integer(), nullable=False) for key in (
            "persona_revision", "window_revision", "policy_revision", "forget_generation", "source_revision", "revision",
        )],
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("worldbook_chat_grants")
