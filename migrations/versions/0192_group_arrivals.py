"""Separate reliable receipt from permission to participate in a group."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0192_group_arrivals"
down_revision = "0191_group_sources"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "group_assignments",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("group_id", sa.String(64), sa.ForeignKey("group_identities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("primary_window", sa.String(64)),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("receivers", JSONB(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
    )
    op.create_index("uq_active_group_assignment", "group_assignments", ["group_id"],
                    unique=True, postgresql_where=sa.text("ended_at IS NULL"))
    op.create_index("ix_group_assignment_time", "group_assignments", ["group_id", "started_at"])
    op.create_table(
        "group_arrivals",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("group_id", sa.String(64), sa.ForeignKey("group_identities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("assignment_id", sa.String(64), sa.ForeignKey("group_assignments.id", ondelete="CASCADE"), nullable=False),
        sa.Column("window_id", sa.String(64), sa.ForeignKey("windows.id", ondelete="CASCADE"), nullable=False),
        sa.Column("message_id", sa.String(64), sa.ForeignKey("messages.id", ondelete="SET NULL"), unique=True),
        sa.Column("native_id", sa.String(128)),
        sa.Column("event_key", sa.String(64)),
        sa.Column("receiver", sa.String(128), nullable=False),
        sa.Column("generation", sa.Integer()),
        sa.Column("admitted", sa.Boolean(), nullable=False),
        sa.Column("reason", sa.String(32), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True)),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("recalled_at", sa.DateTime(timezone=True)),
    )
    op.create_index("uq_group_event_claim", "group_arrivals", ["group_id", "event_key"],
                    unique=True, postgresql_where=sa.text("event_key IS NOT NULL AND admitted"))
    op.create_index("ix_group_arrival_native", "group_arrivals", ["window_id", "native_id"])
    op.create_index("ix_group_arrival_event", "group_arrivals", ["group_id", "event_key"])
    op.create_index("ix_group_arrival_time", "group_arrivals", ["window_id", "occurred_at"])


def downgrade() -> None:
    db = op.get_bind()
    db.execute(sa.text("LOCK TABLE group_arrivals, group_assignments IN ACCESS EXCLUSIVE MODE"))
    if db.scalar(sa.text("SELECT EXISTS(SELECT FROM group_assignments)")):
        raise RuntimeError("已有群收件责任记录，旧版可能重复参与。请恢复升级前备份。")
    op.drop_table("group_arrivals")
    op.drop_table("group_assignments")
