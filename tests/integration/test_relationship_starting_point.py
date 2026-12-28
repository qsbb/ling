"""A revisable reading of an authored starting point has its own, local sources."""

import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import (
    Message,
    PromptSnapshot,
    RelationshipEvent,
    RelationshipSetting,
    Window,
    utcnow,
)
from ling.kernel import exchange_reflection, relationship_review
from ling.kernel.autonomy import AutonomyTurnService, make_situation_reader
from ling.kernel.pending_reply import pending_sources_current
from ling.kernel.relationship_reappraisal import parse
from ling.ports.config import MemoryPolicy
from tests.integration.test_autonomy_choice import _Config, _private
from tests.integration.test_exchange_reflection import (
    OTHER,
    SUBJECT,
    VIEW,
    configure,
    current_note,
    drain,
    extract,
    status,
)
from tests.integration.test_exchange_reflection import exchange as exchange  # noqa: F401
from tests.integration.test_group_participation_acceptance import MENTION, PASS
from tests.integration.test_group_participation_acceptance import room as room  # noqa: F401
from tests.integration.test_group_participation_reflection import MESSAGE, _configure, _drain
from tests.integration.test_memory_pipeline import _send
from tests.integration.test_relationship_revisions import _choice_prompt
from tests.integration.test_relationship_settings import (
    BASE,
    COLLECTIVE,
    GROUPS,
    IMPRESSION,
    RELATION,
    save,
)

pytestmark = pytest.mark.w0_web
VIEWS = "/v1/relationship/reflections/"


async def choose(env, window, model):
    async with session_scope() as db:
        service = AutonomyTurnService(
            router=model, config_reader=_Config(),
            situation_reader=make_situation_reader(
                db, actor_id=env.settings.actor_id, window_id=window, subject_id=env.subject_id,
                persona_id=env.settings.persona_id,
            ),
        )
        return (await service.choose(_private(), text="又写了几行")).decision.value


@pytest.mark.parametrize("fenced", [False, True])
async def test_initial_impression_can_change_the_next_decision_without_becoming_a_fact(exchange, fenced):
    env, window, model = exchange
    if fenced:
        model.answers = ['```json\n{"relationship":{"view":"' + VIEW + '"}}\n```']
    await configure(env, "explicit")
    url = BASE + "person/" + env.subject_id
    preset = (await save(env.client, url, RELATION, IMPRESSION)).json()
    assert await choose(env, window, model) == "reply"
    packet = await extract(env, window)
    await drain()
    assert await choose(env, window, model) == "silence"
    [facts] = [p for role, p in model.prompts if role == "memory.extract"]
    [reflection] = [p for role, p in model.prompts if role == "reflection"]
    assert RELATION in reflection and IMPRESSION in reflection and SUBJECT in reflection
    assert model.reply not in reflection
    assert RELATION not in facts and IMPRESSION not in facts and model.reply not in facts
    assert (await env.client.get(url)).json() == preset
    response = await env.client.get(VIEWS + window)
    assert response.headers["cache-control"] == "no-store"
    detail = response.json()
    current = detail["current"]
    assert current["starting_point"]["relationship"] == RELATION
    assert current["starting_point"]["impression"] == IMPRESSION
    assert VIEW in str(current["starting_point"]["nodes"])
    assert [e["text"] for e in current["evidence"]] == [SUBJECT]
    async with session_scope() as db:
        row = (await db.scalars(select(RelationshipEvent).where(
            RelationshipEvent.kind == "personal_reappraisal",
        ))).one()
        setting = (await db.scalars(select(RelationshipSetting))).one()
        assert row.weight == 0 and row.turn_id == packet["turn_id"]
        assert f"setting:{setting.revision}" in row.source_event_ids
        assert RELATION not in str(row.source_event_ids)

    model.prompts.clear()
    await _send(env.client, window, "我想让你听听新写的一段。")
    assert any(VIEW in p and RELATION in p for role, p in model.prompts if role.startswith("dialogue"))
    assert any(model.reply in p for role, p in model.prompts if role.startswith("dialogue"))
    async with session_scope() as db:
        reply = await db.scalar(select(Message).where(
            Message.window_id == window, Message.role == "actor",
        ).order_by(Message.sequence.desc()))
        assert reply and reply.text == "好呀，你念。"
        snapshot = await db.scalar(select(PromptSnapshot.payload).where(PromptSnapshot.message_id == reply.id))
        raw = json.dumps(snapshot, ensure_ascii=False)
        assert snapshot and RELATION not in raw and VIEW not in raw
    other = (await env.client.post("/v1/sessions", json={"title": "另一处"})).json()["session_id"]
    model.prompts.clear()
    await _send(env.client, other, "我想让你听听这段文字。")
    assert any(RELATION in p for _, p in model.prompts)
    assert all(VIEW not in p for _, p in model.prompts)


