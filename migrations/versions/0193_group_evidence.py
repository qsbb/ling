"""Preserve the group target and the evidence behind learned vocabulary."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0193_group_evidence"
down_revision = "0192_group_arrivals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("relationship_events", sa.Column(
        "target_group_id", sa.String(64), sa.ForeignKey("group_identities.id", ondelete="SET NULL"),
    ))
    op.create_index("ix_relationship_group_review", "relationship_events", ["target_group_id", "kind", "occurred_at"],
                    postgresql_where=sa.text("target_group_id IS NOT NULL"))
    # A pre-upgrade group review has the receiving window in subject_id. Person events,
    # manual routes and reviews with unclear evidence keep the new reference empty.
    op.execute("""
        UPDATE relationship_events e SET target_group_id = g.id
        FROM group_sources s JOIN group_identities g ON g.id = s.group_id
        JOIN windows w ON w.id = s.window_id
        WHERE e.kind IN ('group_view','group_habit','group_reappraisal')
          AND e.actor_id = g.actor_id AND e.subject_id = w.id
          AND e.source_event_ids ->> 3 = 'window:' || w.id
          AND s.evidence = 'native' AND NOT s.excluded AND s.through_sequence IS NULL
          AND s.from_sequence = 0 AND g.ended_at IS NULL
          AND NOT w.origin_manually_bound AND w.actor_id = g.actor_id
          AND w.platform_account_ref = s.receiver AND w.connector_window_ref = s.reference
    """)
    op.add_column("group_jargon", sa.Column("evidence", JSONB(none_as_null=True)))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT EXISTS (SELECT 1 FROM group_jargon WHERE evidence IS NOT NULL)")).scalar():
        raise RuntimeError("群词条已有原件依据，旧版无法复核。请使用备份恢复。")
    op.drop_column("group_jargon", "evidence")
    op.drop_index("ix_relationship_group_review", table_name="relationship_events")
    op.drop_column("relationship_events", "target_group_id")
