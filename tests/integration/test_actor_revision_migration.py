"""Upgrade nonempty and ambiguous legacy timelines using a disposable PostgreSQL database."""

import asyncio

import pytest
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ling.contracts.v1 import Origin
from ling.kernel.turn import ActorSequencer
from tests.integration.test_migrations import _execute, _fetch, _run_alembic, _temporary_database

OLD = "0166_console_retention"
NEW = "0167_actor_revisions"


async def _append(url):
    engine = create_async_engine(url)
    try:
        async with async_sessionmaker(engine).begin() as session:
            writer = ActorSequencer(session, actor_id="a", persona_id="updated")
            event = await writer.commit_event(
                type="turn.completed", payload={"turn_id": "after"}, origin=Origin.model_inference,
                expected_revision=4,
            )
            assert event.revision == 5
            return event.id
    finally:
        await engine.dispose()


def test_duplicate_history_keeps_references_and_rolls_back_without_losing_new_writes():
    with _temporary_database() as url:
        def read(sql):
            return asyncio.run(_fetch(url, sql))

        def execute(sql):
            asyncio.run(_execute(url, sql))

        _run_alembic("upgrade", url, OLD)
        execute("""
            INSERT INTO actor_states(actor_id, persona_id, revision)
            VALUES ('a', 'before', 3), ('b', 'p', 9), ('c', 'p', 0)
        """)
        # a2/a3 have equal times. The original IDs break ties without pretending
        # to resolve what committed first. The JSON revision is a persona revision.
        execute("""
            INSERT INTO actor_events (
                id, actor_id, persona_id, type, origin, visibility, occurred_at, observed_at,
                causation_id, correlation_id, revision, payload
            )
            SELECT id, left(id, 1), 'p', 'persona.updated', 'user_statement',
                   'subject_private', now(), now(), 'source-' || id, 'correlation-' || id,
                   rev, json_build_object('revision', 31, 'ref', id)
            FROM (VALUES ('a1',1),('a3',2),('a2',2),('a4',3),
                         ('b1',2),('b2',2),('b3',7),('c1',1),('d1',1)) AS old(id, rev)
        """)
        execute("CREATE TABLE old_links (event_id varchar(64) REFERENCES actor_events(id))")
        execute("INSERT INTO old_links SELECT id FROM actor_events")
        facts = """
            SELECT e.id, actor_id, persona_id, type, origin, visibility, occurred_at, observed_at,
                   causation_id, correlation_id, payload::text
            FROM actor_events e JOIN old_links l ON l.event_id=e.id ORDER BY e.id
        """
        heads = "SELECT actor_id, revision, persona_id FROM actor_states ORDER BY actor_id"
        revisions = "SELECT id, revision FROM actor_events ORDER BY id"
        before = read(facts), read(heads), read(revisions)
        assert len(before[0]) == 9
        mapping = """
            SELECT id, original_revision, revision FROM actor_events
            WHERE original_revision IS NOT NULL ORDER BY id
        """
        expected = [("a2", 2, 2), ("a3", 2, 3), ("a4", 3, 4), ("b1", 2, 2), ("b2", 2, 3)]
        _run_alembic("upgrade", url, NEW)
        assert read(mapping) == expected
        assert read(facts) == before[0]
        assert read(heads) == [("a", 4, "before"), ("b", 9, "p"), ("c", 1, "p"), ("d", 1, "p")]
        assert read("SELECT count(*) FROM actor_events") == [(9,)]
        assert read("SELECT count(*) FROM actor_events GROUP BY actor_id,revision HAVING count(*)>1") == []
        with pytest.raises(IntegrityError, match="uq_actor_event_revision"):
            execute("""
                INSERT INTO actor_events (
                    id, actor_id, persona_id, type, origin, visibility, occurred_at, observed_at, revision, payload
                )
                SELECT 'collision', actor_id, persona_id, type, origin, visibility, occurred_at, observed_at,
                       revision, payload FROM actor_events WHERE id = 'a1'
            """)
        _run_alembic("downgrade", url, OLD)
        assert (read(facts), read(heads), read(revisions)) == before

        _run_alembic("upgrade", url, NEW)
        assert read(mapping) == expected
        new_id = asyncio.run(_append(url))
        _run_alembic("downgrade", url, OLD)
        assert read(facts) == before[0]
        assert read(heads) == [("a", 5, "before"), ("b", 9, "p"), ("c", 0, "p")]
        assert read(revisions) == sorted([*before[2], (new_id, 5)])
        _run_alembic("upgrade", url, NEW)
        assert read(mapping) == expected and read(facts) == before[0]
        assert read(heads)[0] == ("a", 5, "before")
        assert read("SELECT count(*) FROM actor_events") == [(10,)]



def test_integer_overflow_aborts_upgrade_without_partial_repair():
    with _temporary_database() as url:
        _run_alembic("upgrade", url, OLD)
        asyncio.run(_execute(url, """
            INSERT INTO actor_events (
                id, actor_id, persona_id, type, origin, visibility, occurred_at, observed_at, revision, payload
            )
            SELECT id, 'actor', 'p', 'persona.updated', 'user_statement', 'subject_private',
                   now(), now(), 2147483647, '{}'::json FROM (VALUES ('one'), ('two')) AS old(id)
        """))
        with pytest.raises(DBAPIError, match="out of range"):
            _run_alembic("upgrade", url, NEW)
        assert asyncio.run(_fetch(url, "SELECT version_num FROM alembic_version")) == [(OLD,)]
        assert asyncio.run(_fetch(url, "SELECT id, revision FROM actor_events ORDER BY id")) == [
            ("one", 2147483647), ("two", 2147483647),
        ]
        assert not asyncio.run(_fetch(url, """
            SELECT column_name FROM information_schema.columns
            WHERE table_name IN ('actor_events', 'actor_states')
              AND column_name IN ('original_revision', 'repaired_revision')
        """))
