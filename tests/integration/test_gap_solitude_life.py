"""Actual gap offer/worker/owner route; no live model, users, or desktop."""

import json
import os
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from ling import worker
from ling.api.routes import activity_continuity
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, Message, OutboxEvent, SelfExperienceRow
from ling.kernel import life_boundary
from tests.integration.test_solitude import _desk, _history
from tests.integration.test_solitude import route as route  # noqa: F401

pytestmark = pytest.mark.w0_web
NOTE = "雨棚下的白点，像把雨声留下来了。"
REFLECTION = "/v1/life/reflection"
OBSERVATION = "/v1/life/observations"


@pytest.fixture
async def gap(logged_in, route, monkeypatch):
    settings = replace(logged_in.settings, autonomous_life_enabled=True)
    route.now = datetime(2030, 1, 4, 6, tzinfo=UTC)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    # Use one clock for the final API read without assuming the test machine's
    # scheduling/transaction latency will stay under two seconds.
    monkeypatch.setattr(activity_continuity, "utcnow", lambda: route.now + timedelta(seconds=30))

    async def wake(*answers):
        async with session_scope() as db:
            assert await life_boundary.offer_if_free(db, settings, now=route.now)
            assert not await life_boundary.offer_if_free(db, settings, now=route.now)
            event = await db.scalar(select(OutboxEvent).where(
                OutboxEvent.topic == life_boundary.TOPIC, OutboxEvent.created_at == route.now,
            ))
            payload = dict(event.payload)
            assert payload["source_activity_id"] == payload["life_boundary_id"]
            assert await db.get(ActivityRow, payload["source_activity_id"]) is None
        route.answers.extend(answers)
        claim = await worker.claim_next_outbox_event(only_topic=life_boundary.TOPIC)
        assert claim and claim.event_id == "offer_" + payload["life_boundary_id"]
        assert await worker._run_claim(claim)
        async with session_scope() as db:
            assert (await db.get_one(OutboxEvent, claim.event_id)).state == "done"
        return payload["life_boundary_id"]

    return wake


async def test_two_days_keep_and_choose_real_private_work(logged_in, gap, route):
    from tests.integration.test_life_timeline import _insert_plan, _insert_segment

    paths = _desk(logged_in)
    plan = await _insert_plan(route.now.date())
    await _insert_segment(plan, start_at=route.now + timedelta(minutes=15),
                          end_at=route.now + timedelta(minutes=45), title="散步")
    first = await gap({"decision": "keep", "basis": [], "note": NOTE})
    assert route.calls == ["reflection"]
    assert "又删掉了结尾" in route.entries[-1]
    one = (await logged_in.client.get(REFLECTION)).json()
    assert one["activity_id"] == first and one["text"] == NOTE
    assert one["updated_at"] and "本人作品" in one["source_types"]
    async with session_scope() as db:
        assert not await db.scalar(select(func.count(ActivityRow.id)))
        assert not await db.scalar(select(func.count(SelfExperienceRow.id)))
        message_count = await db.scalar(select(func.count(Message.id)))
    async with session_scope() as db:
        for minutes in (5, 30):
            assert not await life_boundary.offer_if_free(
                db, worker.get_settings(), now=route.now + timedelta(minutes=minutes),
            )
    route.now += timedelta(hours=1)
    second = await gap({"decision": "choose", "ref": "o1", "basis": ["n1"]})
    assert first != second
    assert route.calls == ["reflection", "reflection"]
    assert NOTE in route.entries[-1]
    assert len(await _history()) == 1
    derived = list(paths[0].parent.glob("derived-*.md"))
    assert len(derived) == 1 and derived[0].read_text(encoding="utf-8") == NOTE
    async with session_scope() as db:
        actual = await db.scalar(select(ActivityRow))
        assert (actual.kind, actual.origin, actual.state, actual.visibility) == (
            "writing", "tool_receipt", "completed", "actor_private",
        )
        assert "sha256" in actual.checkpoint["solitude_draft"] and NOTE not in str(actual.checkpoint)
        assert await db.scalar(select(func.count(SelfExperienceRow.id))) == 1
        assert await db.scalar(select(func.count(Message.id))) == message_count

    route.now += timedelta(days=1)
    await gap({"decision": "drop", "ref": "n1", "basis": []})
    assert "已保存并逐字核对一份自己的私稿" in route.entries[-1]
    assert (await logged_in.client.get(REFLECTION)).json() is None
    assert derived[0].exists()
    async with session_scope() as db:
        assert await db.scalar(select(func.count(ActivityRow.id))) == 1
        assert await db.scalar(select(func.count(SelfExperienceRow.id))) == 1


async def test_repeated_or_oversized_thoughts_do_not_replace_the_record(logged_in, gap, route):
    _desk(logged_in)
    await gap({"decision": "keep", "basis": [], "note": NOTE})
    first = (await logged_in.client.get(REFLECTION)).json()
    assert first["text"] == NOTE
    for answer in (
        {"decision": "pass", "basis": []},
        {"decision": "revise", "ref": "n1", "basis": ["n1"], "note": NOTE},
        {"decision": "revise", "ref": "n1", "basis": ["n1"], "note": "雨" * 321},
    ):
        route.now += timedelta(days=1)
        await gap(answer)
        assert (await logged_in.client.get(REFLECTION)).json() == first
    route.now += timedelta(days=1)
    changed = "我想把雨停后的声音留给结尾。"
    await gap({"decision": "revise", "ref": "n1", "basis": ["n1"], "note": changed})
    current = (await logged_in.client.get(REFLECTION)).json()
    assert current["text"] == changed and current["activity_id"] != first["activity_id"]


