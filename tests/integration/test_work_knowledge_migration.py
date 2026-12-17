"""An existing visibility choice never supplies a new background use grant."""

import asyncio

import pytest

from tests.integration.test_migrations import (
    _current_version,
    _execute,
    _fetch,
    _run_alembic,
    _temporary_database,
)

BEFORE = "0151_gist_plan_time"
AFTER = "0152_work_knowledge"


def test_migrate_preserves_private_use_and_requires_explicit_confirmation():
    with _temporary_database() as url:
        _run_alembic("upgrade", url, BEFORE)
        asyncio.run(
            _execute(
                url,
                """INSERT INTO knowledge_items
                (id, topic, claim, owner_subject_id, visibility, source_kind,
                 observed_at, confidence, created_at, updated_at)
                SELECT k, '港口', claim, owner, scope, kind, now(), 0.5, now(), now()
                FROM (VALUES ('a','日出','reader','public','user_statement'),
                    ('b','晚霞','reader','subject_private','user_statement'),
                    ('c','月相',NULL,'public','verified_source')) AS i(k,claim,owner,scope,kind)""",
            )
        )
        query = "SELECT id, claim, visibility, owner_subject_id, updated_at FROM knowledge_items ORDER BY id"
        rows = asyncio.run(_fetch(url, query))
        assert len(rows) == 3
        for _ in range(2):
            _run_alembic("upgrade", url, AFTER)
            assert asyncio.run(_fetch(url, query)) == rows
            assert (
                asyncio.run(_fetch(url, "SELECT work_granted_at FROM knowledge_items"))
                == [(None,)] * 3
            )
            _run_alembic("downgrade", url, BEFORE)
            assert _current_version(url) == BEFORE
            assert asyncio.run(_fetch(url, query)) == rows
        _run_alembic("upgrade", url, AFTER)
        asyncio.run(_execute(url, "UPDATE knowledge_items SET work_granted_at=now() WHERE id='a'"))
        with pytest.raises(RuntimeError, match="仍有个人资料"):
            _run_alembic("downgrade", url, BEFORE)
        assert _current_version(url) == AFTER
        assert asyncio.run(
            _fetch(url, "SELECT id FROM knowledge_items WHERE work_granted_at IS NOT NULL")
        ) == [("a",)]
