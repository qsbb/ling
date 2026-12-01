"""Private-chat attention tickets: merge back-to-back messages, wait while she is busy."""

import sqlalchemy as sa
from alembic import op

revision = "0104_attention_tickets"
down_revision = "0103_memory_graph"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "attention_tickets",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("window_id", sa.String(64), nullable=False),
        sa.Column("subject_id", sa.String(64), nullable=False),
        sa.Column("message_ids", sa.JSON(), nullable=False),
        sa.Column("latest_message_id", sa.String(64), nullable=False),
        sa.Column("envelope", sa.JSON(), nullable=False),
        sa.Column("channel", sa.String(32), nullable=False),
        sa.Column("trusted_instance", sa.JSON()),
        sa.Column("first_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("wait_reason", sa.String(16), nullable=False),
        sa.Column("busy_kind", sa.String(16)),
        sa.Column("free_at", sa.DateTime(timezone=True)),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("claim_generation", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("postponed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.String(200)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "state IN ('pending', 'claimed', 'done', 'cancelled')",
            name="ck_attention_tickets_state",
        ),
    )
    op.create_index("ix_attention_tickets_window_id", "attention_tickets", ["window_id"])
    op.create_index("ix_attention_tickets_state_due", "attention_tickets", ["state", "due_at"])
    op.create_index(
        "uq_attention_tickets_pending_window",
        "attention_tickets",
        ["window_id"],
        unique=True,
        postgresql_where=sa.text("state = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("uq_attention_tickets_pending_window", table_name="attention_tickets")
    op.drop_index("ix_attention_tickets_state_due", table_name="attention_tickets")
    op.drop_index("ix_attention_tickets_window_id", table_name="attention_tickets")
    op.drop_table("attention_tickets")
