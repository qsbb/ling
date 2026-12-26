"""Keep a private, optional daily intention apart from title, action and outcome."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0180_day_focus"
down_revision = "0179_schedule_rules"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("day_plans", sa.Column("outline", JSONB(), nullable=True))


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM day_plans WHERE outline IS NOT NULL)")):
        raise RuntimeError("日程已保存当日取舍，请先备份并移出这些内容再回退。")
    op.drop_column("day_plans", "outline")