async def test_actual_displayed_source_revoked_during_decision_invalidates_empty_basis(logged_in, gap, route):
    client = logged_in.client
    body = {"key": "rain-fact", "text": "新测试托盘上传来第二次雨声。"}
    created = await client.put(OBSERVATION, json=body)
    assert created.status_code == 200

    async def revoke(_):
        assert (await client.put(OBSERVATION, json={
            **body, "enabled": False, "expected_revision": created.json()["revision"],
        })).status_code == 200

    route.before_reply = revoke
    await gap({"decision": "keep", "basis": [], "note": NOTE})
    assert body["text"] in route.entries[-1]
    assert not await _history()
    assert (await client.get(REFLECTION)).json() is None


async def test_owner_edit_shelve_and_no_grant_choose(logged_in, gap, route):
    client = logged_in.client
    first = await gap({"decision": "keep", "basis": [], "note": NOTE})
    corrected = await client.put(REFLECTION, json={"expected_activity_id": first, "text": "后来只想静静听雨。"})
    assert corrected.status_code == 200
    head = corrected.json()
    assert head["activity_id"] != first and head["updated_at"] and head["source_types"] == ["独处时段"]
    assert (await client.put(REFLECTION, json={"expected_activity_id": first, "text": "已过期。"})).status_code == 409
    route.now += timedelta(days=1)
    await gap({"decision": "choose", "basis": ["n1"], "ref": "o1"})
    assert head["text"] in route.entries[-1]
    assert (await client.get(REFLECTION)).json()["activity_id"] == head["activity_id"]
    async with session_scope() as db:
        assert not await db.scalar(select(func.count(ActivityRow.id)))

    route.now += timedelta(days=1)
    await gap({"decision": "shelve", "basis": ["n1"], "ref": "n1"})
    assert (await client.get(REFLECTION)).json()["kind"] == "shelved"
    route.now += timedelta(days=1)
    await gap({"decision": "revise", "basis": ["n1"], "ref": "n1", "note": "今天还是想再听一会儿。"})
    assert head["text"] in route.entries[-1]
    assert (await client.get(REFLECTION)).json()["text"] == "今天还是想再听一会儿。"


async def test_work_menu_describes_candidates_without_opening_their_content(logged_in, gap, route):
    paths = _desk(logged_in)
    script = paths[0].with_name("work-" + "a" * 24 + ".py")
    script.write_text("print('留到真正打开才看')", encoding="utf-8")
    os.utime(script, (0, 0))
    await gap({"decision": "pass", "basis": []})
    packet = json.loads(route.last_observation)
    first, second = packet["readable"]
    assert first["id"] == "r1" and second["id"] == "r2"
    assert "Markdown" in first["text"] and "Python" in second["text"]
    assert "修改时间" in first["text"] and "修改时间" in second["text"]
    assert "木桥那次" not in route.last_observation and "真正打开" not in route.last_observation
    assert not any(p.name in route.last_observation for p in (*paths, script))
    route.now += timedelta(days=1)
    await gap({"decision": "read", "ref": "r2", "basis": []}, {"decision": "pass", "basis": []})
    assert "真正打开" in route.last_observation and "木桥那次" not in route.last_observation
    assert not json.loads(route.last_observation)["readable"]


async def test_exactly_one_bounded_work_lookup_and_reissued_aliases(logged_in, gap, route):
    paths = _desk(logged_in)
    await gap(
        {"decision": "read", "ref": "r1", "basis": []},
        {"decision": "keep", "basis": ["bw4"], "note": NOTE},
    )
    assert route.calls == ["reflection", "reflection"]
    assert "木桥那次" not in route.entries[-2] and "木桥那次" in route.entries[-1]
    assert paths[0].name not in "".join(route.entries)
    [saved] = await _history()
    assert saved.text == NOTE and "work:" + paths[0].name in saved.sources
    route.now += timedelta(days=1)
    await gap(
        {"decision": "read", "ref": "r1", "basis": []},
        {"decision": "read", "ref": "r1", "basis": []},
    )
    assert route.calls == ["reflection"] * 4
    assert len(await _history()) == 1
    # The second request cannot read another file and must use the new aliases.
    def targets(wire):
        return {item["decision"]: item.get("ref") for item in (
            json.loads(raw) for raw in re.findall(r'\{[^{}]*"decision"[^{}]*\}', wire)
        )}

    before, after = map(targets, route.entries[-2:])
    assert before["read"] == "r1" and before["revise"] == "n1"
    assert "read" not in after and after["revise"] == "bn1"
    assert before["choose"] == "o1" and after["choose"] == "bo1"


async def test_gap_explicitly_withdraws_authorization_before_a_waiting_provider_sends(logged_in, gap, route):
    client = logged_in.client
    body = {"key": "fence-test", "text": "此材料在提供方等候期间撤销。"}
    created = await client.put(OBSERVATION, json=body)
    assert created.status_code == 200
    sent = []

    async def wait_for_transport(config, **kwargs):
        # Stand in for the model router's transport queue. Revoke after the
        # original preflight and before marking any material sent upstream.
        assert (await client.put(OBSERVATION, json={
            **body, "enabled": False, "expected_revision": created.json()["revision"],
        })).status_code == 200
        await kwargs["recheck_authorization"]()
        sent.append(kwargs["messages"])
        async for result in original(config, **kwargs):
            yield result

    original = route.stream
    route.stream = wait_for_transport
    await gap({"decision": "keep", "basis": [], "note": NOTE})
    assert sent == [] and not await _history()
