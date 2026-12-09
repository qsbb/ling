"""Record one handoff per intent and leave completion to its owner."""

import sqlalchemy as sa
from alembic import op

revision = "0121_intent_handoffs"
down_revision = "0120_platform_window_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("intents", sa.Column("handoff_ref", sa.String(160)))
    for table in ("activities", "deferred_replies", "desktop_tasks"):
        op.add_column(table, sa.Column("intent_id", sa.String(64)))
        op.create_unique_constraint(f"uq_{table}_intent_id", table, ["intent_id"])
    op.create_table(
        "actor_intent_notes",
        sa.Column("intent_id", sa.String(64), primary_key=True),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("source_ref", sa.String(128), nullable=False),
        sa.Column("window_id", sa.String(64)),
        sa.Column("subject_id", sa.String(64)),
        sa.Column("visibility", sa.String(32), nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
    )
    op.create_index("ix_actor_intent_notes_actor_id", "actor_intent_notes", ["actor_id"])

    # Never reopen attempted deliveries. Fence only unsent duplicates of a proven intent.
    op.execute("""
        WITH ranked AS (
            SELECT o.id, o.state, row_number() OVER (
                PARTITION BY o.actor_id, o.source_event_id
                ORDER BY CASE WHEN o.state IN ('candidate','bound_candidate','drafting')
                                   AND o.delivery_operation_id IS NULL AND o.delivery_state IS NULL AND o.sent_at IS NULL THEN 1 ELSE 0 END,
                         o.created_at, o.id
            ) AS n
            FROM proactive_opportunities o JOIN intents i ON i.actor_id=o.actor_id
                 AND o.source_event_id='intent:' || i.id
            WHERE o.reason_code='intent_due'
        ) UPDATE proactive_opportunities o SET state='rejected'
          FROM ranked r WHERE o.id=r.id AND r.n>1 AND r.state IN ('candidate','bound_candidate','drafting')
          AND o.delivery_operation_id IS NULL AND o.delivery_state IS NULL AND o.sent_at IS NULL
    """)


def downgrade() -> None:
    op.drop_table("actor_intent_notes")
    for table in ("desktop_tasks", "deferred_replies", "activities"):
        op.drop_constraint(f"uq_{table}_intent_id", table, type_="unique")
        op.drop_column(table, "intent_id")
    op.drop_column("intents", "handoff_ref")
