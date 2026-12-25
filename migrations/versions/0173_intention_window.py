"""Allow date ranges of any length for future intentions."""

import sqlalchemy as sa
from alembic import op

revision = "0173_intention_window"
down_revision = "0172_daily_planning"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("ck_schedule_intentions_span", "schedule_intentions", type_="check")


def downgrade() -> None:
    # Never truncate a stored range to make an older schema fit.
    if op.get_bind().scalar(sa.text(
        "SELECT EXISTS (SELECT 1 FROM schedule_intentions WHERE target_end_day - target_start_day > 90)"
    )):
        raise RuntimeError("存在跨度超过 90 天的日程意向，无法无损恢复旧约束")
    op.create_check_constraint(
        "ck_schedule_intentions_span", "schedule_intentions", "target_end_day - target_start_day <= 90",
    )
