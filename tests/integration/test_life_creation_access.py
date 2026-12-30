"""Check the worker and owner paths with edits on either side of a real model wait."""

import json
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.knowledge.service import KnowledgeService
from ling.domains.work.plan import life_view
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, IntentRow, Message, WorkEvent, WorkRow
from ling.kernel import independent_activity
from ling.kernel.materials import MaterialReader, WorkScope
from ling.kernel.work.runtime import advance, claim
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk, ToolCall
from tests.integration.test_life_association_worker import _line
from tests.integration.test_life_creation import (
    DRAFTS,
    FIRST,
    IDEA,
    LAST,
    NOTE,
    _choose,
    _erase,
    _one_work,
    _step,
)
from tests.integration.test_life_creation import private_days as private_days  # noqa: F401
from tests.integration.test_life_creation import yesterday as yesterday  # noqa: F401
from tests.integration.test_life_model_routing import publish
from tests.integration.test_life_motives import MOTIVES, _visible
from tests.integration.test_life_motives import motive_gap as motive_gap  # noqa: F401
from tests.integration.test_life_timeline import TZ
from tests.integration.test_solitude import _desk
from tests.integration.test_solitude import route as route  # noqa: F401
from tests.integration.test_voice_reply_acceptance import _create_and_login
from tests.integration.test_work import Model, command, get, post

pytestmark = pytest.mark.w0_web
PAUSE = "/v1/life/observations/autonomous-pause"


async def test_owner_can_distinguish_the_model_policy_and_workshop(logged_in, private_days):
    async def state():
        return (await logged_in.client.get(MOTIVES)).json()["creation"]

    options = await state()
    assert options["autonomous_life"] and options["motives"] and options["automatic_memory"]
    assert options["reflection"] and options["ongoing"] and not options["workshop"]
    _desk(logged_in)
    assert (await state())["workshop"]
    await publish(logged_in.client, {"profiles": [{"profile": "reflection", "enabled": False}]})
    assert not (await state())["reflection"]


@pytest.mark.parametrize(("mode", "recall", "on_request", "allowed"), [
    ("off", 0, False, False), ("shadow", 2, False, True),
    ("active", 2, True, False), ("records", 2, True, False), ("records", 0, True, False),
])
async def test_private_creation_explains_the_active_memory_policy(
    logged_in, private_days, mode, recall, on_request, allowed,
):
    await publish(logged_in.client, {"memory": {"gist_mode": mode, "max_injected_memories": recall}})
    data = (await logged_in.client.get(MOTIVES)).json()
    assert data["creation"]["records_on_request"] is on_request
    assert data["creation"]["automatic_memory"] is allowed
    assert data["enabled"] is allowed and data["items"] == []


async def test_one_shot_requires_a_desk_but_work_does_not(logged_in, route, yesterday):
    await _choose(logged_in, route, {"action": "act", "ref": "m1"})
    assert '"action":"act"' not in route.entries[-1] and '"action":"work"' in route.entries[-1]
    async with session_scope() as db:
        assert not await db.scalar(select(IntentRow.id))
        assert not await db.scalar(select(WorkRow.id))
    route.now += timedelta(days=1)
    await _choose(logged_in, route, {"action": "work", "ref": "m1"})
    assert (await _one_work()).source["kind"] == "life"


async def test_recovery_after_an_invalid_choice_preserves_the_new_checkpoint(logged_in, route, yesterday):
    settings = worker.get_settings()
    folder = settings.data_dir / "actor-workspaces" / settings.actor_id
    folder.mkdir(parents=True)
    await _choose(logged_in, route, {"action": "act", "ref": "m1"})
    await _step(route, {})
    assert not list(folder.iterdir())
    route.now += timedelta(minutes=5)
    await _step(route, {"action": "save_work", "text": FIRST})
    async with session_scope() as db:
        row = (await db.scalars(select(ActivityRow).where(ActivityRow.intent_id.is_not(None)))).one()
        assert row.checkpoint["step"] == 2 and row.checkpoint["observation"]["derived"]
    route.now += timedelta(days=1)
    packet = await _step(route, {"action": "finish"})
    assert packet["上一步真实结果"]["text"] == FIRST
    assert [path.read_text() for path in folder.iterdir()] == [FIRST]
    async with session_scope() as db:
        assert (await db.get_one(ActivityRow, row.id)).state == "completed"


async def test_a_repeated_draft_does_not_invent_a_version_or_a_finish(logged_in, route, yesterday):
    settings = worker.get_settings()
    folder = settings.data_dir / "actor-workspaces" / settings.actor_id
    folder.mkdir(parents=True)
    await _choose(logged_in, route, {"action": "act", "ref": "m1"})
    for _ in range(2):
        await _step(route, {"action": "save_work", "text": FIRST})
    assert [p.read_text() for p in folder.iterdir()] == [FIRST]
    assert not await worker.claim_next_outbox_event(only_topic=independent_activity.STEP)
    async with session_scope() as db:
        row = (await db.scalars(select(ActivityRow).where(ActivityRow.intent_id.is_not(None)))).one()
        assert row.state == "paused" and row.checkpoint["outcome"] == "no_new_observation"
        assert not row.completion_evidence


