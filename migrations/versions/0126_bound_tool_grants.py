"""Versioned, opt-in scope on existing windows; evidence on existing receipts."""

import sqlalchemy as sa
from alembic import op

revision = "0126_bound_tool_grants"
down_revision = "0125_window_read_observations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "desktop_devices", sa.Column("qq_grant", sa.JSON(none_as_null=True), nullable=True)
    )
    op.add_column("windows", sa.Column("tool_grants", sa.JSON(), nullable=True))
    op.add_column("delivery_receipts", sa.Column("action_evidence", sa.JSON(), nullable=True))


def downgrade() -> None:
    # Roll back the application/worker with this additive schema intact. An empty
    # installation may physically downgrade, but an opt-in or receipt must not be
    # lost, nor may resetting grant revisions resurrect old pending authority.
    op.execute(
        "LOCK TABLE desktop_devices, windows, operations, delivery_receipts IN ACCESS EXCLUSIVE MODE"
    )
    used = op.get_bind().scalar(
        sa.text("""
        SELECT EXISTS(SELECT 1 FROM operations WHERE kind='qq.capability')
            OR EXISTS(SELECT 1 FROM windows WHERE json_typeof(tool_grants)='object')
            OR EXISTS(SELECT 1 FROM desktop_devices WHERE json_typeof(qq_grant)='object')
            OR EXISTS(SELECT 1 FROM delivery_receipts WHERE json_typeof(action_evidence)='object')
    """)
    )
    if used:
        raise RuntimeError(
            "QQ 操作、授权或回执已存在：保留新增字段，回滚应用和 worker；不执行有损降库。"
        )
    op.drop_column("delivery_receipts", "action_evidence")
    op.drop_column("windows", "tool_grants")
    op.drop_column("desktop_devices", "qq_grant")
