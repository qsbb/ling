"""Existing days need no invented narrative. Rollback must not discard a new one."""
import asyncio

import pytest

from tests.integration.test_migrations import (
    _current_version,
    _execute,
    _fetch,
    _run_alembic,
    _temporary_database,
)


def test_daily_focus_is_nullable_and_cannot_disappear_in_an_unattended_downgrade() -> None:
    with _temporary_database() as url:
        _run_alembic("upgrade", url, "0179_schedule_rules")
        asyncio.run(_execute(url, """
            INSERT INTO day_plans
              (id,actor_id,plan_day,timezone,window_start_at,window_end_at,created_at,updated_at)
            VALUES ('p','a','2030-01-01','UTC','2030-01-01','2030-01-02',now(),now())
        """))
        _run_alembic("upgrade", url, "0180_day_focus")
        assert asyncio.run(_fetch(url, "SELECT outline FROM day_plans")) == [(None,)]
        _run_alembic("downgrade", url, "0179_schedule_rules")
        _run_alembic("upgrade", url, "0180_day_focus")
        asyncio.run(_execute(url, """UPDATE day_plans SET outline='{"focus":"下午留空"}'"""))
        with pytest.raises(RuntimeError, match="当日取舍"):
            _run_alembic("downgrade", url, "0179_schedule_rules")
        assert _current_version(url) == "0180_day_focus"
        assert asyncio.run(_fetch(url, "SELECT outline->>'focus' FROM day_plans")) == [("下午留空",)]
