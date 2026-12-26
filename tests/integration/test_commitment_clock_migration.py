"""Only active reminders get a clock. Unknown durations retain the original meaning."""
import asyncio

import pytest

from tests.integration.test_migrations import (
    _current_version,
    _execute,
    _fetch,
    _run_alembic,
    _temporary_database,
)


def test_live_reminders_survive_roundtrip_and_no_explicit_times_are_lost() -> None:
    previous = "0180_day_focus"
    revision = "0181_commitment_clock"
    with _temporary_database() as url:
        _run_alembic("upgrade", url, previous)
        asyncio.run(_execute(url, """
            INSERT INTO commitments (id, actor_id, subject_id, text, due_at, timezone, state,
                                     source_event_ids, created_at, updated_at)
            SELECT step, 'a', 's', '约定私密内容', now() + interval '2 minutes', 'Asia/Shanghai',
                   step, '[]', now(), now()
            FROM unnest(ARRAY['active', 'cancelled', 'uncertain', 'delivered', 'missed']) AS step
        """))
        for cycle in range(2):
            _run_alembic("upgrade", url, revision)
            assert asyncio.run(_fetch(url, """
                SELECT c.id, c.reserved_until, o.state, o.available_at=c.due_at, o.subject_id,
                       o.payload->>'commitment_id', o.payload->>'event_id'=o.id,
                       o.payload::text NOT LIKE '%约定私密内容%'
                FROM outbox_events o JOIN commitments c ON o.id=c.reminder_event_id
                WHERE o.topic='commitment.dispatch'
            """)) == [("active", None, "pending", True, "s", "active", True, True)]
            if not cycle:
                _run_alembic("downgrade", url, previous)
                assert asyncio.run(_fetch(url, "SELECT count(*) FROM commitments")) == [(5,)]
                assert not asyncio.run(_fetch(url, "SELECT id FROM outbox_events WHERE topic='commitment.dispatch'"))
        asyncio.run(_execute(url, "UPDATE commitments SET reserved_until=due_at WHERE state='active'"))
        with pytest.raises(RuntimeError, match="时点提醒"):
            _run_alembic("downgrade", url, previous)
        assert _current_version(url) == revision
