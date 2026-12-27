"""The previous reader cannot resume imports as a scan of unrelated chat messages."""

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.integration.test_memory_gist_migrations import EPISODES, seed
from tests.integration.test_migrations import (
    _current_version,
    _execute,
    _fetch,
    _run_alembic,
    _temporary_database,
)

pytestmark = pytest.mark.w0_web

OLD = "0181_commitment_clock"
GISTS = "0182_archive_gists"
ALIASES = "0183_import_aliases"


def test_upgrade_keeps_local_gists_and_rollback_preserves_import_grants_and_dependencies() -> None:
    with _temporary_database() as url:
        _run_alembic("upgrade", url, EPISODES)
        seed(url)
        _run_alembic("upgrade", url, ALIASES)
        query = """SELECT g.gist, g.edited, b.message_ids FROM memory_gists g
                   JOIN memory_gist_batches b ON b.id = g.batch_id"""
        original = [("一起挑了几张雨后的街景。", True, ["m"])]
        assert asyncio.run(_fetch(url, query)) == original
        assert asyncio.run(_fetch(url, "SELECT import_ids FROM memory_gist_batches")) == [([],)]
        assert asyncio.run(_fetch(url, "SELECT cues FROM memory_gists")) == [(None,)]
        _run_alembic("downgrade", url, OLD)
        assert asyncio.run(_fetch(url, query)) == original
        _run_alembic("upgrade", url, GISTS)
        asyncio.run(_execute(url, """
            INSERT INTO memory_gist_sweeps (subject_id, run_id, state, through, queued, skipped, step, selection)
            VALUES ('s', 'r', 'paused', now(), 0, 0, 1, '{"scope":"imports","window":"w"}')
        """))
        with pytest.raises(RuntimeError, match="导入"):
            _run_alembic("downgrade", url, OLD)
        assert _current_version(url) == GISTS
        assert asyncio.run(_fetch(url, "SELECT selection->>'scope' FROM memory_gist_sweeps")) == [("imports",)]
        asyncio.run(_execute(url, "UPDATE memory_gist_sweeps SET state = 'cancelled'"))
        asyncio.run(_execute(url, """
            INSERT INTO outbox_events (id, topic, payload, state, attempts, available_at, created_at)
            VALUES ('q', 'memory.gist.refresh', '{"imports":["mem"]}', 'pending', 0, now(), now())
        """))
        with pytest.raises(RuntimeError, match="导入"):
            _run_alembic("downgrade", url, OLD)
        asyncio.run(_execute(url, "UPDATE outbox_events SET state = 'processed' WHERE id = 'q'"))
        _run_alembic("downgrade", url, OLD)
        _run_alembic("upgrade", url, GISTS)
        asyncio.run(_execute(url, "UPDATE memory_gist_batches SET import_ids = ARRAY['mem'], kind = 'period'"))
        with pytest.raises(RuntimeError, match="导入"):
            _run_alembic("downgrade", url, OLD)
        assert asyncio.run(_fetch(url, "SELECT import_ids FROM memory_gist_batches")) == [(["mem"],)]


async def _commit_during_rollback(url: str) -> None:
    engine = create_async_engine(url)
    rollback = None
    try:
        async with engine.begin() as writer:
            await writer.execute(text("INSERT INTO memory_import_aliases VALUES ('companion', 'living')"))
            rollback = asyncio.create_task(asyncio.to_thread(_run_alembic, "downgrade", url, GISTS))
            async with asyncio.timeout(20):
                while not await writer.scalar(text("""
                    SELECT EXISTS (
                        SELECT 1 FROM pg_locks WHERE relation = 'memory_import_aliases'::regclass
                        AND NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid))
                    )
                """)):
                    assert not rollback.done()
                    await asyncio.sleep(0.02)
        with pytest.raises(RuntimeError, match="同源"):
            await rollback
    finally:
        if rollback is not None:
            await asyncio.gather(rollback, return_exceptions=True)
        await engine.dispose()


def test_commit_during_downgrade_preserves_cross_plugin_forget_identity() -> None:
    with _temporary_database() as url:
        _run_alembic("upgrade", url, ALIASES)
        asyncio.run(_commit_during_rollback(url))
        assert _current_version(url) == ALIASES
        assert asyncio.run(_fetch(url, "SELECT * FROM memory_import_aliases")) == [("companion", "living")]
