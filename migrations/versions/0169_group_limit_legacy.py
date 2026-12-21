"""Preserve the old implicit group limit on existing global revisions only."""

from alembic import op

revision = "0169_group_limit_legacy"
down_revision = "0168_group_advice"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Keep absence distinct from an explicit three for a reversible upgrade.
    # The journal contains no configuration payloads, tokens or other overrides.
    op.execute("""
        CREATE TABLE legacy_group_limit_sources (
            revision_id VARCHAR(64) PRIMARY KEY REFERENCES config_revisions(id) ON DELETE CASCADE,
            dialogue_kind TEXT NOT NULL,
            null_limit BOOLEAN NOT NULL
        )
    """)
    op.execute("""
        INSERT INTO legacy_group_limit_sources (revision_id, dialogue_kind, null_limit)
        SELECT id, COALESCE(jsonb_typeof(payload::jsonb->'dialogue'), 'absent'),
               (payload::jsonb #> '{dialogue,group_turn_budget}') IS NOT NULL
        FROM config_revisions
        WHERE jsonb_typeof(payload::jsonb) = 'object'
          AND COALESCE(jsonb_typeof(payload::jsonb->'dialogue'), 'absent') IN ('absent', 'null', 'object')
          AND payload::jsonb #>> '{dialogue,group_turn_budget}' IS NULL
    """)
    op.execute("""
        UPDATE config_revisions AS c
        SET payload = jsonb_set(c.payload::jsonb, '{dialogue}',
            CASE WHEN s.dialogue_kind = 'object' THEN c.payload::jsonb->'dialogue' ELSE '{}'::jsonb END
            || jsonb_build_object('group_turn_budget', 3))::json
        FROM legacy_group_limit_sources AS s WHERE s.revision_id = c.id
    """)


def downgrade() -> None:
    # Restore only untouched legacy values. Keep later edits, even on a draft.
    op.execute("""
        UPDATE config_revisions AS c SET payload = (CASE
            WHEN s.null_limit THEN jsonb_set(c.payload::jsonb, '{dialogue,group_turn_budget}', 'null'::jsonb)
            WHEN s.dialogue_kind = 'object' OR (c.payload::jsonb->'dialogue') - 'group_turn_budget' <> '{}'::jsonb
                THEN c.payload::jsonb #- '{dialogue,group_turn_budget}'
            WHEN s.dialogue_kind = 'null' THEN jsonb_set(c.payload::jsonb, '{dialogue}', 'null'::jsonb)
            ELSE c.payload::jsonb - 'dialogue'
        END)::json
        FROM legacy_group_limit_sources AS s WHERE s.revision_id = c.id
          AND c.payload::jsonb #> '{dialogue,group_turn_budget}' = '3'::jsonb
    """)
    op.drop_table("legacy_group_limit_sources")
