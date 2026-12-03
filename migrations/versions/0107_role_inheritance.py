"""Add owner-private role inheritance packages."""

import sqlalchemy as sa
from alembic import op

revision = "0107_role_inheritance"
down_revision = "0106_group_jargon"
branch_labels = None
depends_on = None


def upgrade() -> None:
    name = "role_inheritance_batches"
    op.create_table(
        name,
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("owner_subject_id", sa.String(64), nullable=False),
        sa.Column("owner_user_id", sa.String(64), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("source_kind", sa.String(16), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("base_persona_id", sa.String(64), nullable=False),
        sa.Column("base_revision", sa.Integer(), nullable=False),
        sa.Column("persona_id", sa.String(64), nullable=True),
        sa.Column("forget_generation", sa.Integer(), nullable=False),
        sa.Column("focus", sa.String(96), nullable=False),
        sa.Column("display_name", sa.String(64), nullable=False),
        sa.Column("draft", sa.JSON(), nullable=False),
        sa.Column("confirm_digest", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        if_not_exists=True,
    )
    for column in ("actor_id", "owner_subject_id", "persona_id", "expires_at"):
        op.create_index(f"ix_{name}_{column}", name, [column], if_not_exists=True)


def downgrade() -> None:
    op.drop_table("role_inheritance_batches", if_exists=True)
