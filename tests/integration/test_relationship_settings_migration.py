"""Upgrade a real legacy note and refuse destructive downgrade until it is exported."""

import asyncio

import pytest
from sqlalchemy.exc import DBAPIError

from tests.integration.test_migrations import _execute, _fetch, _run_alembic, _temporary_database


def test_old_perspective_survives_upgrade_and_downgrade_cannot_restore_retired_use():
    with _temporary_database() as url:
        def execute(sql):
            asyncio.run(_execute(url, sql))

        def fetch(sql):
            return asyncio.run(_fetch(url, sql))

        before, after = "0170_universal", "0171_relationship_settings"
        _run_alembic("upgrade", url, before)
        execute("""INSERT INTO subjects
            (id, display_name, display_name_manual, proof_level, trust_level, created_at, updated_at)
            VALUES ('p', '画友', true, 'password', 'known', now(), now())""")
        execute("""INSERT INTO natural_person_profiles (actor_id, subject_id, revision, facts, actor_view)
            VALUES ('a', 'p', 2, '{}', '{"relationship": "旧友", "affinity": 0}')""")
        _run_alembic("upgrade", url, after)
        assert fetch("SELECT revision FROM relationship_settings") == []
        old = "SELECT actor_view FROM natural_person_profiles WHERE subject_id = 'p'"
        assert fetch(old) == [({"relationship": "旧友", "affinity": 0},)]
        execute("""INSERT INTO relationship_settings
            (revision, actor_id, subject_id, relationship, impression, legacy)
            SELECT 'r1', actor_id, subject_id, '画友', '', actor_view FROM natural_person_profiles""")
        execute("UPDATE natural_person_profiles SET actor_view = '{}' WHERE subject_id = 'p'")
        with pytest.raises(DBAPIError, match="Export and clear relationship_settings"):
            _run_alembic("downgrade", url, before)
        assert fetch("SELECT relationship, legacy->>'relationship' FROM relationship_settings") == [("画友", "旧友")]
        execute("DELETE FROM relationship_settings WHERE revision = 'r1'")
        _run_alembic("downgrade", url, before)
        assert fetch(old) == [({},)]
