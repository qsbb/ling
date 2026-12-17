"""Keep superseded content separate from the latest visibility choice."""

import sqlalchemy as sa
from alembic import op

revision = "0154_gist_visibility"
down_revision = "0153_work_probes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "memory_gist_decisions",
        sa.Column("superseded_through", sa.Integer(), server_default="0", nullable=False),
    )
    # Early versions only kept the user's correction or mute on the item.
    # Keep the references to this item, never every message in its batch.
    op.execute("""
        INSERT INTO memory_gist_decisions
            (event_id, batch_id, subject_id, window_id, through, action, sources, changed_at)
        SELECT g.id, b.id, b.subject_id, b.window_id, b.version - 1,
               CASE WHEN g.muted THEN 'mute' ELSE 'correct' END,
               ARRAY(
                   SELECT mid FROM unnest(b.message_ids) AS src(mid)
                   WHERE jsonb_path_query_array(g.evidence, '$.gist[*][*]') ? mid
                      OR (g.evidence->'title') ? mid OR (g.evidence->'detail') ? mid
                      OR g.evidence #>> '{time_window,source}' = mid
                      OR g.evidence #>> '{time_window,request}' = mid
               ), g.updated_at
        FROM memory_gists g JOIN memory_gist_batches b ON b.id = g.batch_id
        WHERE b.kind IN ('live', 'history') AND b.version > 1 AND (g.edited OR g.muted)
        ON CONFLICT (event_id) DO NOTHING
    """)
    # The exact edit revision is unavailable for a legacy mute after an edit.
    # Prefer withholding older text to restoring the wrong interpretation.
    op.execute("""
        UPDATE memory_gist_decisions d SET superseded_through = d.through
        WHERE d.action IN ('correct', 'split', 'remove', 'retire')
           OR (d.action = 'mute' AND EXISTS (
               SELECT 1 FROM memory_gists g
               WHERE g.id = d.event_id AND g.batch_id = d.batch_id AND g.edited
           ))
    """)


def downgrade() -> None:
    db = op.get_bind()
    db.execute(sa.text("LOCK TABLE memory_gist_decisions IN ACCESS EXCLUSIVE MODE"))
    if db.scalar(sa.text("""
        SELECT EXISTS (SELECT 1 FROM memory_gist_decisions
                       WHERE action = 'resume' OR (action = 'mute' AND superseded_through > 0))
    """)):
        raise RuntimeError("旧架构无法同时保留经历纠正和提及许可，请使用兼容版本回退")
    op.drop_column("memory_gist_decisions", "superseded_through")
