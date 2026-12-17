"""Preserve historical knowledge visibility without granting a new audience."""

import sqlalchemy as sa
from alembic import op

revision = "0152_work_knowledge"
down_revision = "0151_gist_plan_time"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "knowledge_items", sa.Column("work_granted_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    db = op.get_bind()
    db.execute(sa.text("LOCK TABLE knowledge_items IN ACCESS EXCLUSIVE MODE"))
    if db.scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM knowledge_items WHERE work_granted_at IS NOT NULL)")
    ):
        raise RuntimeError("仍有个人资料授权用于持续事项，请先撤回授权或保留当前架构")
    op.drop_column("knowledge_items", "work_granted_at")
