"""An old note or approval never grants permission to run a study."""

import asyncio

import pytest

from tests.integration.test_migrations import (
    _current_version,
    _execute,
    _fetch,
    _run_alembic,
    _temporary_database,
)

BEFORE = "0174_computer_use"
AFTER = "0176_study"


def test_preserves_notes_and_old_grants_and_protects_completed_studies():
    with _temporary_database() as url:
        _run_alembic("upgrade", url, BEFORE)
        asyncio.run(_execute(url, """
            INSERT INTO users(id, username, password_hash, role, disabled, subject_id, created_at, updated_at)
            VALUES ('u', 'reader', 'test', 'owner', false, 'reader', now(), now())
        """))
        asyncio.run(_execute(url, """
            INSERT INTO private_practices
            (id, actor_id, owner_id, subject_id, state, title, timezone, begins_at, ends_at,
             created_at, granted_at, fingerprint, sources, artifact)
            SELECT k, 'actor', 'u', 'reader', s, '练习', 'UTC', now(), now()+interval '10 minutes',
                   now(), now(), 'fingerprint', '[]', a
            FROM (VALUES ('a', 'scheduled', NULL), ('b', 'verified', '一条已保存的笔记')) AS p(k,s,a)
        """))
        sql = "SELECT id, state, granted_at, fingerprint, artifact FROM private_practices ORDER BY id"
        original = asyncio.run(_fetch(url, sql))
        for _ in range(2):
            _run_alembic("upgrade", url, AFTER)
            assert asyncio.run(_fetch(url, sql)) == original
            assert asyncio.run(_fetch(url, "SELECT study FROM private_practices")) == [(None,)] * 2
            _run_alembic("downgrade", url, BEFORE)
            assert asyncio.run(_fetch(url, sql)) == original
        _run_alembic("upgrade", url, AFTER)
        asyncio.run(_execute(url, """UPDATE private_practices SET study='{"stage":"done"}' WHERE id='b'"""))
        with pytest.raises(RuntimeError, match="仍有自主研习"):
            _run_alembic("downgrade", url, BEFORE)
        assert _current_version(url) == AFTER
        assert asyncio.run(_fetch(url, sql)) == original
