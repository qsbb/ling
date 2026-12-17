"""Rollback must not make an already claimed handoff available a second time."""

from __future__ import annotations

import asyncio

import pytest

from tests.integration.test_migrations import _execute, _fetch, _run_alembic, _temporary_database

pytestmark = pytest.mark.w0_web


def test_downgrade_retains_only_unclaimed_deadlines() -> None:
    before, after = "0154_gist_visibility", "0155_handoff_use"
    with _temporary_database() as url:
        _run_alembic("upgrade", url, before)
        asyncio.run(_execute(url, """
            INSERT INTO handoff_capsules
              (id, subject_id, source_window_id, recent_topic, open_questions,
               visibility, consent_revision, created_at, expires_at)
            SELECT name, 's', 'w', '社团海报', '[]', 'subject_private', 1,
                   now(), now() + interval '1 hour'
            FROM unnest(ARRAY['claimed', 'unused']) AS name
        """))
        _run_alembic("upgrade", url, after)
        query = "SELECT id, expires_at > now(), delivery_until FROM handoff_capsules ORDER BY id"
        assert asyncio.run(_fetch(url, query)) == [("claimed", True, None), ("unused", True, None)]
        asyncio.run(_execute(url, """
            UPDATE handoff_capsules SET delivery_until = expires_at, expires_at = now()
            WHERE id = 'claimed'
        """))
        _run_alembic("downgrade", url, before)
        legacy = "SELECT id, expires_at > now() FROM handoff_capsules ORDER BY id"
        assert asyncio.run(_fetch(url, legacy)) == [("claimed", False), ("unused", True)]
        _run_alembic("upgrade", url, after)
        assert asyncio.run(_fetch(url, query)) == [("claimed", False, None), ("unused", True, None)]
