"""Keep the superseded date of a rescheduled commitment, without duplicating its text."""

import sqlalchemy as sa
from alembic import op

revision = "0151_gist_plan_time"
down_revision = "0150_video_receipts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("commitments", sa.Column("previous_due_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    db = op.get_bind()
    db.execute(sa.text("LOCK TABLE commitments IN ACCESS EXCLUSIVE MODE"))
    if db.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM commitments WHERE previous_due_at IS NOT NULL)")):
        raise RuntimeError("仍有约定包含改期记录，请保留当前架构并用兼容版本回退")
    op.drop_column("commitments", "previous_due_at")