@pytest.mark.parametrize("when", ["before_send", "returning", "paused_during_generation"])
async def test_work_sources_rechecked_during_a_model_wait(logged_in, route, yesterday, when):
    settings = worker.get_settings()
    await _choose(logged_in, route, {"action": "work", "ref": "m1"})
    work = await _one_work()
    async with session_scope() as db:
        row = await db.get_one(WorkRow, work.id)
        assert await MaterialReader(db, WorkScope.capture(row, route.now)).commission(row) is None
        assert not (await life_view(db, row.actor_id, route.now))["自己在做或做过的事"]
    sent = []

    class Waiting(Model):
        async def stream(self, config, **kwargs):
            if when == "before_send":
                await _erase(logged_in, route, yesterday)
            await kwargs["recheck_authorization"]()
            sent.append(True)
            if when == "returning":
                await _erase(logged_in, route, yesterday)
            elif when == "paused_during_generation":
                for paused in [True, False]:
                    assert (await logged_in.client.put(PAUSE, json={"paused": paused})).is_success
            async for item in super().stream(config, **kwargs):
                yield item

    assert await advance(settings, Waiting(dict(action="write", text=FIRST, note=NOTE)), clock=lambda: route.now)
    assert bool(sent) == (when != "before_send")
    async with session_scope() as db:
        stored = list(await db.scalars(select(WorkEvent.data)))
        assert FIRST not in str(stored)
        assert NOTE not in str((await db.get_one(WorkRow, work.id)).progress)
    if when == "paused_during_generation":
        assert (await get(logged_in, work.id))["state"] == "ready"
        assert await advance(settings, Model(dict(action="write", text=LAST)), clock=lambda: route.now)
    else:
        assert (await _one_work()).state == "blocked"
        await get(logged_in, work.id, code=404)
        assert not await advance(settings, Model(), clock=lambda: route.now)
        await post(logged_in, dict(action="forget", expected=0), path=f"/{work.id}/commands")
        assert (await _one_work()).state == "forgotten"


@pytest.mark.parametrize("source", ["old_work", "public", "other_motive"])
async def test_mixed_choice_only_writes_from_selected_source_but_keeps_all_permissions(
    logged_in, route, yesterday, source,
):
    other = "另外一段蓝色玻璃窗的旧事"
    if source == "old_work":
        paths = _desk(logged_in)
        for path in paths[1:]:
            path.unlink()
        other = paths[0].read_text()
    else:
        msg = await _line(logged_in, route.now, text=other, seen=True)
    ref = "a1" if source == "other_motive" else "m1"
    await _choose(logged_in, route, {"action": "work", "ref": ref})
    assert IDEA in route.entries[-1] and other in route.entries[-1]
    work = await _one_work()
    model = Model(dict(action="write", text=FIRST))
    assert await advance(worker.get_settings(), model, clock=lambda: route.now)
    selected, excluded = (other, IDEA) if ref == "a1" else (IDEA, other)
    assert selected in model.inputs[0]["授权材料"] and excluded not in str(model.inputs)
    assert "search" not in model.inputs[0]["动作"]
    if source == "old_work":
        paths[0].write_text("换过的内容")
    elif source == "public":
        async with session_scope() as db:
            (await db.get_one(Message, msg)).retracted_at = route.now
    else:
        await _erase(logged_in, route, yesterday)
    await get(logged_in, work.id, code=404)
    assert not await advance(worker.get_settings(), Model(), clock=lambda: route.now)


async def test_correction_and_same_text_regrant_do_not_resurrect_a_draft(logged_in, route, yesterday):
    await _choose(logged_in, route, {"action": "work", "ref": "m1"})
    original = await _one_work()
    path = f"{MOTIVES}/{yesterday['id']}"
    for note in ["其实是只盘子", IDEA]:
        current = next(iter((await _visible(logged_in)).values()))
        response = await logged_in.client.put(path, json={"expected_revision": current["revision"], "text": note})
        assert response.status_code == 200, response.text
        route.now += timedelta(minutes=1)
        await get(logged_in, original.id, code=404)
    assert not await advance(worker.get_settings(), Model(), clock=lambda: route.now)
    route.now += timedelta(days=1)
    await _choose(logged_in, route, {"action": "work", "ref": "m1"})
    assert original.id not in route.entries[-1] and IDEA in route.entries[-1]
    fresh = (await logged_in.client.get("/v1/work")).json()
    assert len(fresh) == 1 and fresh[0]["id"] != original.id


async def test_changing_ones_mind_keeps_the_authorized_work(logged_in, route, yesterday, motive_gap):
    await _choose(logged_in, route, {"action": "work", "ref": "m1"})
    work = await _one_work()
    route.now += timedelta(days=1)
    await motive_gap({"decision": "drop_motive", "ref": "m1", "basis": ["m1"]})
    assert not await _visible(logged_in)
    assert await advance(worker.get_settings(), Model(dict(action="stop")), clock=lambda: route.now)
    assert (await get(logged_in, work.id))["state"] == "cancelled"


async def test_local_research_still_available_when_there_are_real_sources(logged_in, route, yesterday):
    async with session_scope() as db:
        await KnowledgeService(db).add(topic="瓷杯", claim="架子上有一只杯子", source_url="https://example.test/cup")
        await KnowledgeService(db).add(
            topic="瓷杯", claim="其他私聊的颜色", owner_subject_id=logged_in.subject_id, source_url=None,
            source_kind="user_statement",
        )
    await _choose(logged_in, route, {"action": "work", "ref": "m1"})
    model = Model(dict(action="search", text="瓷杯"), dict(action="write", text=LAST))
    for _ in range(2):
        assert await advance(worker.get_settings(), model, clock=lambda: route.now)
    assert "search" in model.inputs[0]["动作"]
    assert "架子上有一只杯子" in str(model.inputs[1]["上一步观察"])
    assert "其他私聊的颜色" not in str(model.inputs)


