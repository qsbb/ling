"""Contact opportunities are not appointments and remain private after projection."""

import pytest

from ling.domains.consent.service import ConsentService
from ling.domains.proactive.history import recent_opportunities
from ling.domains.proactive.service import ProactivityService
from ling.infra.db import session_scope
from tests.integration.test_life_timeline import _create_member, _login, _member_client
from tests.integration.test_scheduled_contact import ACTOR, START, TOMORROW, _plan, _prepare, _rows

pytestmark = pytest.mark.w0_web


async def test_private_opportunities_separate_from_owner_plan_and_revoke_label(logged_in, monkeypatch):
    await _prepare(logged_in, monkeypatch)
    await _plan()
    first, second = await _rows()
    date = TOMORROW.isoformat()
    timeline_url = f"/v1/life/timeline?date={date}"
    controls_url = f"/v1/life/agenda-controls?date={date}"
    owner = await logged_in.client.get(timeline_url)
    assert owner.status_code == 200
    day = owner.json()
    assert all("考虑私聊" not in item["title"] for item in day["segments"])
    controls = await logged_in.client.get(controls_url)
    assert controls.status_code == 200, controls.text
    opportunities = {item["id"]: item for item in controls.json()["opportunities"]}
    assert set(opportunities) == {first.id, second.id}
    assert opportunities[first.id]["label"] == "小雨"
    assert opportunities[first.id]["start"].replace("Z", "+00:00") == START.isoformat()
    assert not day["facts"]
    assert "甲私聊原文" not in controls.text and "乙最近说杯子" not in controls.text

    await _create_member()
    async with _member_client(logged_in) as client:
        await _login(client)
        member = await client.get(timeline_url)
        assert member.status_code == 200
        assert (await client.get(controls_url)).status_code == 404
        assert "看漫画" in owner.text and "看漫画" not in member.text
        for hidden in ("小雨", first.reason, second.reason, first.id):
            assert hidden not in member.text
    async with session_scope() as db:
        await ConsentService(db).revoke(subject_id="friend", scope="proactive_contact")
    after = await logged_in.client.get(controls_url)
    assert after.status_code == 200
    assert "小雨" not in after.text and first.reason not in after.text
    assert {item["id"] for item in after.json()["opportunities"]} == {second.id}

    async with session_scope() as db:
        assert not await ProactivityService(db, actor_id=ACTOR).pending("friend")
        for operator in (True, False):
            history = await recent_opportunities(db, actor_id=ACTOR, subject_id="friend", operator=operator)
            assert bool(history) == operator
            assert first.reason not in str(history)