async def test_ordinary_extraction_can_change_a_view_without_a_separate_review(exchange):
    env, window, model = exchange
    await configure(env, "follow", limit=0)
    url = BASE + "person/" + env.subject_id
    original = (await save(env.client, url, RELATION, IMPRESSION)).json()
    text = "好，我先停下。你想自己歇会儿就歇会儿。"
    await extract(env, window, text)
    [prompt] = [p for role, p in model.prompts if role == "memory.extract"]
    assert "看法里的“我”指角色自己" in prompt and "“用户说”里的“我”指对方" in prompt
    assert text in prompt and model.reply not in prompt
    assert RELATION not in prompt and IMPRESSION not in prompt
    assert OTHER in await current_note(env, window)
    assert not await worker.claim_next_outbox_event(only_topic=exchange_reflection.TOPIC)
    assert (await env.client.get(url)).json() == original
    await _send(env.client, window, "明天要一起排戏吗？")
    assert any(OTHER in p for role, p in model.prompts if role.startswith("dialogue"))


@pytest.mark.parametrize("operation", ["edit", "clear", "forget", "clear_view"])
async def test_independent_understanding_and_starting_point_have_separate_lifetimes(exchange, monkeypatch, operation):
    env, window, model = exchange
    await configure(env, "follow")
    url, view = BASE + "person/" + env.subject_id, VIEWS + window
    first = (await save(env.client, url, RELATION, IMPRESSION)).json()
    packet = await extract(env, window)
    assert OTHER in await current_note(env, window)
    [facts] = [p for role, p in model.prompts if role == "memory.extract"]
    assert RELATION not in facts and IMPRESSION not in facts
    await worker.handle_memory_extract(packet)
    payload, [prompt] = await _drain(monkeypatch, {"relationship": VIEW})
    assert RELATION in prompt and OTHER in prompt and SUBJECT in prompt and RELATION not in str(payload)
    assert not await worker.claim_next_outbox_event(only_topic=exchange_reflection.TOPIC)
    assert (await save(env.client, url, RELATION, IMPRESSION)).json() == first
    detail = (await env.client.get(view)).json()["current"]
    assert VIEW in str(detail["starting_point"]) and OTHER in str(detail["nodes"])
    assert await choose(env, window, model) == "silence"
    await _send(env.client, window, "想让你听听最后的结尾。")
    async with session_scope() as db:
        last = await db.scalar(select(Message).where(
            Message.window_id == window, Message.role == "actor",
        ).order_by(Message.sequence.desc()))
        assert await pending_sources_current(db, window, last.id, env.subject_id, tuple(last.context_sources), None)
    params = {"revision": detail["revision"]}
    if operation in ("edit", "clear"):
        updated = await save(env.client, url, "已更正" if operation == "edit" else "")
        assert updated.status_code == 200
        assert OTHER in await current_note(env, window)
        assert VIEW not in str((await env.client.get(view)).json())
        assert (await save(env.client, url, RELATION, IMPRESSION)).json()["revision"] != first["revision"]
    elif operation == "forget":
        msg = detail["evidence"][0]["message_id"]
        assert (await env.client.delete(view + "/sources/" + msg, params=params)).status_code == 200
        assert (await env.client.get(url)).json() == first
        assert (await env.client.get(view)).status_code == 404
    else:
        assert (await env.client.delete(view, params=params)).status_code == 200
        assert (await env.client.get(url)).json() == first
        assert (await env.client.get(view)).status_code == 404
    async with session_scope() as db:
        assert not await pending_sources_current(db, window, last.id, env.subject_id, tuple(last.context_sources), None)
        row = (await db.scalars(select(RelationshipEvent).where(
            RelationshipEvent.kind == "personal_reappraisal",
        ))).one()
        assert row.note is None
    model.prompts.clear()
    assert await choose(env, window, model) == "reply"
    assert VIEW not in str(model.prompts)


