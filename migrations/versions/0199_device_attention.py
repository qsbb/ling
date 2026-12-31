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
    # Old "busy" tickets included a clock-based glance delay. Keep only the
    # existing burst-merge window. Claimed work and delivery retries are untouched.
    op.execute("""
        UPDATE attention_tickets SET due_at = LEAST(
            due_at, GREATEST(now(), LEAST(last_at + interval '1 second', first_at + interval '3 seconds'))
        ) WHERE state = 'pending' AND wait_reason = 'busy' AND attempts = 0 AND due_at > now()
    """)
    op.drop_index("uq_attention_tickets_pending_window", table_name="attention_tickets")
    op.create_index(
        "uq_attention_tickets_pending_window", "attention_tickets", ["window_id"],
        unique=True, postgresql_where=sa.text("state = 'pending' AND group_address IS NULL"),
    )


def downgrade() -> None:
    # Older consumers can resume private turns only. Restore unopened group input
    # to the group queue and preserve all messages, including cancellations.
    op.execute("""
        UPDATE messages m SET handled_reason = CASE
            WHEN m.id <> source.latest_message_id THEN 'awaiting_mention_text'
            ELSE NULL END
        FROM (
            SELECT window_id, latest_message_id, json_array_elements_text(message_ids) AS mid
            FROM attention_tickets WHERE group_address IS NOT NULL AND state IN ('pending', 'claimed')
        ) source
        WHERE m.id = source.mid AND m.window_id = source.window_id AND m.attention_state = 'unseen'
          AND m.turn_id IS NULL AND starts_with(m.handled_reason, 'group_direct:')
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