@pytest.mark.parametrize("choice", [
    {"action": "work", "ref": "m2"}, {"action": "act", "ref": ["m1"]},
    {"action": "work", "ref": "m1", "goal": FIRST}, {"action": "work", "ref": "m1", "direction": IDEA},
    {"action": "independent", "goal": IDEA}, {"action": "act", "ref": "m1", "text": FIRST},
])
async def test_no_unbound_title_or_forged_alias(logged_in, route, yesterday, choice):
    _desk(logged_in)
    await _choose(logged_in, route, choice)
    assert route.calls == ["reflection", "life.action"]
    async with session_scope() as db:
        assert not await db.scalar(select(WorkRow.id))
        assert not await db.scalar(select(IntentRow.id))


async def test_withdrawn_while_writing_a_single_action_finishes_without_a_file(logged_in, route, yesterday):
    settings = worker.get_settings()
    folder = settings.data_dir / "actor-workspaces" / settings.actor_id
    folder.mkdir(parents=True)
    await _choose(logged_in, route, {"action": "act", "ref": "m1"})
    original = route.stream

    async def late(*args, **kwargs):
        await kwargs["recheck_authorization"]()
        await _erase(logged_in, route, yesterday)
        async for item in original(*args, **kwargs):
            yield item

    route.stream = late
    await _step(route, {"action": "save_work", "format": "md", "text": FIRST})
    assert not list(folder.iterdir())
    async with session_scope() as db:
        row = (await db.scalars(select(ActivityRow).where(ActivityRow.intent_id.is_not(None)))).one()
        assert row.state == "cancelled" and row.completion_evidence is None
        assert row.checkpoint["outcome"] == "source_unavailable"


async def test_prior_work_can_be_a_new_topic_without_a_motive(logged_in, motive_gap, route):
    paths = _desk(logged_in)
    for path in paths[1:]:
        path.unlink()
    await _choose(logged_in, route, {"action": "work", "ref": "a1"})
    packet = json.loads(route.last_observation)
    assert paths[0].read_text() == packet["本次可回想"][0]["摘录"]
    model = Model(dict(action="write", text="石桥后来怎么样了"))
    assert await advance(worker.get_settings(), model, clock=lambda: route.now)
    assert paths[0].read_text() in model.inputs[0]["授权材料"]
    assert (await _one_work()).progress["latest"] > 0


async def test_global_pause_preserves_the_one_shot_draft_and_resumes_it_once(logged_in, route, yesterday):
    settings = worker.get_settings()
    folder = settings.data_dir / "actor-workspaces" / settings.actor_id
    folder.mkdir(parents=True)
    await _choose(logged_in, route, {"action": "act", "ref": "m1"})
    await _step(route, {"action": "save_work", "format": "md", "text": FIRST})
    assert (await logged_in.client.put(PAUSE, json={"paused": True})).is_success
    count = len(route.entries)
    await _step(route, {"action": "finish"})
    assert len(route.entries) == count
    await worker.handle_intent_tick({})
    assert (await logged_in.client.put(PAUSE, json={"paused": False})).is_success
    for _ in range(2):
        await worker.handle_intent_tick({})
    saved = await _step(route, {"action": "finish"})
    assert saved["上一步真实结果"]["text"] == FIRST
    assert not await worker.claim_next_outbox_event(only_topic="activity.intent.step")
    assert len(list(folder.iterdir())) == 1
    async with session_scope() as db:
        action = (await db.scalars(select(ActivityRow).where(ActivityRow.intent_id.is_not(None)))).one()
        assert action.state == "completed"


@pytest.mark.parametrize("save", [True, False], ids=["edit", "read_is_not_a_new_work"])
async def test_a_local_stopping_point_can_continue_as_a_private_edit(logged_in, route, motive_gap, save):
    await _choose(logged_in, route, {"action": "act", "goal": "翻一翻旧稿，决定是否改写"})
    paths = _desk(logged_in)
    await worker.handle_intent_tick({})
    original = paths[0].read_text()
    await _step(route, {"action": "open_work", "file": paths[0].name})
    choice = await _step(route, {"action": "edit_private"})
    assert choice["本次可回想"] and "edit_private" in choice["工具"]
    assert "save_work" not in choice["工具"]
    if not save:
        await _step(route, {"action": "finish"})
        async with session_scope() as db:
            row = (await db.scalars(select(ActivityRow).where(ActivityRow.intent_id.is_not(None)))).one()
            assert row.state == "cancelled" and row.completion_evidence is None
        assert set(paths[0].parent.iterdir()) == set(paths)
        return
    before = len(route.entries)
    packet = await _step(route, {"action": "save_work", "format": "md", "text": LAST})
    assert len(route.entries) == before + 1
    assert packet["上一步真实结果"]["text"] == original
    assert packet["工具"] == ["save_work"]
    assert all(path.read_text() not in str(packet) for path in paths[1:])
    await _step(route, {"action": "finish"})
    assert paths[0].read_text() == original
    [item] = (await logged_in.client.get(DRAFTS)).json()
    path = f"{DRAFTS}/{item['activity_id']}?version={item['version']}"
    assert (await logged_in.client.get(path)).json() == {"text": LAST}
    paths[0].unlink()
    assert (await logged_in.client.get(DRAFTS)).json() == []
    assert (await logged_in.client.get(path)).status_code == 404


