"""Per-step device expectations and shared, resumable notification decisions."""

import sqlalchemy as sa
from alembic import op

revision = "0199_device_attention"
down_revision = "0198_retire_energy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("schedule_segments", sa.Column("attention", sa.JSON()))
    op.add_column("phone_states", sa.Column("opportunity", sa.JSON()))
    op.add_column("attention_cursor", sa.Column("wait_context", sa.String(64)))
    op.add_column("attention_cursor", sa.Column("focus_context", sa.String(64)))
    op.add_column("attention_tickets", sa.Column("wait_context", sa.String(64)))
    op.add_column("attention_tickets", sa.Column("group_address", sa.String(16)))
    op.drop_index("uq_attention_tickets_pending_window", table_name="attention_tickets")
    op.create_index(
        "uq_attention_tickets_pending_window", "attention_tickets", ["window_id"],
        unique=True, postgresql_where=sa.text("state = 'pending' AND group_address IS NULL"),
    )


def downgrade() -> None:
    # Older consumers can resume private turns only. Restore unopened group input
    # to the group queue and preserve all messages, including cancellations.
    op.execute("""
        UPDATE messages SET handled_reason = NULL
        WHERE attention_state = 'unseen' AND handled_reason LIKE 'group_direct:%'
          AND id IN (SELECT latest_message_id FROM attention_tickets
                        WHERE group_address IS NOT NULL AND state IN ('pending', 'claimed'))
    """)
    op.execute("DELETE FROM attention_tickets WHERE group_address IS NOT NULL")
    op.drop_index("uq_attention_tickets_pending_window", table_name="attention_tickets")
    op.create_index(
        "uq_attention_tickets_pending_window", "attention_tickets", ["window_id"],
        unique=True, postgresql_where=sa.text("state = 'pending'"),
    )
    op.drop_column("attention_tickets", "group_address")
    op.drop_column("attention_tickets", "wait_context")
    op.drop_column("attention_cursor", "focus_context")
    op.drop_column("attention_cursor", "wait_context")
    op.drop_column("phone_states", "opportunity")
    op.drop_column("schedule_segments", "attention")
