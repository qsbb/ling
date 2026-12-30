"""Two proved requests can share an interval without sharing delivery state."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import event, select

from ling import worker
from ling.domains.agenda import observation_sources as agenda_observation
from ling.domains.agenda.contacts import contact_need_ref
from ling.domains.agenda.observation import Observation, ObservedFact, OfferedFact
from ling.domains.conversation.service import ConversationService
from ling.infra.db import session_scope
from ling.infra.models import DayPlanRow, Message, ProactiveOpportunity, ScheduleSegmentRow
from ling.kernel import scheduled_contact
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_life_schedule_worker import ACTOR, TOMORROW
from tests.integration.test_scheduled_contact import (
    EVENING,
    START,
    _clock,
    _prepare,
    _sent,
    contact_material,
)

pytestmark = pytest.mark.w0_web
OFFER = "我有两件漆器的旧工具，欢迎在今晚的空档来问我"
MOTIVE = "甲私聊秘密的独立内在需求，不可成为给乙说话的材料"
UNREAD = "这条新消息不能进入任何草稿输入"


class ContactRouter:
    def __init__(self, on_decision=None):
        self.requests = []
        self.on_decision = on_decision

    async def stream(self, _config, *, messages, profile, tools=(), allow_fallback=False, **_kwargs):
        context = contact_material(messages)
        if context is None:
            assert profile == "dialogue.fast" and tools == () and not allow_fallback
            context = json.loads(messages[-1].content)
        else:
            assert not tools and not any(m.role == "user" for m in messages)
        self.requests.append(context if context.get("mode") == "contact" else [m.content for m in messages])
        if context.get("mode") == "contact":
            assert context["releasable_topic"]["text"] == OFFER
            result = {"decision": "draft", "ref": "c1", "topic": "s1"}
            if self.on_decision is not None:
                await self.on_decision()
        else:
            result = "想问问你用漆针时会注意什么。"
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        yield ModelChunk(delta=text), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=text)


async def _request_env(logged_in, monkeypatch):
    await _prepare(logged_in, monkeypatch)
    effective = replace(logged_in.settings, autonomous_life_enabled=True)
    monkeypatch.setattr(worker, "get_settings", lambda: effective)
    monkeypatch.setattr(scheduled_contact, "get_settings", lambda: effective)

    async def observe(_db, *, audience="actor", **_kwargs):
        assert audience == "actor"
        facts = tuple(
            ObservedFact(f"f{num}", "project", OfferedFact(
                key=f"repair.{num}", actor_id=ACTOR, kind="activity", revision="1", text=MOTIVE,
            ))
            for num in (1, 2)
        )
        return Observation(facts=facts, stamp="only-actor")

    monkeypatch.setattr(agenda_observation, "observe_agenda", observe)
    async with session_scope() as db:
        db.add(DayPlanRow(
            id="life-request-plan", actor_id=ACTOR, plan_day=TOMORROW, revision=1, state="ready",
            timezone="Asia/Shanghai", window_start_at=START - timedelta(hours=6),
            window_end_at=START + timedelta(hours=18),
        ))
        await db.flush()
        msg = await db.scalar(select(Message).where(Message.window_id == "b", Message.role == "user"))
        assert msg is not None
        msg.attention_state, msg.seen_at, msg.text = "seen", EVENING, OFFER
        await db.flush()
        return effective, msg.id


async def _choose(db, settings, alias="f1"):
    planning = await scheduled_contact.planning_reader(db, ACTOR, settings)(
        TOMORROW, EVENING, False, target_subject_id="friend",
    )
    assert planning.strict_contact
    assert planning.snapshot()["topics"] == {"t1": {
        "to": "p1", "speaker": "p1", "said_at": "2026-11-08T20:05:00+08:00", "text": OFFER,
    }}
    raw = {"kind": "social", "contact": {"to": "p1", "about": "t1"}}
    request = planning.contact(raw, MOTIVE, need_ref=contact_need_ref(planning, alias))
    assert request is not None and planning.register_window
    return planning, request


async def _register(db, settings, alias="f1", plan_id="life-request-plan", start=START):
    planning, request = await _choose(db, settings, alias)
    action_id = await planning.register_window(
        start, start + timedelta(minutes=20), request, plan_id=plan_id, revision=1,
    )
    assert action_id
    return action_id


async def test_same_recipient_same_time_two_needs_and_revision_stable(logged_in, monkeypatch):
    settings, _ = await _request_env(logged_in, monkeypatch)
    async with session_scope() as db:
        a = await _register(db, settings)
        b = await _register(db, settings, "f2")
        assert a != b
        assert a == await _register(db, settings)
        assert await db.scalar(select(ScheduleSegmentRow.id)) is None
        plan = await db.get(DayPlanRow, "life-request-plan")
        plan.revision = 2
        await db.flush()
        planning, request = await _choose(db, settings)
        assert a == await planning.register_window(
            START, START + timedelta(minutes=20), request, plan_id=plan.id, revision=2,
        )
        assert await scheduled_contact.edit_planned_window(
            db, actor_id=ACTOR, action_id=a, now=EVENING,
            start=START + timedelta(hours=1), end=START + timedelta(hours=2),
        )
        row_a = await db.get(ProactiveOpportunity, a)
        row_b = await db.get(ProactiveOpportunity, b)
        assert row_a.not_before == START + timedelta(hours=1) and row_b.not_before == START


@pytest.mark.parametrize("word", ["message", "facts", "漆器", "漆针"])
async def test_topic_boundary_applies_to_the_contact_not_serialized_identifiers(logged_in, monkeypatch, word):
    from ling.domains.relationship.preferences import save_preference

    settings, _ = await _request_env(logged_in, monkeypatch)
    async with session_scope() as db:
        oid = await _register(db, settings)
        await save_preference(
            db, actor_id=ACTOR, subject_id="friend", scope="private", kind="boundary",
            text=word, state="active", proactive_only=True,
        )
        row = await db.get_one(ProactiveOpportunity, oid)
        if word.isascii():
            assert word in row.reason and word not in OFFER
    router = ContactRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    if word == "漆器":
        assert not router.requests and not await _sent()
    elif word == "漆针":
        assert router.requests and not await _sent()
    else:
        assert len(router.requests) == 2 and await _sent() == [("b", "想问问你用漆针时会注意什么。")]


@pytest.mark.parametrize("window", [None, 16384, 2800])
async def test_contact_prices_the_final_request_and_preserves_the_live_need(logged_in, monkeypatch, window):
    from ling.domains.agenda.observation import (
        ObservationRegistry,
        ObservationSource,
        ObserveRequest,
    )
    from ling.models.request_limits import estimate_input_tokens
    from ling.ports.config import ProfileBinding, ProviderModel
    from ling.settings.service import ConfigService
    from tests.integration.test_life_schedule_worker import _usable_config

    settings, _ = await _request_env(logged_in, monkeypatch)
    async with session_scope() as db:
        await _register(db, settings)
    labels = [f"日记{i}：" + "在街角听雨，看树上的小鸟。" * 19 for i in range(9)]
    original = "当初想了解漆针的私人需要还在。" + "这是我自己的顾虑。" * 27
    pending = "另一个操作的结果还没有确定"
    cfg = _usable_config()
    provider = replace(cfg.providers["fake-main"], models=(ProviderModel("plan-lite", context_window_tokens=window),))
    cfg = replace(cfg, providers={"fake-main": provider}, profiles={
        **cfg.profiles, "dialogue.fast": ProfileBinding("dialogue.fast", "fake-main", "plan-lite"),
    })
    original_config = ConfigService.effective

    async def effective(self):
        base = await original_config(self)
        return replace(base, profiles=cfg.profiles, providers=cfg.providers, test_mode=True)

    monkeypatch.setattr(ConfigService, "effective", effective)

    async def read(q):
        return [
            OfferedFact("pending", ACTOR, "操作回执", "1", text=pending, required=True),
            *(OfferedFact(f"memo.{i}", ACTOR, "私人手记", "1", text=label, observed_at=q.now)
              for i, label in enumerate(labels)),
            OfferedFact("repair.1", ACTOR, "activity", "1", text=original),
        ]

    registry = ObservationRegistry([ObservationSource("project", "自己的打算", read)])

    async def observe(_db, *, actor_id, mode, now, timezone, scope_start, scope_end, subject_id,
                      budget, audience, **_kwargs):
        assert audience == "actor" and mode == "contact"
        return await registry.observe(ObserveRequest(
            actor_id, mode, now, timezone, scope_start, scope_end, subject_id=subject_id,
            budget=budget, strict_time=True,
        ))

    monkeypatch.setattr(agenda_observation, "observe_agenda", observe)

    class Capture(ContactRouter):
        async def stream(self, config, **kwargs):
            if not self.requests:
                self.size = estimate_input_tokens(kwargs["messages"])
            async for chunk in super().stream(config, **kwargs):
                yield chunk

    router = Capture()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    assert len(router.requests) == 2
    decision, wording = router.requests
    shown = {fact["text"] for fact in decision["facts"]}
    assert {pending, original} <= shown and decision["releasable_topic"]["text"] == OFFER
    if window == 2800:
        assert 0 < len(shown & set(labels)) < len(labels)
        assert router.size <= window * 3 // 4
    else:
        assert set(labels) <= shown
    assert OFFER in str(wording) and not any(s in str(wording) for s in (*labels, pending, original, MOTIVE))
    assert len(await _sent()) == 1


async def test_contact_uses_the_whole_offered_topic_through_both_model_calls(logged_in, monkeypatch):
    offer = OFFER + "，" + "旧工具留在工作室。" * 34 + "最后说一下，只聊漆针，不聊价格。"
    monkeypatch.setitem(globals(), "OFFER", offer)
    settings, _ = await _request_env(logged_in, monkeypatch)
    async with session_scope() as db:
        await _register(db, settings)
    router = ContactRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    decision, wording = router.requests
    said, now = "2026-11-08T20:05:00+08:00", "2026-11-09T10:00:00+08:00"
    assert decision["releasable_topic"] == {"id": "s1", "speaker": "对方", "said_at": said, "text": offer}
    assert decision["now"] == now and decision["scope"][0] == now
    material = json.loads(wording[-1].splitlines()[-1])
    assert material["对方在这段私聊里对我说过"] == {"当时": said, "原话": offer}
    assert material["现在"] == now and material["时间关系"] == "对方是昨天说的"
    assert MOTIVE not in str(wording) and len(await _sent()) == 1


@pytest.mark.parametrize("change", ["visible", "forgotten", "withdrawn", "edited"])
async def test_contact_reconsiders_the_offer_after_an_update_in_that_chat(logged_in, monkeypatch, change):
    settings, source_id = await _request_env(logged_in, monkeypatch)
    correction = "先前我说今晚可以。" * 32 + "刚拿到排班表，漆器改天再说。"
    async with session_scope() as db:
        action = await _register(db, settings)
        chat = ConversationService(db, actor_id=ACTOR)
        view = await chat.add_message("b", role="user", sender_subject_id="friend", text=correction)
        later = await db.get_one(Message, view.message_id)
        later.created_at = later.seen_at = START - timedelta(minutes=12)
        later.attention_state = "seen"
        if change == "forgotten":
            later.memory_hidden_at = START - timedelta(minutes=11)
        elif change == "withdrawn":
            later.recalled_at = START - timedelta(minutes=11)
        tail = await chat.add_message("b", role="user", sender_subject_id="friend", text="我找到最初的那句了")
        quoted = await db.get_one(Message, tail.message_id)
        quoted.reply_to_message_id = source_id
        quoted.created_at = quoted.seen_at = START - timedelta(minutes=10)
        quoted.attention_state = "seen"
    _clock(monkeypatch, START)
    if change == "edited":
        async with session_scope() as db:
            row = await db.get_one(ProactiveOpportunity, action)
            first = await scheduled_contact.scheduled_input(db, row, START)
            later = await db.get_one(Message, view.message_id)
            later.text = "刚拿到新排班表，今晚能聊了。"
            await db.flush()
            current = await scheduled_contact.scheduled_input(db, row, START)
            assert current.references != first.references
            assert later.text in str(current.decision_context)
            assert correction not in str(current.decision_context)
        return

    class CheckChangedPlans(ContactRouter):
        async def stream(self, *args, messages, **kwargs):
            if correction in messages[-1].content:
                self.requests.append(json.loads(messages[-1].content))
                text = json.dumps({"decision": "pass"})
                yield ModelChunk(delta=text), StreamOutcome()
                yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=text)
                return
            async for chunk in super().stream(*args, messages=messages, **kwargs):
                yield chunk

    router = CheckChangedPlans()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_scheduled_contact({})
    assert router.requests and "我找到最初的那句了" not in str(router.requests[0])
    assert router.requests[0]["releasable_topic"]["text"] == OFFER
    assert "甲私聊原文" not in str(router.requests)
    if change == "visible":
        assert correction in str(router.requests[0])
        assert len(router.requests) == 1 and not await _sent()
    else:
        assert correction not in str(router.requests)
        assert len(router.requests) == 2 and len(await _sent()) == 1


async def test_same_worker_checks_recipient_source_and_metadata_only_unread(logged_in, monkeypatch):
    settings, _ = await _request_env(logged_in, monkeypatch)
    async with session_scope() as db:
        a = await _register(db, settings)
        msg = await ConversationService(db, actor_id=ACTOR).add_message(
            "b", role="user", sender_subject_id="friend", text=UNREAD,
        )
        unread = await db.get(Message, msg.message_id)
        unread.created_at = START - timedelta(seconds=10)
        unread.attention_state = "unseen"
        unread.seen_at = None
    router = ContactRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    _clock(monkeypatch, START)
    queries = []
    async with session_scope() as db:
        sync_engine = db.bind.sync_engine

    def observe_sql(_conn, _cursor, statement, _params, _context, _many):
        if "count(*) FILTER" in statement and "messages.attention_state" in statement:
            queries.append(statement)

    event.listen(sync_engine, "before_cursor_execute", observe_sql)
    try:
        await worker.handle_scheduled_contact({})
    finally:
        event.remove(sync_engine, "before_cursor_execute", observe_sql)
    assert queries and all("messages.text" not in sql for sql in queries)
    assert not router.requests and not await _sent()
    async with session_scope() as db:
        row = await db.get(ProactiveOpportunity, a)
        unread = await db.get(Message, msg.message_id)
        assert row.state == "candidate" and row.draft_text is None
        assert unread.attention_state == "unseen" and unread.seen_at is None
        # The test models a separate normal attention turn; the worker does not open it.
        unread.attention_state, unread.seen_at = "seen", START + timedelta(minutes=1)
    _clock(monkeypatch, START + timedelta(minutes=10))
    await worker.handle_scheduled_contact({})
    internal, recipient = router.requests
    assert MOTIVE in str(internal) and OFFER in str(recipient)
    assert all(value not in str(recipient) for value in (MOTIVE, UNREAD, "甲私聊原文"))
    assert await _sent() == [("b", "想问问你用漆针时会注意什么。")]


async def test_private_need_alone_never_registers_and_lost_source_never_drafts(logged_in, monkeypatch):
    settings, topic_id = await _request_env(logged_in, monkeypatch)
    async with session_scope() as db:
        a = await _register(db, settings)
        source = await db.get(Message, topic_id)
        source.attention_state, source.seen_at = "unseen", None
        await db.flush()
        planning = await scheduled_contact.planning_reader(db, ACTOR, settings)(
            TOMORROW, EVENING, False, target_subject_id="friend",
        )
        assert not planning.snapshot()["topics"]
        for raw in (
            {"kind": "social", "contact": {"to": "p1"}},
            {"kind": "social", "contact": {"to": "p1", "about": "t1"}},
        ):
            with pytest.raises(ValueError):
                planning.contact(raw, MOTIVE, need_ref=contact_need_ref(planning, "f2"))
        assert list(await db.scalars(select(ProactiveOpportunity.id))) == [a]
        # Source no longer usable while remaining read; no transient unread explanation.
        source.attention_state, source.seen_at, source.text = "seen", EVENING, "被更正的话题"
    router = ContactRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    assert not router.requests and not await _sent()
    async with session_scope() as db:
        row = await db.get(ProactiveOpportunity, a)
        assert row.state == "rejected"


async def test_parallel_day_plans_get_one_live_request(logged_in, monkeypatch):
    settings, _ = await _request_env(logged_in, monkeypatch)
    async with session_scope() as db:
        db.add(DayPlanRow(
            id="parallel-plan", actor_id=ACTOR, plan_day=TOMORROW + timedelta(days=1), revision=1, state="ready",
            timezone="Asia/Shanghai", window_start_at=START + timedelta(hours=18),
            window_end_at=START + timedelta(hours=42),
        ))
    barrier = asyncio.Barrier(2)
    initial_lookup = scheduled_contact._same_live_request

    async def race_lookup(*args, **kwargs):
        found = await initial_lookup(*args, **kwargs)
        if not found:
            await asyncio.wait_for(barrier.wait(), timeout=3)
        return found

    monkeypatch.setattr(scheduled_contact, "_same_live_request", race_lookup)

    async def register(plan_id, start):
        async with session_scope() as db:
            return await _register(db, settings, plan_id=plan_id, start=start)

    one, two = await asyncio.gather(
        register("life-request-plan", START), register("parallel-plan", START + timedelta(days=1)),
    )
    assert one == two
    async with session_scope() as db:
        assert list(await db.scalars(select(ProactiveOpportunity.id))) == [one]


async def test_life_switch_holds_request_and_source_change_blocks_second_call(logged_in, monkeypatch):
    settings, topic_id = await _request_env(logged_in, monkeypatch)
    async with session_scope() as db:
        a = await _register(db, settings)

    async def edit_topic():
        async with session_scope() as db:
            source = await db.get(Message, topic_id)
            source.text = "收回原邀请"

    router = ContactRouter(on_decision=edit_topic)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    disabled = replace(settings, autonomous_life_enabled=False)
    monkeypatch.setattr(scheduled_contact, "get_settings", lambda: disabled)
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    assert not router.requests
    async with session_scope() as db:
        row = await db.get(ProactiveOpportunity, a)
        assert row.state == "candidate"
    monkeypatch.setattr(scheduled_contact, "get_settings", lambda: settings)
    _clock(monkeypatch, START + timedelta(minutes=2))
    await worker.handle_scheduled_contact({})
    assert len(router.requests) == 1 and not await _sent()
    async with session_scope() as db:
        row = await db.get(ProactiveOpportunity, a)
        assert row.state == "rejected" and row.draft_text is None


async def test_contact_quote_keeps_source_time_but_the_clock_can_move(logged_in, monkeypatch):
    settings, source_id = await _request_env(logged_in, monkeypatch)
    async with session_scope() as db:
        action = await _register(db, settings)
        row = await db.get_one(ProactiveOpportunity, action)
        first = await scheduled_contact.scheduled_input(db, row, START)
        again = await scheduled_contact.scheduled_input(db, row, START + timedelta(minutes=1))
        assert first.references == again.references
        assert first.decision_context["now"] != again.decision_context["now"]
        source = await db.get_one(Message, source_id)
        source.created_at -= timedelta(days=1)
        await db.flush()
        updated = await scheduled_contact.scheduled_input(db, row, START + timedelta(minutes=1))
        assert updated.references != first.references
        assert updated.context["时间关系"] == "对方是2天前说的"


async def test_new_unread_invalidates_existing_bound_draft_before_handoff(logged_in, monkeypatch):
    settings, _ = await _request_env(logged_in, monkeypatch)
    async with session_scope() as db:
        a = await _register(db, settings)
    router = ContactRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    _clock(monkeypatch, START)
    await worker.handle_proactive_draft({})
    assert len(router.requests) == 2
    async with session_scope() as db:
        row = await db.get(ProactiveOpportunity, a)
        assert row.state == "bound_candidate" and row.draft_text
        msg = await ConversationService(db, actor_id=ACTOR).add_message(
            "b", role="user", sender_subject_id="friend", text=UNREAD,
        )
        fresh = await db.get(Message, msg.message_id)
        fresh.created_at = START + timedelta(minutes=1)
        fresh.attention_state, fresh.seen_at = "unseen", None
    _clock(monkeypatch, START + timedelta(minutes=2))
    await worker.handle_proactive_dispatch({})
    assert not await _sent()
    async with session_scope() as db:
        row = await db.get(ProactiveOpportunity, a)
        assert row.state == "candidate" and row.draft_text is None and row.delivery_operation_id is None
        fresh = await db.get(Message, msg.message_id)
        assert fresh.attention_state == "unseen" and fresh.seen_at is None


@pytest.mark.parametrize("negative", [None, "outside_topic", "outside_need", "outside_purpose"])
async def test_final_outline_wire_accepts_only_admitted_contact_aliases(logged_in, monkeypatch, negative):
    from ling.domains.agenda.timeline import intention_short_id
    from ling.infra.models import ScheduleIntentionRow
    from tests.integration.test_scheduled_contact import Router, _plan

    _settings, _ = await _request_env(logged_in, monkeypatch)
    async with session_scope() as db:
        await db.delete(await db.get_one(DayPlanRow, "life-request-plan"))
        intention = await db.scalar(select(ScheduleIntentionRow).where(
            ScheduleIntentionRow.actor_id == ACTOR, ScheduleIntentionRow.visibility == "public",
        ))
        assert intention is not None
        purpose = intention.id

    model = Router()

    def schedule(snapshot, people):
        assert snapshot["mode"] == "outline"
        ctx = snapshot["life"]
        recipient = next(alias for alias, card in people.items() if card.get("称呼") == "小雨")
        about = next(alias for alias, topic in ctx["topics"].items()
                     if topic.get("to") == recipient and topic.get("text") == OFFER)
        need = next(f["id"] for f in ctx["facts"] if f.get("text") == MOTIVE)
        short = intention_short_id(purpose)
        assert any(item["id"] == short for item in snapshot["future_intents"]["items"])
        op = {
            "op": "consider_contact", "based_on": [need], "need": need, "to": recipient, "about": about,
            "for": short, "because": "想核对已有的工具", "reconsider_if": "工具够就不问",
            "window": [START.isoformat(), (START + timedelta(minutes=20)).isoformat()],
        }
        if negative == "outside_topic":
            op["about"] = "t999"
        elif negative == "outside_need":
            op["need"] = "f999"
        elif negative == "outside_purpose":
            op["for"] = "never-seen"
        return {"decision": "revise", "items": [op]}

    model.schedule = schedule
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await _plan()
    assert model.plans
    async with session_scope() as db:
        actions = list(await db.scalars(select(ProactiveOpportunity)))
        if negative:
            assert actions == []
        else:
            action, = actions
            info = json.loads(action.reason)
            assert action.target_window_id == "b" and action.not_before == START
            assert action.dedupe_key.startswith("schedule_contact:request:")
            assert info["v"] == 2 and info["purpose"] == purpose
            assert not await db.scalar(select(ScheduleSegmentRow.id).where(
                ScheduleSegmentRow.anchor_kind == "", ScheduleSegmentRow.is_leaf.is_(True),
            ))


@pytest.mark.parametrize("already_drafted", [False, True])
async def test_contact_does_not_act_without_the_original_need_in_current_material(
    logged_in, monkeypatch, already_drafted,
):
    settings, _ = await _request_env(logged_in, monkeypatch)
    async with session_scope() as db:
        opportunity_id = await _register(db, settings)

    model = ContactRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    _clock(monkeypatch, START)
    if already_drafted:
        await worker.handle_proactive_draft({})
        async with session_scope() as db:
            item = await db.get_one(ProactiveOpportunity, opportunity_id)
            assert item.state == "bound_candidate" and item.draft_text
        assert len(model.requests) == 2

    source = agenda_observation.observe_agenda

    async def other_need_only(*args, **kwargs):
        packet = await source(*args, **kwargs)
        return replace(packet, facts=packet.facts[1:])  # same snapshot stamp; f1's original isn't provided

    monkeypatch.setattr(agenda_observation, "observe_agenda", other_need_only)
    _clock(monkeypatch, START + timedelta(minutes=3))
    await worker.handle_scheduled_contact({})
    async with session_scope() as db:
        item = await db.get_one(ProactiveOpportunity, opportunity_id)
        assert item.state == "candidate" and item.draft_text is None and item.delivery_operation_id is None
    assert len(model.requests) == (2 if already_drafted else 0)
    assert not await _sent()


@pytest.mark.parametrize("at", ["decision", "wording"])
@pytest.mark.parametrize("change", ["recall", "persona", "unrelated"])
async def test_contact_still_has_the_same_basis_when_the_model_queue_opens(logged_in, monkeypatch, at, change):
    from tests.integration.test_persona_injection import _write_persona

    settings, source_id = await _request_env(logged_in, monkeypatch)
    async with session_scope() as db:
        await _register(db, settings)
    queued, sent_to_provider = [], []

    class Queued(ContactRouter):
        async def stream(self, *args, messages, **kwargs):
            step = "wording" if contact_material(messages) else "decision"
            if step == at:
                queued.append(step)
                recheck = kwargs.get("recheck_authorization")
                if recheck:
                    await recheck()
                if change == "persona":
                    await _write_persona(logged_in, system_prompt="换了想法，习惯先写进自己的日记。")
                else:
                    async with session_scope() as db:
                        msg = await db.get_one(Message, source_id)
                        if change == "unrelated":
                            msg.seen_at = START
                        else:
                            msg.recalled_at = START
                if recheck:
                    await recheck()
            sent_to_provider.append(step)
            async for part in super().stream(*args, messages=messages, **kwargs):
                yield part

    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Queued())
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    assert queued == [at]
    if change == "unrelated":
        assert sent_to_provider == ["decision", "wording"]
        assert len(await _sent()) == 1
    else:
        assert sent_to_provider == ([] if at == "decision" else ["decision"])
        assert not await _sent()
