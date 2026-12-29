"""Persist the operator-confirmed group cutover and original delivery boundary."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0196_group_transfer"
down_revision = "0195_onebot_connections"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("onebot_effect_attempts", sa.Column("group_route", sa.String(64)))
    op.create_index("ix_onebot_effect_attempts_group_route", "onebot_effect_attempts", ["group_route"])
    op.create_table(
        "group_transfers",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("group_id", sa.String(64), sa.ForeignKey("group_identities.id", ondelete="RESTRICT"),
                  nullable=False),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("action", sa.String(24), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("outcome", JSONB(), nullable=False),
    )
    op.create_index("ix_group_transfer_time", "group_transfers", ["group_id", "at"])


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT FROM group_transfers)")):
        raise RuntimeError("已发生群换接，旧版本不识别停用入口和接管边界。请使用备份恢复。")
    op.drop_table("group_transfers")
    op.drop_index("ix_onebot_effect_attempts_group_route", table_name="onebot_effect_attempts")
    op.drop_column("onebot_effect_attempts", "group_route")
