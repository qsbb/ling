"""Persist per-conversation pauses independently of connector grants."""

import sqlalchemy as sa
from alembic import op

revision = "0133_window_tool_limits"
down_revision = "0132_onebot_intake"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("windows", sa.Column("external_tools_paused", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("windows", sa.Column("external_tools_revision", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT 1 FROM windows WHERE external_tools_revision <> 0 OR external_tools_paused LIMIT 1")):
        raise RuntimeError("已有会话联网限制记录，不能丢弃暂停状态或使旧请求重新生效。")
    op.drop_column("windows", "external_tools_revision")
    op.drop_column("windows", "external_tools_paused")