@pytest.mark.parametrize("change", ["edit", "recall", "seal"])
async def test_reappraisal_in_flight_is_discarded_after_author_or_source_changes(exchange, change):
    from ling.domains.awareness.service import AwarenessService, IsolationMode

    env, window, model = exchange
    await configure(env, "explicit")
    url = BASE + "person/" + env.subject_id
    await save(env.client, url, RELATION)
    packet = await extract(env, window)
    model.resume.clear()
    pending = asyncio.create_task(drain())
    try:
        await asyncio.wait_for(model.read.wait(), 10)
        assert RELATION in model.prompts[-1][1]
        if change == "edit":
            assert (await asyncio.wait_for(save(env.client, url, "已更正"), 5)).status_code == 200
        else:
            async with session_scope() as db:
                if change == "seal":
                    await AwarenessService(db).set_mode(env.subject_id, IsolationMode.sealed)
                else:
                    message = await db.scalar(select(Message).where(
                        Message.turn_id == packet["turn_id"], Message.role == "user",
                    ))
                    message.recalled_at = utcnow()
    finally:
        model.resume.set()
        await pending
    assert await status(packet["turn_id"]) == "stale"
    assert (await env.client.get(VIEWS + window)).status_code == 404


async def test_newer_revision_keeps_its_lineage_and_does_not_resurrect_an_old_guess(exchange):
    env, window, model = exchange
    await configure(env, "explicit")
    await save(env.client, BASE + "person/" + env.subject_id, RELATION)
    first = await extract(env, window)
    await drain()
    revised = "他今天愿意听我的修改建议，但未必每次都要。"
    model.answers = [{"relationship": {"view": revised, "change": "他这次明确说想听意见"}}]
    await extract(env, window, "这次可以帮我想想结尾吗？")
    await drain()
    [_, second] = [p for role, p in model.prompts if role == "reflection"]
    assert VIEW in second and RELATION in second
    detail = (await env.client.get(VIEWS + window)).json()
    assert revised in str(detail["current"]["starting_point"])
    assert VIEW in str(detail["history"][0]["starting_point"])
    assert len(detail["current"]["evidence"]) == 2
    async with session_scope() as db:
        source = await db.scalar(select(Message).where(Message.turn_id == first["turn_id"], Message.role == "user"))
        source.retracted_at = utcnow()
    assert (await env.client.get(VIEWS + window)).status_code == 404
    model.prompts.clear()
    assert await choose(env, window, model) == "reply"
    assert VIEW not in str(model.prompts) and revised not in str(model.prompts)


async def test_observed_silence_is_not_an_invented_reply(exchange):
    env, window, model = exchange
    await configure(env, "explicit")
    await save(env.client, BASE + "person/" + env.subject_id, RELATION)
    model.silent = True
    await _send(env.client, window, SUBJECT)
    await drain()
    [prompt] = [p for role, p in model.prompts if role == "reflection"]
    assert "选择沉默" in prompt and RELATION in prompt and SUBJECT in prompt and model.reply not in prompt
    assert VIEW in str((await env.client.get(VIEWS + window)).json()["current"]["starting_point"])

    # After the idle gap a new message can bring the two people together
    # again. Keep the role's reading without replaying last night's dialogue.
    async with session_scope() as db:
        source = (await db.scalars(select(Message).where(
            Message.window_id == window, Message.role == "user",
        ))).one()
        source.created_at -= timedelta(hours=11)
    model.silent = False
    model.prompts.clear()
    await _send(env.client, window, "早上好，想让你听听新写的一段。")
    [dialogue] = [p for role, p in model.prompts if role == "dialogue.fast"]
    assert VIEW in dialogue and RELATION in dialogue
    assert SUBJECT not in dialogue and model.reply not in dialogue