async def test_list_does_not_authorize_another_revision_or_another_reader(logged_in, route, yesterday):
    settings = worker.get_settings()
    (settings.data_dir / "actor-workspaces" / settings.actor_id).mkdir(parents=True)
    await _choose(logged_in, route, {"action": "act", "ref": "m1"})
    await _step(route, {"action": "save_work", "text": "# 瓷杯小传\n" + FIRST})
    [first] = (await logged_in.client.get(DRAFTS)).json()
    assert first["title"] == "瓷杯小传" and first["state"] == "running"
    path = f"{DRAFTS}/{first['activity_id']}"
    await _step(route, {"action": "save_work", "text": LAST})
    [latest] = (await logged_in.client.get(DRAFTS)).json()
    assert latest["version"] != first["version"]
    assert (await logged_in.client.get(path, params={"version": first["version"]})).status_code == 404
    params = {"version": latest["version"]}
    assert (await logged_in.client.get(path, params=params)).json() == {"text": LAST}
    await _create_and_login(logged_in, role="admin")
    assert (await logged_in.client.get(DRAFTS)).status_code == 403
    assert (await logged_in.client.get(path, params=params)).status_code == 403


@pytest.mark.parametrize("extra", [{}, {"format": "py"}, {"recipient": "elsewhere"}])
async def test_native_writing_accepts_only_draft_text(logged_in, route, yesterday, extra):
    folder = logged_in.settings.data_dir / "actor-workspaces" / logged_in.settings.actor_id
    folder.mkdir(parents=True)
    await _choose(logged_in, route, {"action": "act", "ref": "m1"})
    route.native_tools_support = lambda *_: True

    async def write(config, *, tools, messages, recheck_authorization, **kwargs):
        await recheck_authorization()
        [save] = tools
        assert save.name == "activity_save_work"
        assert save.parameters["required"] == ["text"]
        assert set(save.parameters["properties"]) == {"text"}
        assert not kwargs["allow_fallback"]
        route.last_observation = messages[-1].content
        call = ToolCall("write-1", save.name, json.dumps({"text": FIRST, **extra}))
        yield ModelChunk(tool_call=call, tool_call_complete=True), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="tool_calls"), StreamOutcome()

    route.stream = write
    packet = await _step(route, {})
    assert packet["选中的灵感"]["原文"] == IDEA
    if extra:
        assert not list(folder.iterdir())
    else:
        [saved] = folder.iterdir()
        assert saved.suffix == ".md" and saved.read_text() == FIRST


async def test_a_replaced_private_file_is_not_a_completion_receipt(logged_in, route, yesterday):
    settings = worker.get_settings()
    folder = settings.data_dir / "actor-workspaces" / settings.actor_id
    folder.mkdir(parents=True)
    await _choose(logged_in, route, {"action": "act", "ref": "m1"})
    await _step(route, {"action": "save_work", "format": "md", "text": FIRST})
    [path] = list(folder.iterdir())
    path.write_text("被换过的正文")
    count = len(route.entries)
    await _step(route, {"action": "finish"})
    assert len(route.entries) == count
    assert (await logged_in.client.get(DRAFTS)).json() == []
    async with session_scope() as db:
        action = (await db.scalars(select(ActivityRow).where(ActivityRow.intent_id.is_not(None)))).one()
        assert action.state == "paused" and action.checkpoint["outcome"] == "source_changed"
        assert action.completion_evidence is None


async def test_only_earlier_verified_versions_need_an_explicit_read(logged_in, route, yesterday):
    settings = worker.get_settings()
    await _choose(logged_in, route, {"action": "work", "ref": "m1"})
    work = await _one_work()
    model = Model(dict(action="write", text=FIRST), dict(action="write", text=LAST))
    assert await advance(settings, model, clock=lambda: route.now)
    earlier = (await get(logged_in, work.id))["latest"]
    assert await advance(settings, model, clock=lambda: route.now)
    assert "read" not in model.inputs[1]["动作"] and model.inputs[1]["已读回的最新稿"]["body"] == FIRST
    latest = (await get(logged_in, work.id))["latest"]
    model = Model(dict(action="read", ref=earlier), dict(action="submit", ref=latest, note="更喜欢新稿"))
    for _ in range(2):
        assert await advance(settings, model, clock=lambda: route.now)
    assert "read" in model.inputs[0]["动作"] and model.inputs[0]["可对照的旧稿号"] == [earlier]
    assert f'{{"action":"read","ref":{earlier}}}' in model.rules[0]
    assert f'{{"action":"read","ref":{latest}}}' not in model.rules[0]
    assert model.inputs[1]["上一步观察"]["body"] == FIRST
    assert model.inputs[1]["已读回的最新稿"]["body"] == LAST
    assert "read" not in model.inputs[1]["动作"]
    assert '"action":"read"' not in model.rules[1]
    assert (await get(logged_in, work.id))["state"] == "completed"


