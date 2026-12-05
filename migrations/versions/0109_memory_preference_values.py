"""Allow distinct grounded preference values from one turn without duplicating retries."""

import sqlalchemy as sa
from alembic import op

revision = "0109_memory_preference_values"
down_revision = "0108_next_life"
branch_labels = None
depends_on = None

# Use the same reflected form as MemoryRow metadata so alembic check can
# compare the generated index expression without suppressing any difference.
_KEY = sa.text(
    "(\nCASE\n"
    "    WHEN slot::text = ANY (ARRAY['likes'::text, 'dislikes'::text]) "
    "THEN COALESCE(TRIM(BOTH FROM value), ''::text)\n"
    "    ELSE ''::text\n"
    "END)"
)


def upgrade() -> None:
    # The old key is stricter than this key. No rewrite, backfill or row
    # deletion is needed; build the replacement before dropping the old rule.
    op.create_index(
        "uq_memories_turn_slot_phase_value", "memories",
        ["turn_id", "slot", "fact_phase", _KEY], unique=True,
    )
    op.drop_constraint("uq_memories_turn_slot_phase", "memories", type_="unique")


def downgrade() -> None:
    # Do not silently drop already-recorded sibling preferences. The old key
    # cannot represent them. Keep the expanded schema or restore a pre-upgrade
    # backup when rolling back the old application and worker together.
    duplicates = op.get_bind().execute(sa.text("""
        SELECT EXISTS (
            SELECT 1 FROM memories
             WHERE turn_id IS NOT NULL AND slot IN ('likes', 'dislikes')
             GROUP BY turn_id, slot, fact_phase HAVING count(*) > 1
        )
    """)).scalar_one()
    if duplicates:
        raise RuntimeError("Cannot downgrade: distinct preference values exist in a single turn")
    op.create_unique_constraint(
        "uq_memories_turn_slot_phase", "memories", ["turn_id", "slot", "fact_phase"]
    )
    op.drop_index("uq_memories_turn_slot_phase_value", table_name="memories")
