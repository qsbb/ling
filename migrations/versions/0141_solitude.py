"""Keep self-authored reflections apart from people's records and outward speech."""

import sqlalchemy as sa
from alembic import op

revision = "0141_solitude"
down_revision = "0140_persona_typing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "solitude_reflections",
        sa.Column("activity_id", sa.String(64), primary_key=True),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("persona_id", sa.String(64), nullable=False),
        sa.Column("parent_id", sa.String(64)),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("text", sa.Text()),
        sa.Column("sources", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_solitude_owner", "solitude_reflections", ["actor_id", "persona_id", "created_at"])


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM solitude_reflections)")):
        raise RuntimeError("已保存独处反思，请先备份并迁出这些记录。")
    op.drop_table("solitude_reflections")