async def test_private_plan_can_correct_a_step_name_and_finish_only_after_both_drafts(logged_in, route, yesterday):
    settings = worker.get_settings()
    await _choose(logged_in, route, {"action": "work", "ref": "m1"})
    work = await _one_work()
    author = Model(
        dict(action="plan", steps=[{"name": "瓷杯小传", "task": "试写"}]),
        dict(action="plan", steps=[
            {"name": "draft", "task": "初稿"},
            {"name": "ending", "task": "改写结尾", "requires": ["draft"]},
        ]),
        dict(action="write", step="draft", text=FIRST),
        dict(action="write", step="ending", text=LAST),
    )
    for _ in range(3):
        assert await advance(settings, author, clock=lambda: route.now)
    assert "name" in author.inputs[1]["上一步观察"]["error"]
    assert author.inputs[2]["可写步骤"] == ["draft"]
    route.now += timedelta(days=1)
    assert await advance(settings, author, clock=lambda: route.now)
    assert author.inputs[3]["可写步骤"] == ["ending"]
    assert "submit" not in author.inputs[3]["动作"]
    assert author.inputs[3]["已读回的最新稿"]["body"] == FIRST
    ref = (await get(logged_in, work.id))["latest"]
    review = Model(dict(action="submit", ref=ref, note="比较了两版，保留月亮的结尾"))
    assert await advance(settings, review, clock=lambda: route.now)
    assert "write" not in review.inputs[0]["动作"] and "submit" in review.inputs[0]["动作"]
    assert review.inputs[0]["已读回的最新稿"]["body"] == LAST
    assert (await get(logged_in, work.id))["state"] == "completed"


@pytest.mark.parametrize("outcome", ["ok", "lost_claim", "cut_short", "withdrawn", "not_sent", "fallback", "tool"])
async def test_private_writing_turn_is_prose_only_and_has_its_own_receipt(logged_in, route, yesterday, outcome):
    settings = worker.get_settings()
    await _choose(logged_in, route, {"action": "work", "ref": "m1"})
    work = await _one_work()
    began = route.now
    choice = Model(dict(action="write", note=NOTE))
    assert await advance(settings, choice, clock=lambda: route.now)
    proposed = await get(logged_in, work.id)
    assert proposed["latest"] is None and proposed["spent"] == 1
    assert (await get(logged_in, work.id, "/events"))[-1]["kind"] == "draft_requested"
    text = '# 一只杯子\n\n他说 "等一等"。\n' + FIRST + '\n\n{"action":"submit","ref":1}'
    sent = []

    class Prose:
        async def stream(self, config, *, messages, recheck_authorization, **kwargs):
            assert not kwargs.get("tools") and not kwargs["allow_fallback"]
            if outcome == "not_sent":
                await _erase(logged_in, route, yesterday)
            await recheck_authorization()
            packet = json.loads(messages[-1].content)
            assert "动作" not in packet and IDEA in str(packet) and NOTE in str(packet)
            assert packet["动笔决定"]["note"] == NOTE and str(packet).count(NOTE) == 1
            assert "便笺" not in packet and "本稿动笔时的打算" not in packet
            assert packet["动笔决定写于"] == began.astimezone(ZoneInfo(TZ)).isoformat()
            sent.append(packet)
            yield ModelChunk(delta=text[:16]), StreamOutcome()
            if outcome == "withdrawn":
                await _erase(logged_in, route, yesterday)
            if outcome == "tool":
                yield ModelChunk(tool_call=ToolCall("compose", "submit", "{}"), tool_call_complete=True), StreamOutcome()
            yield ModelChunk(delta=text[16:]), StreamOutcome(fallback_used=outcome == "fallback")
            yield ModelChunk(done=True, finish_reason="length" if outcome == "cut_short" else "stop"), StreamOutcome()

    if outcome == "lost_claim":
        # The worker stopped after taking the writing turn, before returning any text.
        assert await claim(settings, route.now)
        assert (await get(logged_in, work.id))["latest"] is None
    route.now += timedelta(days=1)
    assert await advance(settings, Prose(), clock=lambda: route.now)
    assert len(sent) == (0 if outcome == "not_sent" else 1)
    work = await _one_work()
    assert work.spent == (3 if outcome == "lost_claim" else 2)
    if outcome in {"ok", "lost_claim"}:
        assert work.state == "ready"
        history = [event["kind"] for event in await get(logged_in, work.id, "/events")]
        assert history.count("draft_requested") == history.count("artifact") == 1
        assert history.count("lost_decision") == int(outcome == "lost_claim")
        ref = (await get(logged_in, work.id))["latest"]
        assert (await get(logged_in, work.id, f"/artifacts/{ref}"))["body"] == text
        if outcome == "ok":
            # A note left after actually reading the draft can have identical text.
            due = route.now + timedelta(hours=1)
            pause = Model(dict(action="wait", until=due.isoformat(), note=NOTE))
            assert await advance(settings, pause, clock=lambda: route.now)
            assert "便笺" not in pause.inputs[0]
            assert pause.inputs[0]["本稿动笔时的打算"] == {
                "稿号": ref, "写于": began.astimezone(ZoneInfo(TZ)).isoformat(), "内容": NOTE,
            }
            route.now = due
        review = Model(dict(action="submit", ref=ref, note="保留原文中的引号与换行"))
        assert await advance(settings, review, clock=lambda: route.now)
        assert review.inputs[0]["已读回的最新稿"]["body"] == text
        if outcome == "ok":
            assert "本稿动笔时的打算" not in review.inputs[0] and review.inputs[0]["便笺"] == NOTE
        else:
            assert review.inputs[0]["本稿动笔时的打算"]["稿号"] == ref and "便笺" not in review.inputs[0]
        assert (await _one_work()).state == "completed"
    else:
        assert work.state == ("blocked" if outcome in {"withdrawn", "not_sent"} else "ready")
        async with session_scope() as db:
            assert not await db.scalar(select(WorkEvent.seq).where(WorkEvent.kind == "artifact"))
        assert FIRST not in str(work.progress)
        if outcome in {"cut_short", "fallback", "tool"}:
            event = (await get(logged_in, work.id, "/events"))[-1]
            assert event["kind"] == "draft_unavailable" and not event["readable"]
            assert FIRST not in str(event)
        if outcome == "cut_short":
            outcome = "ok"
            route.now += timedelta(minutes=1)
            assert await advance(settings, Prose(), clock=lambda: route.now)
            assert sent[-1]["上次未收齐正文"]
            state = await get(logged_in, work.id)
            assert state["spent"] == 3 and state["latest"]
            assert (await get(logged_in, work.id, f"/artifacts/{state['latest']}"))["body"] == text


