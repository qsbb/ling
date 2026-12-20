"""Keep the old revision addressable when two writers shared it."""

import sqlalchemy as sa
from alembic import op

revision = "0167_actor_revisions"
down_revision = "0166_console_retention"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Both writers and the repair take the counter before updating the timeline.
    op.execute("LOCK TABLE actor_states, actor_events IN ACCESS EXCLUSIVE MODE")
    op.add_column("actor_events", sa.Column("original_revision", sa.Integer(), nullable=True))
    op.add_column("actor_states", sa.Column("original_revision", sa.Integer(), nullable=True))
    op.add_column("actor_states", sa.Column("repaired_revision", sa.Integer(), nullable=True))

    # Preserve existing order and gaps. At ties, timestamps and ID give a stable
    # presentation order, not proof of the historical order of commits.
    # new[i] = max(old[i], new[i-1] + 1), computed as i + max(old[j] - j, j<=i).
    op.execute("""
        WITH collisions AS (
            SELECT actor_id FROM actor_events
            GROUP BY actor_id, revision HAVING count(*) > 1
        ), numbered AS (
            SELECT id, actor_id, revision,
                   row_number() OVER (
                       PARTITION BY actor_id ORDER BY revision, occurred_at, observed_at, id
                   ) AS pos,
                   count(*) OVER (PARTITION BY actor_id, revision) AS copies
            FROM actor_events WHERE actor_id IN (SELECT actor_id FROM collisions)
        ), mapped AS (
            SELECT id, copies, pos + max(revision - pos) OVER (
                PARTITION BY actor_id ORDER BY pos ROWS UNBOUNDED PRECEDING
            ) AS assigned
            FROM numbered
        )
        UPDATE actor_events e
        SET original_revision = e.revision, revision = m.assigned
        FROM mapped m
        WHERE e.id = m.id AND (m.copies > 1 OR m.assigned <> e.revision)
    """)
    # Preserve a counter already ahead of its events. A missing counter has
    # original_revision NULL, distinct from a real zero.
    op.execute("""
        INSERT INTO actor_states (
            actor_id, revision, persona_id, last_event_at, repaired_revision
        )
        SELECT DISTINCT ON (actor_id)
            actor_id, revision, persona_id, occurred_at, revision
        FROM actor_events ORDER BY actor_id, revision DESC
        ON CONFLICT (actor_id) DO UPDATE SET
            original_revision = actor_states.revision,
            repaired_revision = excluded.revision,
            revision = excluded.revision
        WHERE actor_states.revision < excluded.revision
    """)
    op.create_unique_constraint("uq_actor_event_revision", "actor_events", ["actor_id", "revision"])


def downgrade() -> None:
    op.execute("LOCK TABLE actor_states, actor_events IN ACCESS EXCLUSIVE MODE")
    op.drop_constraint("uq_actor_event_revision", "actor_events", type_="unique")
    op.execute("""
        UPDATE actor_events SET revision = original_revision WHERE original_revision IS NOT NULL
    """)
    # Never rewind a counter advanced by a subsequent live write.
    op.execute("""
        DELETE FROM actor_states WHERE revision = repaired_revision AND original_revision IS NULL
    """)
    op.execute("""
        UPDATE actor_states SET revision = original_revision
        WHERE revision = repaired_revision AND original_revision IS NOT NULL
    """)
    op.drop_column("actor_states", "repaired_revision")
    op.drop_column("actor_states", "original_revision")
    op.drop_column("actor_events", "original_revision")
