"""Keep owner-only visual references separate from dialogue and persona exports."""

import sqlalchemy as sa
from alembic import op

revision = "0145_persona_appearance"
down_revision = "0144_merge_group_read"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "persona_appearance",
        sa.Column("persona_id", sa.String(64), sa.ForeignKey("personas.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("character_prompt", sa.Text(), nullable=False),
        sa.Column("reference_png", sa.LargeBinary(), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("persona_appearance")