async def test_owner_sees_unchanged_writes_when_a_private_draft_stops_for_review(logged_in, route, yesterday):
    settings = worker.get_settings()
    await _choose(logged_in, route, {"action": "work", "ref": "m1"})
    wid = (await _one_work()).id
    for _ in range(3):
        assert await advance(settings, Model(dict(action="write", text=FIRST)), clock=lambda: route.now)
    detail = await get(logged_in, wid)
    history = await get(logged_in, wid, "/events")
    assert [e["kind"] for e in history] == ["created", "artifact", "draft_unchanged", "draft_unchanged"]
    assert detail["state"] == "review" and detail["version"] == history[-1]["seq"]
    ref = detail["latest"]
    assert ref == history[1]["seq"] and (await get(logged_in, wid, f"/artifacts/{ref}"))["body"] == FIRST
    assert FIRST not in str(history)
    for event in history[-2:]:
        assert not event["readable"] and f"#{ref}" in event["reason"]
    await command(logged_in, wid, "resume")
    assert await advance(settings, Model(dict(action="submit", ref=ref, note="保留这个开头")), clock=lambda: route.now)
    assert (await get(logged_in, wid))["state"] == "completed"
    await _erase(logged_in, route, yesterday)
    await get(logged_in, wid, "/events", code=404)


@pytest.mark.parametrize("early", [False, True])
async def test_private_writer_sees_when_it_asked_to_return_to_this_draft(logged_in, route, yesterday, early):
    settings = worker.get_settings()
    await _choose(logged_in, route, {"action": "work", "ref": "m1"})
    wid = (await _one_work()).id
    saved = route.now
    assert await advance(settings, Model(dict(action="write", text=FIRST)), clock=lambda: route.now)
    route.now += timedelta(minutes=3)
    chosen = route.now
    due = chosen + timedelta(days=1)
    later = Model(dict(action="wait", until=due.isoformat(), note="明天再看看"))
    assert await advance(settings, later, clock=lambda: route.now)
    assert "上次主动等待" not in later.inputs[0]
    assert not await advance(settings, Model(), clock=lambda: route.now)
    if early:
        route.now += timedelta(hours=1)
        # The wait falls out of the eight recent actions before the author returns.
        for _ in range(5):
            await command(logged_in, wid, "pause")
            await command(logged_in, wid, "resume")
    else:
        route.now = due
        assert await claim(settings, route.now)
        lease_end = (await _one_work()).wake_at
        assert lease_end > due
        assert not await advance(settings, Model(), clock=lambda: lease_end - timedelta(microseconds=1))
        route.now = lease_end
    next_due = route.now + timedelta(hours=3)
    reread = Model(dict(action="wait", until=next_due.isoformat()))
    assert await advance(settings, reread, clock=lambda: route.now)
    local = ZoneInfo(TZ)
    assert reread.inputs[0]["上次主动等待"] == {
        "决定时": chosen.astimezone(local).isoformat(), "想等到": due.astimezone(local).isoformat(), "已经到时": not early,
    }
    assert reread.inputs[0]["最新稿保存时间"] == saved.astimezone(local).isoformat()
    assert reread.inputs[0]["立项时间"] == saved.astimezone(local).isoformat()
    assert "目标" not in reread.inputs[0]
    assert IDEA in reread.inputs[0]["授权材料"] and str(reread.inputs[0]).count(IDEA) == 1
    assert reread.inputs[0]["已读回的最新稿"]["body"] == FIRST
    assert reread.inputs[0]["便笺"] == "明天再看看"
    assert reread.inputs[0]["便笺写于"] == chosen.astimezone(local).isoformat()
    route.now = next_due
    update = Model(dict(action="write", text=LAST))
    assert await advance(settings, update, clock=lambda: route.now)
    assert update.inputs[0]["上次主动等待"]["想等到"] == next_due.astimezone(local).isoformat()
    assert update.inputs[0]["上次主动等待"]["已经到时"]
    assert update.inputs[0]["便笺写于"] == chosen.astimezone(local).isoformat()
    latest = (await get(logged_in, wid))["latest"]
    final = Model(dict(action="submit", ref=latest, note="留下改过的一版"))
    assert await advance(settings, final, clock=lambda: route.now)
    assert "上次主动等待" not in final.inputs[0]
    assert final.inputs[0]["最新稿保存时间"] == next_due.astimezone(local).isoformat()
    assert (await _one_work()).state == "completed"


