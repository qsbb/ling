"""An older reader must represent every protected state before it can take over."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.integration.test_migrations import (
    _current_version,
    _execute,
    _fetch,
    _run_alembic,
    _temporary_database,
)

pytestmark = pytest.mark.w0_web

INITIAL = "0146_work"
EPISODES = "0147_memory_gists"
LIFECYCLE = "0148_memory_lifecycle"
DECISIONS = "0149_gist_decisions"

WINDOW = """
    INSERT INTO windows
      (id, actor_id, persona_id, subject_id, title, channel, visibility, archived,
       message_count, created_at, updated_at, origin_status)
    VALUES ('w', 'actor', 'p', 's', '相片', 'web', 'subject_private', false,
            1, now(), now(), 'not_applicable')
"""
BATCH = """
    INSERT INTO memory_gist_batches
      (id, subject_id, window_id, actor_id, visibility, persona_id, channel,
       access_revision, message_ids, fingerprints, version, processed, sealed,
       last_sequence, last_at, valid_until, created_at, updated_at)
    VALUES ('b', 's', 'w', 'actor', 'subject_private', 'p', 'web',
            0, ARRAY['m'], '{}', 2, 2, true, 1, now(), now()+interval '1 day', now(), now())
"""
EVENT = """
    INSERT INTO memory_gists
      (id, batch_id, title, gist, evidence, mentioned_at, edited, muted, created_at, updated_at)
    VALUES ('e', 'b', '挑照片', '一起挑了几张雨后的街景。',
            '{"title":["m"],"gist":[["m"]],"detail":[]}', now(), true, false, now(), now())
"""
CHOICE = """
    INSERT INTO memory_gist_decisions
      (event_id, batch_id, subject_id, window_id, through, action, sources, changed_at)
    VALUES ('e', 'b', 's', 'w', 1, 'remove', ARRAY['m'], now())