async def test_group_reappraisal_only_applies_to_this_receiving_group(room, monkeypatch):
    await _configure(room)
    assert (await room.offer(83211, "还有人在吗？"))["decision"] == "deferred_attention"
    env = room.env
    wid = (await env.client.get(GROUPS)).json()["items"][0]["id"]
    assert (await save(env.client, BASE + "group/" + wid, COLLECTIVE)).status_code == 200
    assert (await save(env.client, BASE + "person/" + env.subject_id, RELATION)).status_code == 200
    await room.choose(83212, MENTION + MESSAGE, PASS)
    payload, [prompt] = await _drain(monkeypatch, {"group_relationship": VIEW})
    assert COLLECTIVE in prompt and MESSAGE in prompt and RELATION not in prompt
    assert "选择沉默" in prompt and not room.peer.attempts
    assert COLLECTIVE not in str(payload)
    sid = payload["subject_id"]
    async with session_scope() as db:
        row = (await db.scalars(select(RelationshipEvent).where(
            RelationshipEvent.kind.in_(("personal_reappraisal", "group_reappraisal")),
        ))).one()
        assert row.kind == "group_reappraisal" and row.subject_id == wid and row.weight == 0
        person, group = await relationship_review.choice_notes(
            db, window_id=wid, actor_id=env.settings.actor_id, subject_id=sid,
            group_policy=MemoryPolicy(), persona_id=env.settings.persona_id,
        )
        assert VIEW not in person and VIEW in group
        window = await db.get_one(Window, wid)
        assert window.visibility == "group_scope"
    assert VIEW in await _choice_prompt(env, wid, sid)
    await room.offer(83213, "另一组也在", group="100200399")
    other = next(g["id"] for g in (await env.client.get(GROUPS)).json()["items"] if g["id"] != wid)
    assert VIEW not in await _choice_prompt(env, other, sid)
    detail = (await env.client.get(VIEWS + wid)).json()
    assert COLLECTIVE in str(detail) and RELATION not in str(detail)
    assert (await save(env.client, BASE + "group/" + wid)).status_code == 200
    assert VIEW not in await _choice_prompt(env, wid, sid)


def test_observation_does_not_select_its_own_audience_permissions_or_habit():
    assert not parse({"group_relationship": "大概如此"}, group=False)
    assert not parse({"relationship": "大概如此"}, group=True)
    for field in ("subject_id", "permissions", "trust_level", "persona_id", "owner", "habit"):
        assert not parse({"relationship": {field: "更改", "view": "猜想", "change": "仍有疑问"}}, group=False)
    assert parse({"relationship": {"view": "我愿意再了解", "uncertainty": "还不确定"}}, group=False)
    assert parse({"group_relationship": {}}, group=True)


@pytest.mark.parametrize("mode", ["follow", "explicit", "disabled"])
async def test_setting_cannot_bypass_the_reflection_budget_or_enable_a_disabled_model(exchange, mode):
    env, window, model = exchange
    await configure(env, mode, limit=0)
    await save(env.client, BASE + "person/" + env.subject_id, RELATION)
    await extract(env, window)
    assert not await worker.claim_next_outbox_event(only_topic=exchange_reflection.TOPIC)
    assert not any(role == "reflection" for role, _ in model.prompts)
    assert not any(RELATION in p for role, p in model.prompts if role == "memory.extract")
    assert bool(await current_note(env, window)) == (mode == "follow")


async def test_late_review_cannot_overwrite_a_newer_correction(exchange):
    env, window, model = exchange
    await configure(env, "explicit")
    await save(env.client, BASE + "person/" + env.subject_id, RELATION)
    first = await extract(env, window, "今天可以提建议。")
    delayed = await worker.claim_next_outbox_event(only_topic=exchange_reflection.TOPIC)
    assert delayed and delayed.payload["turn_id"] == first["turn_id"]
    newer = "今天先听他读完，不急着提意见。"
    model.answers = [{"relationship": newer}, {"relationship": "今天可以提意见"}]
    second = await extract(env, window, "改主意了，今天就先听我读吧。")
    late = await drain()
    assert late.payload["turn_id"] == second["turn_id"]
    assert await worker._run_claim(delayed)
    assert await status(first["turn_id"]) == "stale"
    current = (await env.client.get(VIEWS + window)).json()["current"]
    assert newer in str(current["starting_point"])
    assert len([p for role, p in model.prompts if role == "reflection"]) == 1


