"""Add optional private natural-person dossiers without changing identity."""

import sqlalchemy as sa
from alembic import op

revision = "0110_natural_person_profile"
down_revision = "0109_memory_preference_values"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "natural_person_profiles",
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("subject_id", sa.String(64), sa.ForeignKey("subjects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("facts_source", sa.String(16), nullable=True),
        sa.Column("facts", sa.JSON(), nullable=False),
        sa.Column("actor_view", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("actor_id", "subject_id"),
    )
    op.create_index("ix_natural_person_profiles_subject_id", "natural_person_profiles", ["subject_id"])


def downgrade() -> None:
    op.drop_index("ix_natural_person_profiles_subject_id", table_name="natural_person_profiles")
    op.drop_table("natural_person_profiles")