"""


def seed(url: str) -> None:
    for statement in (WINDOW, BATCH, EVENT):
        asyncio.run(_execute(url, statement))


def test_old_episode_survives_upgrade_and_compatible_downgrade() -> None:
    with _temporary_database() as url:
        _run_alembic("upgrade", url, DECISIONS)
        _run_alembic("downgrade", url, INITIAL)
        assert _current_version(url) == INITIAL
        _run_alembic("upgrade", url, EPISODES)
        seed(url)
        query = "SELECT e.gist, e.edited, b.version, b.message_ids FROM memory_gists e JOIN memory_gist_batches b ON b.id = e.batch_id"
        original = asyncio.run(_fetch(url, query))
        assert original == [("一起挑了几张雨后的街景。", True, 2, ["m"])]
        _run_alembic("upgrade", url, LIFECYCLE)
        assert asyncio.run(_fetch(url, "SELECT kind, basis FROM memory_gist_batches")) == [("live", None)]
        _run_alembic("downgrade", url, EPISODES)
        assert asyncio.run(_fetch(url, query)) == original
        with pytest.raises(RuntimeError, match="经历"):
            _run_alembic("downgrade", url, INITIAL)
        assert _current_version(url) == EPISODES
        assert asyncio.run(_fetch(url, query)) == original


def test_cannot_strip_proof_or_restore_replaced_episodes() -> None:
    with _temporary_database() as url:
        _run_alembic("upgrade", url, LIFECYCLE)
        seed(url)
        for change in (
            """kind = 'live', basis = '{"binding":{"origin":"known"}}'""",
            """kind = 'period', basis = '{"folded":["other"]}'""",
            "kind = 'history', basis = NULL",
            "kind = 'confirmed', message_ids = '{}'",
        ):
            asyncio.run(_execute(url, "UPDATE memory_gist_batches SET " + change))
            sql = "SELECT b.kind, b.basis, e.gist FROM memory_gist_batches b JOIN memory_gists e ON e.batch_id = b.id"
            protected = asyncio.run(_fetch(url, sql))
            assert len(protected) == 1
            with pytest.raises(RuntimeError, match="经历"):
                _run_alembic("downgrade", url, EPISODES)
            assert _current_version(url) == LIFECYCLE
            assert asyncio.run(_fetch(url, sql)) == protected


def test_paused_scan_must_not_be_lost() -> None:
    with _temporary_database() as url:
        _run_alembic("upgrade", url, LIFECYCLE)
        asyncio.run(_execute(url, """
            INSERT INTO memory_gist_sweeps (subject_id, run_id, state, through, queued, skipped, step)
            VALUES ('s', 'r', 'paused', now(), 3, 0, 1)
        """))
        with pytest.raises(RuntimeError, match="经历"):
            _run_alembic("downgrade", url, EPISODES)
        assert asyncio.run(_fetch(url, "SELECT state, queued FROM memory_gist_sweeps")) == [("paused", 3)]
        asyncio.run(_execute(url, "UPDATE memory_gist_sweeps SET state = 'cancelled'"))
        _run_alembic("downgrade", url, EPISODES)
        assert _current_version(url) == EPISODES


async def commit_while_waiting(url: str) -> None:
    engine = create_async_engine(url)
    rollback = None
    try:
        async with engine.begin() as writer:
            await writer.execute(text(CHOICE))
            rollback = asyncio.create_task(asyncio.to_thread(_run_alembic, "downgrade", url, LIFECYCLE))
            # Commit only after the second connection has actually hit this transaction's lock.
            async with asyncio.timeout(20):
                while not await writer.scalar(text("""
                    SELECT EXISTS (
                        SELECT 1 FROM pg_locks WHERE relation = 'memory_gist_decisions'::regclass
                          AND NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid))
                    )
                """)):
                    assert not rollback.done()
                    await asyncio.sleep(0.02)
        with pytest.raises(RuntimeError, match="memory decisions"):
            await rollback
    finally:
        if rollback is not None:
            await asyncio.gather(rollback, return_exceptions=True)
        await engine.dispose()


def test_user_commit_while_downgrading_keeps_the_decision() -> None:
    with _temporary_database() as url:
        _run_alembic("upgrade", url, DECISIONS)
        asyncio.run(commit_while_waiting(url))
        assert _current_version(url) == DECISIONS
        assert asyncio.run(_fetch(url, "SELECT event_id, action, sources FROM memory_gist_decisions")) == [
            ("e", "remove", ["m"]),
        ]


def test_migrated_corrections_keep_item_scope_and_cannot_lose_visibility() -> None:
    before, after = "0153_work_probes", "0154_gist_visibility"
    with _temporary_database() as url:
        _run_alembic("upgrade", url, EPISODES)
        seed(url)
        asyncio.run(_execute(url, "UPDATE memory_gist_batches SET message_ids = ARRAY['other','m']"))
        asyncio.run(_execute(url, """
            INSERT INTO memory_gists
                (id, batch_id, title, gist, evidence, mentioned_at, edited, muted, created_at, updated_at)
            VALUES ('quiet', 'b', '老街', '也提到老街。', '{"gist":[["other"]]}', now(), false, true, now(), now()),
                   ('plain', 'b', '桥上', '也看了桥。', '{"gist":[["m"]]}', now(), false, false, now(), now())
        """))
        _run_alembic("upgrade", url, after)
        sql = "SELECT event_id, action, through, superseded_through, sources FROM memory_gist_decisions ORDER BY event_id"
        choices = asyncio.run(_fetch(url, sql))
        assert choices == [("e", "correct", 1, 1, ["m"]), ("quiet", "mute", 1, 0, ["other"])]
        _run_alembic("downgrade", url, before)
        _run_alembic("upgrade", url, after)
        assert asyncio.run(_fetch(url, sql)) == choices
        asyncio.run(_execute(url, "UPDATE memory_gist_decisions SET action = 'mute', through = 2 WHERE event_id = 'e'"))
        with pytest.raises(RuntimeError, match="纠正和提及许可"):
            _run_alembic("downgrade", url, before)
        assert _current_version(url) == after
        assert asyncio.run(_fetch(url, sql))[0] == ("e", "mute", 2, 1, ["m"])
        asyncio.run(_execute(url, "UPDATE memory_gist_decisions SET action = 'resume' WHERE event_id = 'e'"))
        with pytest.raises(RuntimeError, match="纠正和提及许可"):
            _run_alembic("downgrade", url, before)
        assert asyncio.run(_fetch(url, sql))[0] == ("e", "resume", 2, 1, ["m"])
