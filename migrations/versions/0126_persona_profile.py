"""Add authored persona profiles, private drafts and publication history."""

import sqlalchemy as sa
from alembic import op

revision = "0126_persona_profile"
down_revision = "0125_window_read_observations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("personas", sa.Column("profile", sa.JSON(), nullable=True))
    op.create_table(
        "persona_profile_drafts",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("author_user_id", sa.String(64), nullable=False),
        sa.Column("author_subject_id", sa.String(64), nullable=False),
        sa.Column("forget_generation", sa.Integer(), nullable=False),
        sa.Column("persona_id", sa.String(64), sa.ForeignKey("personas.id", ondelete="CASCADE")),
        sa.Column("base_revision", sa.Integer()),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("published_revision", sa.Integer()),
        sa.Column("display_name", sa.String(64), nullable=False),
        sa.Column("profile", sa.JSON(), nullable=False),
        sa.Column("import_state", sa.JSON(), nullable=False),
        sa.Column("withdrawn_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_persona_profile_drafts_author_user_id", "persona_profile_drafts", ["author_user_id"],
    )
    op.create_index("ix_persona_profile_drafts_persona_id", "persona_profile_drafts", ["persona_id"])
    op.create_table(
        "persona_profile_versions",
        sa.Column("persona_id", sa.String(64), sa.ForeignKey("personas.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("display_name", sa.String(64), nullable=False),
        sa.Column("profile", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("persona_profile_versions")
    op.drop_table("persona_profile_drafts")
    op.drop_column("personas", "profile")
