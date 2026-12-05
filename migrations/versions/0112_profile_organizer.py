"""Opt-in private dossier organizer; existing dossiers unchanged."""

import sqlalchemy as sa
from alembic import op

revision = "0112_profile_organizer"
down_revision = "0111_merge_parallel_features"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("natural_person_profiles", sa.Column("organize_since", sa.DateTime(timezone=True)))
    op.add_column("natural_person_profiles", sa.Column("organized_refs", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("natural_person_profiles", "organized_refs")
    op.drop_column("natural_person_profiles", "organize_since")
