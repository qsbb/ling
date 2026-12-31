"""Only historical actors keep a value after retirement of the energy meter."""

import asyncio

from tests.integration.test_migrations import _execute, _fetch, _run_alembic, _temporary_database


def test_retire_energy_keeps_history_and_removes_the_default():
    old, new = "0197_motive_proofs", "0198_retire_energy"
    with _temporary_database() as url:
        _run_alembic("upgrade", url, old)
        asyncio.run(_execute(url, """
            INSERT INTO presence_states (actor_id, energy, settled_at, created_at, updated_at)
            VALUES ('a', 0, now(), now(), now()), ('b', 52, now(), now(), now())
        """))
        columns = """
            SELECT is_nullable, column_default FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'presence_states' AND column_name = 'energy'
        """
        previous = asyncio.run(_fetch(url, columns))
        rows = "SELECT actor_id, energy FROM presence_states ORDER BY actor_id"
        _run_alembic("upgrade", url, new)
        assert asyncio.run(_fetch(url, columns)) == [("YES", None)]
        asyncio.run(_execute(url, """
            INSERT INTO presence_states (actor_id, settled_at, created_at, updated_at)
            VALUES ('c', now(), now(), now())
        """))
        assert asyncio.run(_fetch(url, rows)) == [("a", 0), ("b", 52), ("c", None)]
        _run_alembic("downgrade", url, old)
        assert asyncio.run(_fetch(url, columns)) == previous
        assert asyncio.run(_fetch(url, rows)) == [("a", 0), ("b", 52), ("c", 70)]
        _run_alembic("upgrade", url, new)
        assert asyncio.run(_fetch(url, columns)) == [("YES", None)]
        assert asyncio.run(_fetch(url, rows)) == [("a", 0), ("b", 52), ("c", 70)]
