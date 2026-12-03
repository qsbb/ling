"""Add private calendar labels and per-date weekly rule exceptions."""

import sqlalchemy as sa
from alembic import op

revision = "0107_life_calendar"
down_revision = "0106_group_jargon"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agenda_plans", sa.Column("calendar_title", sa.String(120)))
    op.add_column(
        "day_plans",
        sa.Column("calendar_refresh_required", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("schedule_intentions", sa.Column("calendar_selected_day", sa.Date()))
    op.add_column("schedule_intentions", sa.Column("calendar_duration_minutes", sa.Integer()))
    op.add_column(
        "schedule_recurrence_rules",
        sa.Column("title", sa.String(120), nullable=False, server_default="固定作息"),
    )
    op.create_table(
        "schedule_recurrence_exceptions",
        sa.Column(
            "rule_id", sa.String(64),
            sa.ForeignKey("schedule_recurrence_rules.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("occurrence_day", sa.Date(), primary_key=True),
        sa.Column("start_minute", sa.Integer()),
        sa.Column("end_minute", sa.Integer()),
        sa.CheckConstraint(
            "(start_minute IS NULL AND end_minute IS NULL) OR "
            "(start_minute IS NOT NULL AND end_minute IS NOT NULL "
            "AND start_minute >= 0 AND end_minute <= 1440 AND start_minute < end_minute)",
            name="ck_schedule_recurrence_exception_minutes",
        ),
    )


def downgrade() -> None:
    op.drop_table("schedule_recurrence_exceptions")
    op.drop_column("schedule_recurrence_rules", "title")
    op.drop_column("schedule_intentions", "calendar_duration_minutes")
    op.drop_column("schedule_intentions", "calendar_selected_day")
    op.drop_column("day_plans", "calendar_refresh_required")
    op.drop_column("agenda_plans", "calendar_title")