async def test_revising_the_brief_keeps_the_subject_but_retires_the_old_wait(logged_in, route, yesterday):
    settings = worker.get_settings()
    await _choose(logged_in, route, {"action": "work", "ref": "m1"})
    wid = (await _one_work()).id
    due = route.now + timedelta(days=1)
    initial = Model(dict(action="write", text=FIRST), dict(action="wait", until=due.isoformat(), note=NOTE))
    for _ in range(2):
        assert await advance(settings, initial, clock=lambda: route.now)
    requirement = "用一句话来写"
    await command(logged_in, wid, "revise", text=requirement)
    revised = Model(dict(action="write", text=LAST))
    assert await advance(settings, revised, clock=lambda: route.now)
    latest = (await get(logged_in, wid))["latest"]
    decision = Model(dict(action="submit", ref=latest, note="保留这一句"))
    assert await advance(settings, decision, clock=lambda: route.now)
    for packet in (revised.inputs[0], decision.inputs[0]):
        assert packet["要求"] == requirement and IDEA in str(packet)
        assert "上次主动等待" not in packet and "便笺写于" not in packet
        assert NOTE not in str(packet) and FIRST not in str(packet)
    assert decision.inputs[0]["已读回的最新稿"]["body"] == LAST
    assert (await get(logged_in, wid))["state"] == "completed"


async def test_an_owner_task_keeps_its_existing_write_protocol(logged_in, route, yesterday):
    settings = worker.get_settings()
    wid = (await post(logged_in, {"objective": "整理两段文字"}))["id"]
    author = Model(dict(action="write", text=FIRST))
    assert await advance(settings, author, clock=lambda: route.now)
    assert "私人创作" not in author.inputs[0]
    first = (await get(logged_in, wid))["latest"]
    assert first
    edit = Model(dict(action="write", ref=first, target="杯子", occurrence=1, text=LAST))
    assert await advance(settings, edit, clock=lambda: route.now)
    assert (await get(logged_in, wid))["latest"] == first
    assert (await get(logged_in, wid, "/events"))[-1]["kind"] == "invalid"
    assert await advance(settings, Model(dict(action="write", text=LAST)), clock=lambda: route.now)
    last = (await get(logged_in, wid))["latest"]
    assert last != first and (await get(logged_in, wid, f"/artifacts/{last}"))["body"] == LAST


