"""Private plans are visible on the owner's day, never on the recipient's dashboard."""

import pytest
from sqlalchemy import select

from ling.domains.consent.service import ConsentService
from ling.domains.proactive.history import recent_opportunities
from ling.domains.proactive.service import ProactivityService
from ling.infra.db import session_scope
from ling.infra.models import ScheduleSegmentRow
from tests.integration.test_life_timeline import _create_member, _login, _member_client
from tests.integration.test_scheduled_contact import ACTOR, START, TOMORROW, _plan, _prepare, _rows

pytestmark = pytest.mark.w0_web


async def test_private_plan_details_are_projected_only_for_owner_while_authorized(logged_in, monkeypatch):
    await _prepare(logged_in, monkeypatch)
    await _plan()
    first, second = await _rows()
    segment_id = first.source_event_id.removeprefix("segment:")
    url = f"/v1/life/timeline?date={TOMORROW.isoformat()}"
    owner = await logged_in.client.get(url)
    assert owner.status_code == 200
    day = owner.json()
    segment, = [item for item in day["segments"] if item["segment_id"] == segment_id]
    assert "小雨" in segment["title"] and first.reason in segment["title"]
    assert segment["commitment_level"] == "tentative" and segment["is_leaf"]
    assert segment["start_at"].replace("Z", "+00:00") == START.isoformat()
    assert not day["facts"]
    assert "甲私聊原文" not in owner.text and "乙最近说杯子" not in owner.text

    await _create_member()
    async with _member_client(logged_in) as client:
        await _login(client)
        member = await client.get(url)
        assert member.status_code == 200 and member.json()["segments"]
        assert "看漫画" in owner.text and "看漫画" not in member.text
        for hidden in ("小雨", first.reason, second.reason, segment_id):
            assert hidden not in member.text
    async with session_scope() as db:
        # The display projection must not change the underlying segment shared by consumers.
        row = await db.scalar(select(ScheduleSegmentRow).where(ScheduleSegmentRow.id == segment_id))
        assert row.title == "考虑私聊"
        await ConsentService(db).revoke(subject_id="friend", scope="proactive_contact")
    after = await logged_in.client.get(url)
    assert after.status_code == 200 and "看漫画" in after.text
    assert "小雨" not in after.text and first.reason not in after.text
    assert second.reason in after.text

    async with session_scope() as db:
        assert not await ProactivityService(db, actor_id=ACTOR).pending("friend")
        for operator in (True, False):
            history = await recent_opportunities(db, actor_id=ACTOR, subject_id="friend", operator=operator)
            assert bool(history) == operator
            assert first.reason not in str(history)
