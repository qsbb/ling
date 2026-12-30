"""Use the real gap, outbox, model packet, owner controls and locally verified action."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from ling import worker
from ling.api.deps import get_settings_dep
from ling.api.routes import activity_continuity
from ling.domains.goals.service import GoalsService
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, Message, SelfExperienceRow
from ling.infra.motives import LifeMotive
from ling.kernel import life_boundary
from tests.integration.test_solitude import _desk
from tests.integration.test_solitude import route as route  # noqa: F401

pytestmark = pytest.mark.w0_web
MOTIVES = "/v1/life/motives"
FIRST = "想把阴雨里街道的声音留一句"
SECOND = "想慢慢看清纸上不够明显的白点"


@pytest.fixture
async def motive_gap(logged_in, route, monkeypatch):
    settings = replace(logged_in.settings, autonomous_life_enabled=True, life_motives_enabled=True)
    route.now = datetime(2030, 5, 5, 5, tzinfo=UTC)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(activity_continuity, "utcnow", lambda: route.now + timedelta(seconds=30))
    monkeypatch.setitem(logged_in.app.dependency_overrides, get_settings_dep, lambda: settings)

    async def wake(answer, *, advance=True):
        route.answers.append(answer)
        await worker.handle_life_tick({})
        await worker.handle_life_tick({})
        claim = await worker.claim_next_outbox_event(only_topic=life_boundary.TOPIC)
        assert claim and await worker._run_claim(claim)
        assert not await worker.claim_next_outbox_event(only_topic=life_boundary.TOPIC)
        if advance:
            route.now += timedelta(days=1)
        return route.entries[-1]

    return wake


async def _visible(env):
    response = await env.client.get(MOTIVES)
    assert response.status_code == 200, response.text
    assert response.json()["enabled"]
    return {row["text"]: row for row in response.json()["items"]}


MAP = "整理老街的地图"
PRIVATE = "还要核对藏在折痕里的那条小巷"
BIRD = "想弄清鹭鸟为什么总停在歪石上"


async def _direction(env, ident=None, **changes):
    async with session_scope() as db:
        service = GoalsService(db, actor_id=env.settings.actor_id)
        if ident:
            return await service.update_goal(ident, **changes)
        return await service.create_goal(title=MAP, note=PRIVATE, horizon="long")


@pytest.mark.parametrize("change,survives", [
    ({"note": "改用另一份底图"}, True), ({"note": ""}, True), ({"progress": 0.6}, True),
    ({"title": "新方向"}, False), ({"state": "dropped"}, False),
])
async def test_thought_keeps_its_actual_goal_dependencies_without_inheriting_unread_notes(
    logged_in, motive_gap, route, change, survives,
):
    goal = await _direction(logged_in)
    wire = await motive_gap({"decision": "remember_motive", "note": BIRD, "basis": []})
    assert MAP in wire and BIRD in await _visible(logged_in)
    await _direction(logged_in, goal.goal_id, **change)
    assert (BIRD in await _visible(logged_in)) is survives
    later = await motive_gap({"decision": "pass", "basis": []})
    assert (BIRD in later) is survives
    assert PRIVATE not in wire and goal.goal_id not in wire
    assert "g1" in wire and "目标备注" in wire


async def test_reading_a_goal_note_binds_even_an_uncited_motive_to_that_exact_note(logged_in, motive_gap, route):
    goal = await _direction(logged_in)
    route.answers.append({"decision": "read", "ref": "g1", "basis": []})
    wire = await motive_gap({"decision": "remember_motive", "note": BIRD, "basis": []})
    assert len(route.entries) == 2 and PRIVATE not in route.entries[0]
    assert wire.count(PRIVATE) == 1 and goal.goal_id not in wire
    assert not json.loads(route.last_observation)["readable"]
    assert BIRD in await _visible(logged_in)
    await _direction(logged_in, goal.goal_id, progress=0.4)
    assert BIRD in await _visible(logged_in)
    await _direction(logged_in, goal.goal_id, note="原备注需要更正")
    assert BIRD not in await _visible(logged_in)
    assert BIRD not in await motive_gap({"decision": "pass", "basis": []})


async def test_goal_changed_during_read_rejects_the_stale_motive(logged_in, motive_gap, route):
    goal = await _direction(logged_in)
    route.answers.append({"decision": "read", "ref": "g1", "basis": []})

    async def edit(n):
        if n == 2:
            await _direction(logged_in, goal.goal_id, note="新资料")

    route.before_reply = edit
    await motive_gap({"decision": "remember_motive", "note": BIRD, "basis": []})
    assert len(route.entries) == 2 and PRIVATE in route.entries[1]
    assert not await _visible(logged_in)


async def test_forget_and_recreate_cannot_restore_a_link_from_a_similar_direction(logged_in, motive_gap, route):
    goal = await _direction(logged_in)
    await motive_gap({"decision": "remember_motive", "note": BIRD, "basis": []})
    assert BIRD in await _visible(logged_in)
    async with session_scope() as db:
        await GoalsService(db, actor_id=logged_in.settings.actor_id).forget_goal(
            goal.goal_id, expected=goal.revision,
        )
    assert (await _direction(logged_in)).goal_id != goal.goal_id
    assert BIRD not in await _visible(logged_in)
    assert BIRD not in await motive_gap({"decision": "pass", "basis": []})


async def test_previously_read_complete_goal_cannot_downgrade_to_a_title_after_an_update(logged_in, motive_gap, route):
    from ling.domains.agenda.observation import ObserveRequest
    from ling.domains.agenda.observation_sources import (
        observation_dependencies,
        observation_dependencies_current,
        read_observation,
    )

    goal = await _direction(logged_in)
    current = worker.get_settings()
    old = replace(current, life_motives_enabled=False)
    request = ObserveRequest(
        actor_id=current.actor_id, mode="solitude", now=route.now, timezone="UTC",
        scope_start=route.now, scope_end=route.now + timedelta(hours=1), budget=None, strict_time=True,
    )
    async with session_scope() as db:
        packet = await read_observation(db, request, old)
        assert PRIVATE in str(packet.model_facts())
        links = observation_dependencies(packet, request)
        assert links and await observation_dependencies_current(db, current, links, now=route.now)
    await _direction(logged_in, goal.goal_id, note="收回旧说明")
    async with session_scope() as db:
        assert await observation_dependencies_current(db, current, links, now=route.now) is False


async def test_gap_explains_only_executable_choices_with_the_current_targets(logged_in, motive_gap, route):
    async def ask(answer):
        wire = await motive_gap(answer)
        data = json.loads(route.last_observation)
        prompt = wire.removesuffix(route.last_observation)
        examples = [json.loads(sample) for sample in re.findall(r'\{[^{}]*"decision"[^{}]*\}', prompt)]
        assert {a["decision"] for a in examples} == set(data["allowed"])
        assert all(isinstance(a["basis"], list) for a in examples)
        return {a["decision"]: a for a in examples}

    start = await ask({"decision": "keep", "basis": [], "note": FIRST})
    assert "keep" in start and "revise" not in start and "choose" not in start
    saved = await ask({"decision": "remember_motive", "basis": ["n1"], "note": SECOND})
    assert "keep" not in saved and saved["revise"]["ref"] == "n1"
    assert "revise_motive" not in saved
    _desk(logged_in)
    # Even with an unambiguous target, don't silently infer a missing ref.
    choices = await ask({"decision": "revise", "basis": ["n1"], "note": "未指明是哪一件"})
    assert choices["revise_motive"]["ref"] == "m1" and choices["revise"]["ref"] == "n1"
    assert choices["write_motive"]["ref"] == "mw1" and choices["choose"]["ref"] == "o1"
    assert (await logged_in.client.get("/v1/life/reflection")).json()["text"] == FIRST
    assert set(await _visible(logged_in)) == {SECOND}


async def test_curiosity_can_remain_a_thought_or_be_carried_into_future_choices(logged_in, motive_gap, route):
    curiosity = "一场雨里听到的敲击声，忽快忽慢，挺有意思。"
    wish = "下回雨天想分辨敲到瓦面和敲到木框的声音。"
    await motive_gap({"decision": "keep", "basis": [], "note": curiosity})
    assert await _visible(logged_in) == {}
    wire = await motive_gap({"decision": "pass", "basis": []})
    assert await _visible(logged_in) == {}
    packet = json.loads(route.last_observation)
    assert packet["previous"][0]["text"] == curiosity
    assert {"pass", "revise", "remember_motive"} <= set(packet["allowed"])
    instructions = wire.removesuffix(route.last_observation)
    option = next(line for line in instructions.splitlines() if '"decision":"remember_motive"' in line)
    assert "previous" in option and "日程" in option
    await motive_gap({"decision": "remember_motive", "basis": ["n1"], "note": wish})
    assert set(await _visible(logged_in)) == {wish}
    assert (await logged_in.client.get("/v1/life/reflection")).json()["text"] == curiosity
    await motive_gap({"decision": "pass", "basis": []})
    assert json.loads(route.last_observation)["motives"][0]["text"] == wish


async def test_missing_motive_projection_keeps_private_reflection_available(motive_gap, route, monkeypatch):
    from ling.kernel import life_motives

    # A conflicting source version can exclude the whole set of motives.
    async def excluded(*args, **kwargs):
        return life_motives.MotiveProjection()

    monkeypatch.setattr(life_motives, "read_motive_projection", excluded)
    wire = await motive_gap({"decision": "keep", "basis": [], "note": FIRST})
    packet = json.loads(route.last_observation)
    assert "keep" in packet["allowed"] and "remember_motive" not in packet["allowed"]
    assert "tension" not in wire
    await motive_gap({"decision": "pass", "basis": []})
    assert json.loads(route.last_observation)["previous"][0]["text"] == FIRST


@pytest.mark.parametrize("length", [240, 241, 2420])
async def test_associated_work_distinguishes_whole_text_from_preview(logged_in, motive_gap, route, length):
    path = _desk(logged_in)[-1]
    path.write_text("禾" * (length - 1) + "终", encoding="utf-8")
    await motive_gap({"decision": "pass", "basis": []})
    facts = json.loads(route.last_observation)["facts"]
    work = next(item for item in facts if item.get("摘录", "").startswith("禾"))
    assert len(work["摘录"]) == 240 and ("终" in work["摘录"]) == (length == 240)
    assert work["阅读范围"] == ("全文" if length == 240 else "只读到前一部分")
    assert path.name not in route.last_observation


async def test_can_keep_a_new_motive_after_24_and_only_project_a_selection(logged_in, motive_gap, route):
    from ling.domains.understanding import motives

    _desk(logged_in)
    await motive_gap({"decision": "remember_motive", "note": FIRST, "basis": []})
    async with session_scope() as db:
        original = (await db.scalars(select(LifeMotive))).one()
        for n in range(23):
            motives.remember(
                db, actor=original.actor_id, persona=original.persona_id,
                opportunity=f"example-{n}", now=original.created_at + timedelta(seconds=n + 1),
                change=motives.MotiveChange("remember_motive", None, f"想再试试第{n}幅画"),
                sources=original.sources,
            )
    assert len(await _visible(logged_in)) == 24
    await motive_gap({"decision": "remember_motive", "note": SECOND, "basis": []})
    packet = json.loads(route.last_observation)
    assert "remember_motive" in packet["allowed"]
    assert 0 < len(packet["motives"]) < 24
    saved = await _visible(logged_in)
    assert len(saved) == 25 and {FIRST, SECOND} <= saved.keys()
    assert route.calls == ["reflection", "reflection"]


async def test_separate_motives_real_choice_and_private_writing(logged_in, motive_gap, route):
    _desk(logged_in)
    async with session_scope() as db:
        initial_messages = await db.scalar(select(func.count(Message.id)))
    await motive_gap({"decision": "remember_motive", "note": FIRST, "tension": "也不想打断阅读", "basis": []})
    a = (await _visible(logged_in))[FIRST]
    wire = await motive_gap({"decision": "remember_motive", "note": SECOND, "basis": ["m1"]})
    assert FIRST in wire
    rows = await _visible(logged_in)
    b = rows[SECOND]
    assert rows[FIRST]["id"] != b["id"] and rows[FIRST]["revision"] == a["revision"]
    # Most recently created is first in this actual packet; older is the other alias.
    wire = await motive_gap({"decision": "shelve_motive", "ref": "m2", "basis": ["m2"]})
    assert FIRST in wire and SECOND in wire
    rows = await _visible(logged_in)
    assert rows[FIRST]["state"] == "shelved" and rows[SECOND]["revision"] == b["revision"]
    assert rows[FIRST]["revision"] == a["revision"] + 1
    # Future eligible gap reconsiders the shelved motive. Storage and a receipt,
    # not model text, certify whether writing happened.
    wire = await motive_gap({"decision": "write_motive", "ref": "mw1", "basis": ["m1"]})
    assert FIRST in wire
    async with session_scope() as db:
        writing = await db.scalar(select(ActivityRow))
        assert writing is not None and (writing.state, writing.origin) == ("completed", "tool_receipt")
        assert "sha256" in writing.checkpoint["solitude_draft"]
        assert await db.scalar(select(func.count(SelfExperienceRow.id))) == 1
    wire = await motive_gap({"decision": "satisfy_motive", "ref": "m1", "basis": ["m1"]})
    assert "已保存并逐字核对一份自己的私稿" in wire
    assert set(await _visible(logged_in)) == {SECOND}
    async with session_scope() as db:
        first = await db.get_one(LifeMotive, a["id"])
        assert first.state == "satisfied" and first.text is None
        assert await db.scalar(select(func.count(ActivityRow.id))) == 1
        assert await db.scalar(select(func.count(Message.id))) == initial_messages
    assert route.calls == ["reflection"] * 5


async def test_two_owner_edits_one_cas_and_mixed_derivative_withdrawal(logged_in, motive_gap, route):
    await motive_gap({"decision": "remember_motive", "note": FIRST, "basis": []})
    a = (await _visible(logged_in))[FIRST]
    await motive_gap({"decision": "remember_motive", "note": SECOND, "basis": []})
    assert set(await _visible(logged_in)) == {FIRST, SECOND}
    a_path = f"{MOTIVES}/{a['id']}"
    requests = await asyncio.gather(*[
        logged_in.client.put(a_path, json={"expected_revision": a["revision"], "text": text})
        for text in ["我只想听。", "我想回家写。"]
    ])
    assert sorted(result.status_code for result in requests) == [200, 409]
    winner = next(result.json() for result in requests if result.status_code == 200)
    current = await _visible(logged_in)
    assert list(current) == [winner["text"]]
    # The model did not list A as basis when writing B, but A was actually shown.
    # B must not leak the earlier words through a mixed derivative.
    async with session_scope() as db:
        second = await db.scalar(select(LifeMotive).where(LifeMotive.text == SECOND))
        assert second is not None and second.revision == 1
    # Owner writes are timestamped +30 seconds; next model opens after that write.
    route.now += timedelta(minutes=1)
    route.before_reply = lambda _: _delete_during_model(logged_in, a_path, winner["revision"])
    wire = await motive_gap({"decision": "revise_motive", "ref": "m1", "note": "不允许迟到内容覆盖", "basis": ["m1"]})
    assert winner["text"] in wire and SECOND not in wire
    assert await _visible(logged_in) == {}
    async with session_scope() as db:
        first = await db.get_one(LifeMotive, a["id"])
        assert first.state == "erased" and first.text is None and first.revision == winner["revision"] + 1


async def _delete_during_model(env, path, version):
    response = await env.client.delete(path, params={"expected_revision": version})
    assert response.status_code == 204, response.text


async def test_existing_memory_archive_erases_expired_motive_body(logged_in, motive_gap, route, monkeypatch):
    await motive_gap({"decision": "remember_motive", "note": FIRST, "basis": []})
    item = (await _visible(logged_in))[FIRST]
    route.now += timedelta(days=3651)
    assert await _visible(logged_in) == {}
    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)  # both new decisions disabled
    await worker.handle_memory_archive({})
    async with session_scope() as db:
        row = await db.get_one(LifeMotive, item["id"])
        assert row.state == "erased" and row.text is None and not row.sources and row.privacy_revision == 2