@pytest.mark.parametrize("case", [
    "new_ending", "stale", "missing", "ambiguous", "mixed", "withdrawn", "too_long", "long_anchor", "unchanged",
    "third", "no_such_occurrence", "boolean", "long_mismatch", "no_anchor", "folded_line", "short_repeats",
])
async def test_rewrite_only_the_chosen_ending_of_a_verified_private_draft(logged_in, route, yesterday, case):
    settings = worker.get_settings()
    await _choose(logged_in, route, {"action": "work", "ref": "m1"})
    work = await _one_work()
    prefix = "# 窗前的杯子\n\n他把杯子搁在窗前。  \n风停了。\n\n"
    original = prefix + FIRST + ("风又起了。" * 19 if case.startswith("long_") else "")
    if case == "folded_line":
        original += "  \n雨停了。"
    if case == "stale":
        assert await advance(settings, Model(dict(action="write", text=FIRST)), clock=lambda: route.now)
        previous = (await get(logged_in, work.id))["latest"]
    assert await advance(settings, Model(dict(action="write", text=original)), clock=lambda: route.now)
    base = (await get(logged_in, work.id))["latest"]
    route.now += timedelta(days=1)
    change = dict(action="write", ref=base, target="杯子以为", note=NOTE)
    if case == "stale":
        change["ref"] = previous
    if case == "missing":
        change["target"] = "不存在的原句"
    if case == "folded_line":
        change["target"] = FIRST + "  雨停了。"
    if case == "short_repeats":
        change["target"] = "杯子，雨停了。"
    if case.startswith("long_"):
        change["target"] = original[len(prefix):]
        if case == "long_mismatch":
            change["target"] += "其实没有这一句"
    if case in {"ambiguous", "third", "no_such_occurrence"}:
        change["target"] = "杯子"
    if case == "no_such_occurrence":
        change["occurrence"] = 4
    if case == "boolean":
        change["occurrence"] = True
    if case == "no_anchor":
        del change["target"]
        change["occurrence"] = 1
    if case == "mixed":
        change["text"] = "不应覆盖全文或直接拼接"
    review = Model(change)
    assert await advance(settings, review, clock=lambda: route.now)
    assert review.inputs[0]["已读回的最新稿"]["body"] == original
    assert (await get(logged_in, work.id))["latest"] == base
    event = (await get(logged_in, work.id, "/events"))[-1]
    if case == "folded_line":
        assert event["kind"] == "invalid" and FIRST[:-1] not in str(event)
        progress = (await _one_work()).progress
        assert "draft_request" not in progress and FIRST[:-1] not in str(progress["observation"])
        retry = Model({**change, "target": FIRST[:-1]})
        assert await advance(settings, retry, clock=lambda: route.now)
        assert retry.inputs[0]["上一步观察"]["可核对的起点"] == {"ref": base, "target": FIRST[:-1]}
        assert "可核对的起点" in retry.rules[0] and "原样填回" in retry.rules[0]
        event = (await get(logged_in, work.id, "/events"))[-1]
    if case == "third":
        assert event["kind"] == "invalid"
        retry = Model({**change, "occurrence": 3})
        assert await advance(settings, retry, clock=lambda: route.now)
        reason = retry.inputs[0]["上一步观察"]["error"]
        assert "occurrence" in reason and "3" in reason and "杯子" not in reason
        event = (await get(logged_in, work.id, "/events"))[-1]
    if case in {
        "stale", "missing", "ambiguous", "mixed", "no_such_occurrence", "boolean", "long_mismatch",
        "no_anchor", "short_repeats",
    }:
        assert event["kind"] == "invalid"
        assert "draft_request" not in (await _one_work()).progress
        retry = Model(dict(action="submit", ref=base, note="先留下原稿"))
        assert await advance(settings, retry, clock=lambda: route.now)
        assert retry.inputs[0]["已读回的最新稿"]["body"] == original
        assert retry.inputs[0]["上一步观察"]["error"]
        if case == "long_mismatch":
            assert change["target"] not in retry.inputs[0]["上一步观察"]["error"]
            assert retry.inputs[0]["上一步观察"]["可核对的起点"] == {"ref": base, "target": FIRST[:-1]}
        else:
            assert "可核对的起点" not in retry.inputs[0]["上一步观察"]
            assert "可核对的起点" not in retry.rules[0]
        assert (await _one_work()).state == "completed"
        return
    assert event["kind"] == "draft_requested"
    assert "杯子以为" not in str((await _one_work()).progress["draft_request"])

    class Ending:
        async def stream(self, config, *, messages, recheck_authorization, **kwargs):
            await recheck_authorization()
            packet = json.loads(messages[-1].content)
            assert "动作" not in packet and "只输出新结尾" in messages[0].content
            assert "可核对的起点" not in str(packet)
            assert packet["已读回的最新稿"] == {
                "ref": base, "自动保留的前文": prefix, "待替换的结尾": original[len(prefix):],
            }
            if case == "withdrawn":
                await _erase(logged_in, route, yesterday)
            text = LAST if case != "too_long" else "字" * (16001 - len(prefix))
            if case == "unchanged":
                text = FIRST
            yield ModelChunk(delta=text, done=True, finish_reason="stop"), StreamOutcome()

    assert await advance(settings, Ending(), clock=lambda: route.now)
    work = await _one_work()
    if case in {"withdrawn", "too_long"}:
        assert work.state == ("blocked" if case == "withdrawn" else "ready")
        async with session_scope() as db:
            assert list(await db.scalars(select(WorkEvent.seq).where(WorkEvent.kind == "artifact"))) == [base]
        return
    latest = (await get(logged_in, work.id))["latest"]
    if case == "unchanged":
        assert latest == base
        assert (await get(logged_in, work.id, "/events"))[-1]["kind"] == "draft_unchanged"
        keep = Model(dict(action="submit", ref=base, note="还是保留这一版"))
        assert await advance(settings, keep, clock=lambda: route.now)
        assert keep.inputs[0]["上一步观察"]["稿号"] == base
        assert "上次" in keep.rules[0] and "相同" in keep.rules[0]
        kinds = [event["kind"] for event in await get(logged_in, work.id, "/events")]
        assert kinds.count("artifact") == 1 and kinds[-1] == "verified"
        return
    assert latest != base
    assert (await get(logged_in, work.id, f"/artifacts/{base}"))["body"] == original
    updated = await get(logged_in, work.id, f"/artifacts/{latest}")
    assert updated["base"] == base and updated["body"] == prefix + LAST
    finish = Model(dict(action="submit", ref=latest, note="保留原先的开头"))
    assert await advance(settings, finish, clock=lambda: route.now)
    assert finish.inputs[0]["已读回的最新稿"]["body"] == prefix + LAST
    assert (await _one_work()).state == "completed"


@pytest.mark.parametrize("when", ["before_send", "returning"])
async def test_recovered_older_head_cannot_receive_a_newer_drafts_ending(logged_in, route, yesterday, when):
    settings = worker.get_settings()
    await _choose(logged_in, route, {"action": "work", "ref": "m1"})
    wid = (await _one_work()).id
    versions = []
    for body in (FIRST, "窗前有一只杯子。\n\n" + FIRST):
        assert await advance(settings, Model(dict(action="write", text=body)), clock=lambda: route.now)
        versions.append((await get(logged_in, wid))["latest"])
    change = Model(dict(action="write", ref=versions[-1], target=FIRST))
    assert await advance(settings, change, clock=lambda: route.now)
    sent = []

    class Changed:
        async def stream(self, config, *, messages, recheck_authorization, **kwargs):
            async def restore():
                async with session_scope() as db:
                    row = await db.get_one(WorkRow, wid, with_for_update=True)
                    row.progress = {**row.progress, "latest": versions[0]}

            if when == "before_send":
                await restore()
            await recheck_authorization()
            sent.append(messages)
            if when == "returning":
                await restore()
            yield ModelChunk(delta=LAST, done=True, finish_reason="stop"), StreamOutcome()

    assert await advance(settings, Changed(), clock=lambda: route.now)
    assert len(sent) == int(when == "returning")
    assert (await get(logged_in, wid))["latest"] == versions[0]
    history = [e["kind"] for e in await get(logged_in, wid, "/events")]
    assert history.count("artifact") == 2 and history[-1] == "outdated"
    assert not await advance(settings, Model(), clock=lambda: route.now)
    assert (await _one_work()).state == "review"
