"""Actual scheduled-worker entry, separate prompts, stable action and last-edge revocation."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.agenda import observation_sources as agenda_observation
from ling.domains.agenda.contacts import CONTACT_PLAN_REF, Contact
from ling.domains.consent.service import ConsentService
from ling.domains.conversation.service import ConversationService
from ling.infra.agenda_source_refs import current_authored_references
from ling.infra.db import session_scope
from ling.infra.models import (
    AgendaObservationControlRow,
    AgendaObservationItemRow,
    AgendaPlanRow,
    DayPlanRow,
    IdempotencyKey,
    Message,
    ProactiveDraftBinding,
    ProactiveOpportunity,
    ScheduleSegmentRow,
    SpeakLeaseRow,
    Turn,
)
from ling.kernel import scheduled_contact
from ling.kernel.continuity_sharing import ContactContinuation, available_contact_continuation
from ling.kernel.proactive.dispatch import PROACTIVE_DISPATCH_SCOPE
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
MOTIVE = "我担心别人评价我，这份私密理由绝不能进草稿"
HIDDEN = "只在自己判断里可见的蓝色令牌"
SHARED = "给这个收件人看见的漆针提示"


async def _window(logged_in, monkeypatch, *, authored=False):
    await _prepare(logged_in, monkeypatch)

    async def observe(_db, *, subject_id=None, audience="actor", **_kwargs):
        state = HIDDEN if audience == "actor" else SHARED
        fact = {"id": "f1", "text": state}
        if audience == "recipient":
            assert subject_id == "friend"
        return SimpleNamespace(
            stamp=state, private=audience == "actor", aliases=frozenset({"f1"}),
            model_facts=lambda: [fact],
        )

    monkeypatch.setattr(agenda_observation, "observe_agenda", observe)
    async with session_scope() as db:
        db.add(DayPlanRow(
            id="window-plan", actor_id=ACTOR, plan_day=TOMORROW, revision=1, state="ready",
            timezone="Asia/Shanghai", window_start_at=START - timedelta(hours=6),
            window_end_at=START + timedelta(hours=18),
        ))
        await db.flush()
        read = scheduled_contact.planning_reader(db, ACTOR, logged_in.settings)
        context = await read(TOMORROW, EVENING, False, target_subject_id="friend")
        assert list(context.people) == ["p1"]
        refs: tuple[str, ...] = ()
        if authored:
            db.add(AgendaObservationItemRow(
                actor_id=ACTOR, key="contact.project.state",
                content={"label": "作者私有", "value": "必要的上下文"},
                created_at=EVENING, updated_at=EVENING,
            ))
            await db.flush()
            available = await current_authored_references(db, ACTOR, EVENING)
            assert len(available) == 1
            refs = tuple(available)
        choice = Contact("p1", "想讨论不在预定义类型里的漆针", MOTIVE, None, refs)
        assert context.register_window is not None
        end = START + timedelta(minutes=20)
        action = await context.register_window(START, end, choice, plan_id="window-plan", revision=1)
        assert action
        assert await context.register_window(START, end, choice, plan_id="window-plan", revision=1) is None
        assert await db.scalar(select(ScheduleSegmentRow.id)) is None
    return action


class ContactRouter:
    def __init__(self, on_decision=None):
        self.requests = []
        self.on_decision = on_decision

    async def stream(self, _config, *, profile, messages, tools=(), allow_fallback=False, **_kwargs):
        context = contact_material(messages)
        if context is None:
            assert profile == "dialogue.fast" and tools == () and not allow_fallback
            context = json.loads(messages[-1].content)
        else:
            assert not tools and not any(m.role == "user" for m in messages)
        self.requests.append(context if context.get("mode") == "contact" else [m.content for m in messages])
        if context.get("mode") == "contact":
            result = {"decision": "draft", "ref": "c1", "based_on": ["f1"], "reason": MOTIVE}
            if self.on_decision is not None:
                await self.on_decision()
        else:
            result = "想问问你用漆针时会注意什么。"
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        yield ModelChunk(delta=text), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=text)


async def test_window_does_not_occupy_and_reuses_action_across_day(logged_in, monkeypatch):
    action = await _window(logged_in, monkeypatch)
    moved = START + timedelta(days=1)
    async with session_scope() as db:
        row = await db.get(ProactiveOpportunity, action)
        previous_key = row.dedupe_key
        assert not await scheduled_contact.edit_planned_window(
            db, actor_id=ACTOR, action_id=action, now=EVENING,
            expected_window=(START, START + timedelta(minutes=21)), start=moved, end=moved + timedelta(minutes=20),
        )
        assert await scheduled_contact.edit_planned_window(
            db, actor_id=ACTOR, action_id=action, now=EVENING,
            expected_window=(START, START + timedelta(minutes=20)), start=moved, end=moved + timedelta(minutes=20),
        )
        assert row.id == action and row.dedupe_key == previous_key
        assert row.source_event_id == CONTACT_PLAN_REF + "window-plan"
    router = ContactRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    assert not router.requests
    _clock(monkeypatch, moved)
    await worker.handle_scheduled_contact({})
    await worker.handle_scheduled_contact({})
    internal, recipient = router.requests
    assert HIDDEN in str(internal) and MOTIVE in str(internal)
    assert SHARED in str(recipient)
    for text in (HIDDEN, MOTIVE, "甲私聊原文", "甲的特别印象"):
        assert text not in str(recipient)
    assert await _sent() == [("b", "想问问你用漆针时会注意什么。")]


@pytest.mark.parametrize("interrupted", [False, True])
async def test_scheduled_expression_is_a_real_turn_without_an_inbound(logged_in, monkeypatch, interrupted):
    action = await _window(logged_in, monkeypatch)
    _clock(monkeypatch, START)

    class Router(ContactRouter):
        async def stream(self, *args, messages, **kwargs):
            if interrupted and contact_material(messages) is not None:
                async with session_scope() as db:
                    await ConversationService(db, actor_id=ACTOR).add_message(
                        "b", role="user", sender_subject_id="friend", text="这会儿在开会",
                    )
            async for item in super().stream(*args, messages=messages, **kwargs):
                yield item

    router = Router()
    await worker.handle_proactive_draft({}, model_router=router)
    assert len(router.requests) == 2
    async with session_scope() as db:
        turn, = (await db.scalars(select(Turn).where(Turn.window_id == "b"))).all()
        history = (await db.execute(select(Message.role, Message.text).where(
            Message.window_id == "b",
        ).order_by(Message.sequence))).all()
        assert history == [("user", "乙最近说杯子")] + ([("user", "这会儿在开会")] if interrupted else [])
        row = await db.get_one(ProactiveOpportunity, action)
        if interrupted:
            assert row.state != "bound_candidate" and row.draft_text is None
        else:
            assert row.state == "bound_candidate" and row.draft_text
            meta = (await db.get_one(ProactiveDraftBinding, action)).snapshot
            assert meta["turn_id"] == turn.id and meta["turn_attempt"] == turn.attempt
            assert meta["last_sequence"] == 1
    await worker.handle_proactive_dispatch({})
    async with session_scope() as db:
        sent = (await db.scalars(select(Message).where(Message.window_id == "b", Message.role == "actor"))).all()
        if interrupted:
            assert not sent
        else:
            message, = sent
            assert message.id == meta["message_id"] and message.turn_id == turn.id
            assert message.text == row.draft_text


async def test_revoke_after_decision_never_starts_recipient_draft(logged_in, monkeypatch):
    action = await _window(logged_in, monkeypatch)

    async def revoke():
        async with session_scope() as db:
            await ConsentService(db).revoke(subject_id="friend", scope="proactive_contact")

    router = ContactRouter(on_decision=revoke)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    assert len(router.requests) == 1
    assert not await _sent()
    async with session_scope() as db:
        row = await db.get(ProactiveOpportunity, action)
        assert row.state == "rejected" and row.draft_text is None


async def test_pause_and_resume_does_not_release_old_bound_draft(logged_in, monkeypatch):
    action = await _window(logged_in, monkeypatch)
    router = ContactRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    _clock(monkeypatch, START)
    await worker.handle_proactive_draft({})
    assert len(router.requests) == 2
    async with session_scope() as db:
        row = await db.get(ProactiveOpportunity, action)
        assert row.state == "bound_candidate" and row.draft_text
        control = AgendaObservationControlRow(actor_id=ACTOR, contact_paused=True, revision=1)
        db.add(control)
    async with session_scope() as db:
        control = await db.get(AgendaObservationControlRow, ACTOR)
        control.contact_paused = False
        control.revision += 1
    await worker.handle_proactive_dispatch({})
    assert not await _sent()
    await worker.handle_scheduled_contact({})
    assert len(router.requests) == 4
    assert await _sent() == [("b", "想问问你用漆针时会注意什么。")]

async def test_temporary_appointment_defers_contact_until_same_window_is_free(logged_in, monkeypatch):
    action = await _window(logged_in, monkeypatch)
    router = ContactRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    _clock(monkeypatch, START)
    await worker.handle_proactive_draft({})
    assert len(router.requests) == 2
    async with session_scope() as db:
        db.add(AgendaPlanRow(
            id="temporary_appointment", actor_id=ACTOR, title="临时约定", kind="social",
            commitment_level="confirmed", start_at=START, end_at=START + timedelta(minutes=4),
        ))
    await worker.handle_proactive_dispatch({})
    assert not await _sent()
    async with session_scope() as db:
        row = await db.get(ProactiveOpportunity, action)
        assert row.state == "candidate" and row.draft_text is None
    await worker.handle_scheduled_contact({})
    assert len(router.requests) == 2
    _clock(monkeypatch, START + timedelta(minutes=5))
    await worker.handle_scheduled_contact({})
    assert len(router.requests) == 4
    assert await _sent() == [("b", "想问问你用漆针时会注意什么。")]


async def test_runtime_switch_holds_existing_modern_window_and_rechecks_on_resume(logged_in, monkeypatch):
    action = await _window(logged_in, monkeypatch)
    router = ContactRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    _clock(monkeypatch, START)
    await worker.handle_proactive_draft({})
    assert len(router.requests) == 2
    disabled = replace(logged_in.settings, agenda_observation_enabled=False)
    monkeypatch.setattr(scheduled_contact, "get_settings", lambda: disabled)
    async with session_scope() as db:
        disabled_planning = await scheduled_contact.planning_reader(db, ACTOR, disabled)(
            TOMORROW, EVENING, False,
        )
        assert disabled_planning.observation is None and disabled_planning.register_window is None
        assert disabled_planning.register is not None
    await worker.handle_scheduled_contact({})
    assert len(router.requests) == 2 and not await _sent()
    async with session_scope() as db:
        row = await db.get(ProactiveOpportunity, action)
        assert row.state == "candidate" and row.draft_text is None
    monkeypatch.setattr(scheduled_contact, "get_settings", lambda: logged_in.settings)
    await worker.handle_scheduled_contact({})
    assert len(router.requests) == 4
    assert await _sent() == [("b", "想问问你用漆针时会注意什么。")]

@pytest.mark.parametrize("revise", [False, True])
async def test_exact_authored_version_is_required_at_last_contact_gate(logged_in, monkeypatch, revise):
    action = await _window(logged_in, monkeypatch, authored=True)
    router = ContactRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    _clock(monkeypatch, START)
    await worker.handle_proactive_draft({})
    assert len(router.requests) == 2
    async with session_scope() as db:
        row = await db.get(ProactiveOpportunity, action)
        ref, = json.loads(row.reason)["facts"]
        assert ref.startswith("agenda_fact:authored:")
        assert ref not in str(router.requests[-1])
        if revise:
            source = await db.get(AgendaObservationItemRow, (ACTOR, "contact.project.state"))
            source.revision += 1
    await worker.handle_proactive_dispatch({})
    if revise:
        assert not await _sent()
        async with session_scope() as db:
            row = await db.get(ProactiveOpportunity, action)
            assert row.state == "rejected" and row.draft_text is None
    else:
        assert await _sent() == [("b", "想问问你用漆针时会注意什么。")]

async def test_natural_continuation_uses_timer_ledger_and_requires_exact_active_turn(logged_in, monkeypatch):
    action = await _window(logged_in, monkeypatch)
    router = ContactRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    _clock(monkeypatch, START)
    async with session_scope() as db:
        db.add(Turn(id="active-contact-turn", window_id="b", client_turn_id="client", state="streaming"))
        db.add(SpeakLeaseRow(
            actor_id=ACTOR, window_id="b", turn_id="active-contact-turn", expires_at=START + timedelta(minutes=15),
        ))
        await db.flush()
        view = await ConversationService(db, actor_id=ACTOR).add_message(
            "b", role="user", sender_subject_id="friend", text="我刚上线",
            turn_id="active-contact-turn",
        )
        message = await db.get(Message, view.message_id)
        message.created_at = START
        assert await available_contact_continuation(
            db, actor_id=ACTOR, turn_id="wrong-turn", window_id="b", subject_id="friend", now=START,
        ) is None
        assert await available_contact_continuation(
            db, actor_id=ACTOR, turn_id="active-contact-turn", window_id="b", subject_id="friend", now=START,
        ) == action
    await worker.handle_scheduled_contact({})
    assert not await _sent() and not router.requests
    _clock(monkeypatch, START + timedelta(minutes=1))
    await worker.run_contact_continuation(ContactContinuation(action, "wrong-turn", "b", "friend"))
    assert not await _sent() and not router.requests
    async def express(initiative):
        from ling.contracts.v1 import Origin
        from ling.kernel.turn_settlement import StagedReply

        assert initiative.scoped and SHARED in initiative.material
        assert HIDDEN not in initiative.material and MOTIVE not in initiative.material
        router.requests.append(initiative.material)
        return StagedReply(
            text="想问问你用漆针时会注意什么。", attempt=1, model_label=None,
            origin=Origin.model_inference, context_sources=(), chose_voice=False,
        )

    await worker.run_contact_continuation(ContactContinuation(action, "active-contact-turn", "b", "friend", express))
    await worker.handle_scheduled_contact({})
    await worker.run_contact_continuation(ContactContinuation(action, "active-contact-turn", "b", "friend"))
    assert len(router.requests) == 2
    assert await _sent() == [("b", "想问问你用漆针时会注意什么。")]
    async with session_scope() as db:
        claims = (await db.scalars(select(IdempotencyKey).where(
            IdempotencyKey.scope == PROACTIVE_DISPATCH_SCOPE, IdempotencyKey.key == action,
        ))).all()
        assert len(claims) == 1 and claims[0].result_ref == "v1:sent"


@pytest.mark.parametrize("fields", [
    {}, {"ref": "c1", "based_on": []}, {"reason": ""},
    {"ref": "c1", "review_at": (START + timedelta(minutes=10)).isoformat()},
])
async def test_declining_contact_needs_no_justification_or_retry(logged_in, monkeypatch, fields):
    from ling.domains.proactive.sources import CONTACT_DECLINED

    action = await _window(logged_in, monkeypatch)
    calls = []

    async def decline(_config, *, messages, **_kwargs):
        calls.append(messages)
        yield ModelChunk(delta=json.dumps({"decision": "pass", **fields})), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome()

    monkeypatch.setattr(worker, "_MEMORY_ROUTER", SimpleNamespace(stream=decline))
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    await worker.handle_scheduled_contact({})
    async with session_scope() as db:
        row = await db.get(ProactiveOpportunity, action)
        assert row.rejected_reason == CONTACT_DECLINED and row.draft_text is None
    assert len(calls) == 1 and not await _sent()
