"""Old plans and pending private input continue to work across the device migration."""

import asyncio

import pytest
from sqlalchemy.exc import IntegrityError

from tests.integration.test_migrations import _execute, _fetch, _fresh_db_at, _run_alembic


def test_pending_private_turn_survives_group_migration_and_downgrade():
    old, new = "0198_retire_energy", "0199_device_attention"
    with _fresh_db_at(old) as url:
        def add(uid: str, group: bool = False):
            column, value = (",group_address", ",'at_self'") if group else ("", "")
            asyncio.run(_execute(url, f"""
                INSERT INTO attention_tickets (id, actor_id, window_id, subject_id, message_ids, latest_message_id,
                    envelope, channel, first_at, last_at, due_at, wait_reason, state, created_at, updated_at{column})
                VALUES ('{uid}', 'actor', 'win', 'sender', '[]', 'msg', '{{}}', 'onebot',
                        now(), now(), now(), 'burst', 'pending', now(), now(){value})
            """))

        add("private")
        asyncio.run(_execute(url, """
            UPDATE attention_tickets SET wait_reason='busy', due_at=now()+interval '5 hours',
                   first_at=now()-interval '2 minutes', last_at=now()-interval '1 minute'
        """))
        _run_alembic("upgrade", url, new)
        assert asyncio.run(_fetch(url, "SELECT group_address, wait_context FROM attention_tickets")) == [(None, None)]
        assert asyncio.run(_fetch(url, "SELECT due_at <= now() FROM attention_tickets")) == [(True,)]
        with pytest.raises(IntegrityError):
            add("duplicate")
        add("group1", True)
        add("group2", True)
        for sql in (
            """INSERT INTO windows (id, actor_id, persona_id, subject_id, title, channel, visibility,
                archived, message_count, created_at, updated_at)
                VALUES ('win','actor','p','me','读书群','onebot','group_scope',false,2,now(),now())""",
            """INSERT INTO messages (id, window_id, role, text, sequence, state, origin,
                attempt, attention_state, handled_reason, created_at) VALUES
                ('at','win','user','',1,'completed','user_statement',1,'unseen','group_direct:x:mention',now()),
                ('msg','win','user','一起读吗',2,'completed','user_statement',1,'unseen','group_direct:x',now())""",
            """UPDATE attention_tickets SET message_ids='["at","msg"]' WHERE id='group1'""",
        ):
            asyncio.run(_execute(url, sql))
        _run_alembic("downgrade", url, old)
        assert asyncio.run(_fetch(url, "SELECT id,handled_reason FROM messages ORDER BY sequence")) == [
            ("at", "awaiting_mention_text"), ("msg", None),
        ]
        assert asyncio.run(_fetch(url, "SELECT id, state FROM attention_tickets")) == [("private", "pending")]
        _run_alembic("upgrade", url, new)
        with pytest.raises(IntegrityError):
            add("duplicate")
