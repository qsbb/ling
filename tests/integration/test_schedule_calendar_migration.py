"""Legacy single weekdays survive both an upgrade and an empty rollback."""

import asyncio

import pytest

from tests.integration.test_migrations import (
    _current_version,
    _execute,
    _fetch,
    _run_alembic,
    _temporary_database,
)


def test_schedule_rollback_preserves_legacy_rules_and_protects_changes() -> None:
    with _temporary_database() as url:
        _run_alembic("upgrade", url, "0178_followup")
        asyncio.run(_execute(url, """
            INSERT INTO schedule_recurrence_rules
              (id, actor_id, weekday, title, start_local_minute, end_local_minute,
               effective_start_day, effective_end_day, confirmation_source_ref,
               created_at, updated_at)
            VALUES ('weekly', 'a', 0, '例会', 600, 630, '2030-01-01', '2030-12-31', 'c', now(), now())
        """))
        asyncio.run(_execute(url, """
            INSERT INTO schedule_recurrence_exceptions (rule_id, occurrence_day)
            VALUES ('weekly', '2030-01-07')
        """))
        check = """
            SELECT title, weekday, start_local_minute, end_local_minute, occurrence_day::text
            FROM schedule_recurrence_rules JOIN schedule_recurrence_exceptions ON id=rule_id
        """
        for action, revision in [
            ("upgrade", "0179_schedule_rules"),
            ("downgrade", "0178_followup"),
            ("upgrade", "0179_schedule_rules"),
        ]:
            _run_alembic(action, url, revision)
            assert asyncio.run(_fetch(url, check)) == [("例会", 0, 600, 630, "2030-01-07")]
        asyncio.run(_execute(url, """
            INSERT INTO schedule_calendar_changes
              (actor_id, request_key, request_hash, subject_id, schedule_id, revision, action,
               payload, effective_at)
            VALUES ('a', 'r', 'h', 's', 'school', 1, 'save', '{"title":"秋季课表"}', now())
        """))
        with pytest.raises(RuntimeError, match="完整数据库备份"):
            _run_alembic("downgrade", url, "0178_followup")
        assert _current_version(url) == "0179_schedule_rules"
        assert asyncio.run(_fetch(url, """
            SELECT payload->>'title' FROM schedule_calendar_changes
        """)) == [("秋季课表",)]


def test_rollback_keeps_independent_same_start_records() -> None:
    with _temporary_database() as url:
        _run_alembic("upgrade", url, "0179_schedule_rules")
        asyncio.run(_execute(url, """
            INSERT INTO day_plans
              (id,actor_id,plan_day,timezone,window_start_at,window_end_at,created_at,updated_at)
            VALUES ('p','a','2030-01-01','UTC','2030-01-01','2030-01-02',now(),now())
        """))
        asyncio.run(_execute(url, """
            INSERT INTO schedule_segments
              (id,plan_id,actor_id,layer,kind,title,start_at,end_at,is_leaf,anchor_kind,
               anchor_source_key,source_event_ids,created_at,updated_at)
            SELECT id,'p','a','block','commitment','约定','2030-01-01 10:00:00'::timestamptz,
                   '2030-01-01 11:00:00'::timestamptz,false,'commitment',
                   'commitment:' || id,json_build_array('commitment:' || id),now(),now()
            FROM unnest(ARRAY['one','two']) AS id
        """))
        with pytest.raises(RuntimeError, match="多项独立约定"):
            _run_alembic("downgrade", url, "0178_followup")
        assert _current_version(url) == "0179_schedule_rules"
        assert asyncio.run(_fetch(url, "SELECT count(*) FROM schedule_segments")) == [(2,)]
