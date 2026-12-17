"""Historical descriptions cannot be signed retroactively."""

import asyncio

import pytest

from tests.integration.test_migrations import (
    _current_version,
    _execute,
    _fetch,
    _run_alembic,
    _temporary_database,
)

BEFORE = "0149_gist_decisions"
AFTER = "0150_video_receipts"


def test_receipt_upgrade_preserves_history_and_downgrades_before_use():
    with _temporary_database() as url:
        _run_alembic("upgrade", url, BEFORE)
        asyncio.run(
            _execute(
                url,
                """INSERT INTO media_read_jobs
                (call_id, actor_id, window_id, evidence_id, request_key, tool_version, state, result_ref)
                VALUES ('old', 'role', 'private', 'clip', 'once', 'v1', 'succeeded', 'clip')""",
            )
        )
        for _ in range(2):
            _run_alembic("upgrade", url, AFTER)
            assert asyncio.run(
                _fetch(url, "SELECT result_ref, result_digest FROM media_read_jobs")
            ) == [("clip", None)]
            _run_alembic("downgrade", url, BEFORE)
            assert _current_version(url) == BEFORE
        _run_alembic("upgrade", url, AFTER)
        for fields in (
            "call_id='wvideo_sample', state='pending', result_ref=NULL",
            "state='succeeded', result_ref='clip', result_digest=repeat('a',64)",
        ):
            asyncio.run(_execute(url, "UPDATE media_read_jobs SET " + fields))
            with pytest.raises(RuntimeError, match="仍有视频核验依据"):
                _run_alembic("downgrade", url, BEFORE)
            assert _current_version(url) == AFTER
        assert asyncio.run(_fetch(url, "SELECT result_digest FROM media_read_jobs")) == [
            ("a" * 64,)
        ]
