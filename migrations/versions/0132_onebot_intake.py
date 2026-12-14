"""Per-receiver group intake preference and API/worker revision evidence."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0132_onebot_intake"
down_revision = "0131_speech_endpoint"
branch_labels = None
depends_on = None


def upgrade() -> None:
    table = "onebot_recovery_receivers"
    op.add_column(table, sa.Column("intake_enabled", sa.Boolean()))
    op.add_column(table, sa.Column("intake_live", sa.Boolean()))
    op.add_column(table, sa.Column("intake_revision", sa.BigInteger(), nullable=False, server_default="0"))
    op.add_column(table, sa.Column("intake_since", sa.DateTime(timezone=True)))
    op.add_column(table, sa.Column("paused_count", sa.BigInteger(), nullable=False, server_default="0"))
    op.add_column(table, sa.Column("paused_at", sa.DateTime(timezone=True)))
    op.create_table(
        "onebot_intake_nodes",
        sa.Column("actor_id", sa.String(64), primary_key=True),
        sa.Column("node_id", sa.String(64), primary_key=True),
        sa.Column("role", sa.String(8), nullable=False),
        sa.Column("observed", JSONB(), nullable=False),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text(
        "SELECT EXISTS (SELECT FROM onebot_recovery_receivers WHERE intake_enabled IS NOT NULL)"
    )):
        raise RuntimeError("请先核对并迁移已保存的群消息接收权限，避免旧配置重新开放接收。")
    op.drop_table("onebot_intake_nodes")
    for column in ("paused_count", "paused_at", "intake_enabled", "intake_live", "intake_revision", "intake_since"):
        op.drop_column("onebot_recovery_receivers", column)
