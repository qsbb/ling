"""Track private relationship sources of a follow-up, independently of its draft."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0178_followup"
down_revision = "0177_trial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("intents", sa.Column("followup_sources", ARRAY(sa.Text()), nullable=True))
    # A legacy inference may quote a now unavailable relationship. Preserve
    # the original message, permission, deadlines and deduplication. Forget
    # only the unverified wording of wishes still eligible for consideration.
    op.execute("""
        WITH pending AS (
            SELECT o.id, i.id AS intent_id
            FROM proactive_opportunities o
            JOIN intents i ON i.actor_id=o.actor_id AND o.source_event_id='intent:' || i.id
            LEFT JOIN proactive_draft_bindings b ON b.opportunity_id=o.id
            WHERE i.kind='reach_out' AND i.source_kind='message'
              AND o.reason_code='intent_due' AND o.kind='reach_out'
              AND o.state IN ('candidate','bound_candidate','drafting')
              AND o.delivery_operation_id IS NULL AND o.delivery_state IS NULL AND o.sent_at IS NULL
              AND NOT EXISTS (SELECT 1 FROM operations WHERE id=o.id)
              AND NOT EXISTS (SELECT 1 FROM idempotency_keys WHERE scope='proactive_dispatch' AND key=o.id)
              AND (b.state IS NULL OR b.state IN ('preparing','ready','cancelled')
                   OR (b.state='generating' AND b.snapshot->>'choosing'='true'))
        ), cleared AS (
            DELETE FROM proactive_draft_bindings WHERE opportunity_id IN (SELECT id FROM pending)
        ), reset AS (
            UPDATE proactive_opportunities SET state='candidate', reason='', draft_text=NULL, output_modality='text'
            WHERE id IN (SELECT id FROM pending)
        )
        UPDATE intents SET goal='', rationale=NULL
        WHERE kind='reach_out' AND source_kind='message'
          AND ((state='open' AND NOT EXISTS (
              SELECT 1 FROM proactive_opportunities o
              WHERE o.actor_id=intents.actor_id AND o.source_event_id='intent:' || intents.id
          )) OR id IN (SELECT intent_id FROM pending))
    """)


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("""
        SELECT EXISTS (
            SELECT 1 FROM intents i
            WHERE i.kind='reach_out' AND i.source_kind='message'
              AND i.followup_sources IS DISTINCT FROM ARRAY[]::text[]
              AND (i.state='open' OR EXISTS (
                  SELECT 1 FROM proactive_opportunities o
                  WHERE o.actor_id=i.actor_id AND o.source_event_id='intent:' || i.id
                    AND o.state IN ('candidate','bound_candidate','drafting','dispatching','uncertain')
              ))
        )
    """)):
        raise RuntimeError("仍有依赖原消息或关系资料的待处理联系。请先保留并核对其来源和回执。")
    op.drop_column("intents", "followup_sources")
