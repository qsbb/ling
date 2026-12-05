"""Scoped disclosure grants for isolated, non-delivering preview."""
import sqlalchemy as sa
from alembic import op

revision = "0107_chat_disclosure"
down_revision = "0106_group_jargon"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chat_disclosure_grants",
        sa.Column("window_id", sa.String(64), primary_key=True),
        sa.Column("source_ref", sa.String(240), primary_key=True),
        *(sa.Column(name, sa.String(64), nullable=False) for name in
          ("owner_id", "actor_id", "subject_id", "persona_id")),
        *(sa.Column(name, sa.Integer(), nullable=False) for name in
          ("persona_revision", "policy_revision", "forget_generation", "source_revision", "revision")),
        sa.Column("level", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("level IN ('none','busy','summary','detail')", name="ck_chat_disclosure_level"),
    )


def downgrade() -> None:
    op.drop_table("chat_disclosure_grants")
