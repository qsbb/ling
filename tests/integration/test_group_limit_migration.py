"""Keep implicit global limits through upgrade without copying them down to groups."""

import asyncio

from ling.ports.config import DialoguePolicy
from tests.integration.test_migrations import _execute, _fetch, _run_alembic, _temporary_database


def test_only_legacy_implicit_global_limits_are_materialized():
    assert DialoguePolicy().group_turn_budget == "unlimited"
    old = "0168_group_advice"
    new = "0169_group_limit_legacy"
    with _temporary_database() as url:
        _run_alembic("upgrade", url, old)
        asyncio.run(_execute(url, """
            INSERT INTO config_revisions(id, revision, state, payload, validation_errors, created_at)
            VALUES ('a', 1, 'published', '{}', '[]', now()),
                ('b', 2, 'rolled_back', '{"dialogue":{"group_attention_deferred": false}}', '[]', now()),
                ('c', 3, 'draft', '{"dialogue":{"group_turn_budget": 6}}', '[]', now()),
                ('d', 4, 'draft', '{"dialogue":{"group_turn_budget": 3}}', '[]', now()),
                ('e', 5, 'draft', '{"dialogue":{"group_turn_budget": null}}', '[]', now()),
                ('f', 6, 'draft', '{"dialogue": null}', '[]', now())
        """))
        query = "SELECT payload FROM config_revisions ORDER BY id"
        original = asyncio.run(_fetch(url, query))
        _run_alembic("upgrade", url, new)
        upgraded = [row[0]["dialogue"] for row in asyncio.run(_fetch(url, query))]
        assert [obj["group_turn_budget"] for obj in upgraded] == [3, 3, 6, 3, 3, 3]
        assert upgraded[1]["group_attention_deferred"] is False
        _run_alembic("downgrade", url, old)
        assert asyncio.run(_fetch(url, query)) == original
        _run_alembic("upgrade", url, new)
        asyncio.run(_execute(url, """
            UPDATE config_revisions SET payload = '{"dialogue":{"group_turn_budget": 8}}' WHERE id = 'a'
        """))
        _run_alembic("downgrade", url, old)
        assert asyncio.run(_fetch(url, query))[0] == ({"dialogue": {"group_turn_budget": 8}},)
