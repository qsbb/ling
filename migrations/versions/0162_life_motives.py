"""Bounded private motive records, additive to the old singular reflection."""

import sqlalchemy as sa
from alembic import op

revision = "0162_life_motives"
down_revision = "0161_autonomous_life"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "life_motives",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("persona_id", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("text", sa.Text()),
        sa.Column("tension", sa.Text()),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("privacy_revision", sa.Integer(), nullable=False),
        sa.Column("sources", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("state IN ('active','shelved','closed','satisfied','erased')", name="ck_motive_state"),
        sa.CheckConstraint("revision > 0 AND privacy_revision > 0", name="ck_motive_versions"),
        sa.CheckConstraint("(state IN ('active','shelved')) = (text IS NOT NULL)", name="ck_motive_retained_text"),
    )
    op.create_index("ix_life_motives_owner_state", "life_motives", ["actor_id", "persona_id", "state", "updated_at"])


def downgrade() -> None:
    # A code-only rollback can preserve this inert table. Full schema rollback
    # deletes it, so an operator must first save any consented retained entries.
    op.drop_table("life_motives")