async def test_stale_preset_is_checked_after_waiting_for_generation_capacity(exchange, monkeypatch):
    env, window, _ = exchange
    await configure(env, "explicit")
    url = BASE + "person/" + env.subject_id
    await save(env.client, url, RELATION)
    packet = await extract(env, window)
    sent = []

    class Delayed:
        async def stream(self, config, *, profile, recheck_authorization, **kwargs):
            assert profile == "reflection"
            assert (await save(env.client, url)).status_code == 200
            await recheck_authorization()
            sent.append(profile)
            yield None

    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Delayed())
    await drain()
    assert not sent and await status(packet["turn_id"]) == "stale"
    assert (await env.client.get(VIEWS + window)).status_code == 404


async def test_two_members_share_only_their_group_setting_and_a_late_edit_cancels_the_result(room, monkeypatch):
    from ling.infra.models import Subject
    from ling.models.router import StreamOutcome
    from ling.ports.model import ModelChunk
    from tests.integration.test_onebot_loop import GROUP, _event_body, _post

    await _configure(room)
    env = room.env

    async def another_member(mid, text):
        reply = await _post(env, _event_body(
            message_id=mid, message_type="group", sub_type="normal", group_id=int(GROUP),
            user_id=30003, message=text, raw_message=text,
        ))
        assert reply.status_code == 200 and reply.json()["accepted"]

    intro = "我把另一版也带来了。"
    await another_member(83231, intro)
    async with session_scope() as db:
        person = await db.scalar(select(Subject).join(
            Message, Message.sender_subject_id == Subject.id,
        ).where(Message.text == intro))
        assert person and person.id != env.subject_id
        # Both participants are allowed long-term observations for this fixture.
        person.trust_level = "known"
        second = person.id
    wid = (await env.client.get(GROUPS)).json()["items"][0]["id"]
    url = BASE + "group/" + wid
    for subject, text in ((env.subject_id, RELATION), (second, IMPRESSION)):
        assert (await save(env.client, BASE + "person/" + subject, text)).status_code == 200
    assert (await save(env.client, url, COLLECTIVE)).status_code == 200
    _, first_prompt = await room.choose(83232, MENTION + MESSAGE, PASS)
    updated = "本群如今常讨论小家电。"
    review_prompts = []

    class ReviseDuringReview:
        async def stream(self, config, *, profile, messages, **kwargs):
            assert profile == "reflection"
            review_prompts.append("".join(m.content for m in messages))
            assert (await asyncio.wait_for(save(env.client, url, updated), 5)).status_code == 200
            answer = json.dumps({"group_relationship": VIEW})
            yield ModelChunk(delta=answer, done=True, finish_reason="stop"), StreamOutcome(text=answer)

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_MEMORY_ROUTER", ReviseDuringReview())
        original = await drain()
    assert await status(original.payload["turn_id"]) == "stale"
    assert (await env.client.get(VIEWS + wid)).status_code == 404
    assert COLLECTIVE in first_prompt and COLLECTIVE in review_prompts[0]
    room.answer = PASS
    await another_member(83233, MENTION + "今天要在这里试新型号吗？")
    payload, [new_prompt] = await _drain(monkeypatch, {"group_relationship": "我想听大家各自的使用场景。"})
    assert payload["subject_id"] == second
    assert updated in new_prompt and COLLECTIVE not in new_prompt and VIEW not in new_prompt
    all_prompts = first_prompt + review_prompts[0] + room.choices[-1] + new_prompt
    assert RELATION not in all_prompts and IMPRESSION not in all_prompts
    for person_id in (env.subject_id, second):
        choice = await _choice_prompt(env, wid, person_id)
        assert "我想听大家各自的使用场景" in choice
        assert IMPRESSION not in choice and RELATION not in choice and VIEW not in choice
