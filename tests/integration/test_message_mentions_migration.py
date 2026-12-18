"""Actual upgrade/downgrade preserves legacy text and NULL provenance."""

import asyncio

from tests.integration.test_migrations import _execute, _fetch, _run_alembic, _temporary_database


def test_platform_mentions_migration_only_adds_nullable_provenance():
    before, after = "0163_original_expression", "0164_message_platform_mentions"
    with _temporary_database() as url:
        _run_alembic("upgrade", url, before)
        asyncio.run(_execute(url, """
            INSERT INTO windows
                (id, actor_id, persona_id, subject_id, title, channel, origin_status, visibility,
                 archived, message_count, created_at, updated_at)
            VALUES ('w', 'actor', 'persona', 'subject', '群', 'onebot', 'unknown', 'group_scope',
                    false, 1, now(), now())
        """))
        asyncio.run(_execute(url, """
            INSERT INTO messages (id, window_id, role, text, sequence, state, origin,
                                  attempt, attention_state, created_at)
            VALUES ('legacy', 'w', 'user', '@10001', 1, 'completed', 'user_statement', 1, 'seen', now())
        """))
        _run_alembic("upgrade", url, after)
        rows = "SELECT text, platform_mentions IS NULL, platform_mentions::text FROM messages"
        assert asyncio.run(_fetch(url, rows)) == [("@10001", True, None)]
        asyncio.run(_execute(url, "UPDATE messages SET platform_mentions = '[]'"))
        assert asyncio.run(_fetch(url, rows)) == [("@10001", False, "[]")]
        _run_alembic("downgrade", url, before)
        assert asyncio.run(_fetch(url, "SELECT text FROM messages")) == [("@10001",)]
        assert not asyncio.run(_fetch(url, """
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'messages' AND column_name = 'platform_mentions'
        """))
