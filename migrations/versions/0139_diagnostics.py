"""Indexed history and safe outbox correlation without changing existing receipts."""

import sqlalchemy as sa
from alembic import op

revision = "0139_diagnostics"
down_revision = "0138_onebot_effects"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for column in ("diag_trace", "diag_operation"):
        op.add_column("outbox_events", sa.Column(column, sa.String(64), nullable=True))
    for name, kind in (
        ("diag_time", sa.DateTime(timezone=True)),
        ("diag_operation", sa.String(64)),
        ("diag_group", sa.String(32)),
    ):
        op.add_column("console_events", sa.Column(name, kind, nullable=True))
        op.create_index("ix_console_events_" + name, "console_events", [name])
    op.add_column(
        "console_events",
        sa.Column("owner_only", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    # Older readers do not filter owner-only data. Remove their projections first.
    op.execute("DELETE FROM console_events WHERE owner_only")
    for name in ("diag_time", "diag_operation", "diag_group", "owner_only"):
        op.drop_column("console_events", name)
    for name in ("diag_trace", "diag_operation"):
        op.drop_column("outbox_events", name)
