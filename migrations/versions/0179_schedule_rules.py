"""Retain confirmed schedule templates, scoped adjustments and replay receipts."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0179_schedule_rules"
down_revision = "0178_followup"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "schedule_calendar_changes",
        sa.Column("actor_id", sa.String(64), primary_key=True),
        sa.Column("request_key", sa.String(36), primary_key=True),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("subject_id", sa.String(64), nullable=False),
        sa.Column("schedule_id", sa.String(64), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("adjustment_id", sa.String(64)),
        sa.Column("notice_id", sa.String(120)),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("actor_id", "schedule_id", "notice_id", name="uq_calendar_notice"),
        sa.CheckConstraint("revision > 0", name="ck_calendar_change_revision"),
        sa.CheckConstraint(
            "action IN ('save', 'cancel', 'adjust', 'restore', 'replay')",
            name="ck_calendar_change_action",
        ),
        sa.CheckConstraint(
            "(adjustment_id IS NOT NULL) = (action IN ('adjust', 'restore', 'replay'))",
            name="ck_calendar_change_adjustment",
        ),
    )
    op.create_index(
        "uq_calendar_change_revision", "schedule_calendar_changes",
        ["actor_id", "schedule_id", "revision"], unique=True,
        postgresql_where=sa.text("action <> 'replay'"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM schedule_calendar_changes)")):
        raise RuntimeError("已保存班表、课表或调整记录。请保留完整数据库备份，旧版本无法读取这些记录。")
    op.drop_table("schedule_calendar_changes")
