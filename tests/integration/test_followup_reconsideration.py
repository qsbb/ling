"""A private intention is reconsidered in the conversation that prompted it."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.consent.service import ConsentService
from ling.domains.intent import service
from ling.infra.db import session_scope
from ling.infra.models import (
    IntentRow,
    Message,
    ProactiveDraftBinding,
    ProactiveOpportunity,
    Window,
)
from ling.kernel import env_facts, intent_handoff
from ling.kernel.proactive import dispatch, preview
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_proactive_dispatch_policy import _publish_dialogue
from tests.integration.test_reply_failure_diagnosis import _is_choice_call
from tests.integration.test_scheduled_contact import _clock
from tests.integration.test_work_invitation_feedback import _web

pytestmark = pytest.mark.w0_web
SOURCE = "画完那一页，再找我聊聊这张地图吧。"
LATER = "两小时以后，再找我聊聊这张地图吧。"
FAR = "48 小时以后，再找我聊聊这张地图吧。"
HALF = "过一小时半来聊聊画地图的事。"
OLD = "想找对方聊一聊街区地图。"
UPDATE = "临时要去医院，地图改天再说。"
LATEST = "窗外的雨真大。"
OTHER = "只在另一窗口出现的绿屋顶。"
DRAFT = "那一页画好了。要从哪条街聊起？"
NEW = "外面雨还大吗？"


class Model:
    def __init__(self, choice="draft", words=DRAFT, *, before_decision=None, before_expression=None):
        self.choice = choice
        self.words = words
        self.decisions = []
        self.expressions = []
        self.before_decision = before_decision
        self.before_expression = before_expression

    async def stream(self, config, *, messages, **kwargs):
        prompt = "\n".join(m.content for m in messages)
        if hook := (self.before_expression if "此刻自己的意愿" in prompt else self.before_decision):
            await hook()
        if guard := kwargs.get("recheck_authorization"):
            await guard()
        if "此刻自己的意愿" in prompt:
            self.expressions.append(prompt)
            answer = self.words
        else:
            assert not kwargs.get("tools") and not kwargs["allow_fallback"]
            self.decisions.append(prompt)
            answer = self.choice
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=answer)


def _at(monkeypatch, chat, now):
    chat.now = now
    _clock(monkeypatch, now)
    monkeypatch.setattr(env_facts, "_utcnow", lambda: now)
    monkeypatch.setattr(service, "utcnow", lambda: now)
    monkeypatch.setattr(intent_handoff, "utcnow", lambda: now)
    monkeypatch.setattr(preview, "utcnow", lambda: now)


async def _say(chat, text, key, *, sid="here"):
    mid = await _web(chat.env, chat, text, key=key, sid=sid)
    async with session_scope() as db:
        (await db.get_one(Message, mid)).created_at = chat.now
    return mid


@pytest.fixture
async def chat(logged_in, monkeypatch, request):
    env = logged_in
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    await _publish_dialogue(env, {"proactive_daily_limit": 5})
    async with session_scope() as db:
        for name in ("here", "elsewhere"):
            db.add(Window(id=name, actor_id=env.settings.actor_id, subject_id=env.subject_id,
                          visibility="subject_private", persona_id=env.settings.persona_id, title=name))
        await ConsentService(db).grant(subject_id=env.subject_id, scope="proactive_contact")
    original = env.app.state.router.stream
    first = True

    async def think(config, *, profile, messages, **kwargs):
        nonlocal first
        if _is_choice_call(messages):
            decision = {"respond": True, "reason": "想说两句"}
            if first:
                decision["followup"] = {"after_minutes": 60, "goal": OLD}
            first = False
            answer = json.dumps(decision, ensure_ascii=False)
        elif profile.startswith("dialogue."):
            answer = "好啊。"
        else:
            async for item in original(config, profile=profile, messages=messages, **kwargs):
                yield item
            return
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=answer)

    monkeypatch.setattr(env.app.state.router, "stream", think)
    mode = getattr(request, "param", None)
    chat = SimpleNamespace(env=env, setting=mode == "setting", direct=mode == "direct")
    if chat.setting:
        from tests.integration.test_relationship_settings import BASE, save

        assert (await save(env.client, BASE + "person/" + env.subject_id, "一起画过一张地图。")).status_code == 200
    _at(monkeypatch, chat, datetime.now(UTC) + timedelta(minutes=1))
    text = {"later": LATER, "far": FAR, "half": HALF}.get(mode, SOURCE)
    chat.source = await _say(chat, text, "original")
    await _say(chat, OTHER, "unrelated", sid="elsewhere")
    _at(monkeypatch, chat, chat.now + timedelta(minutes=61))
    await worker.handle_intent_tick({})
    async with session_scope() as db:
        intent = (await db.scalars(select(IntentRow).where(IntentRow.source_ref == "msg:" + chat.source))).one()
        assert intent.kind == "reach_out" and intent.goal == OLD and intent.state == "handed_off"
        assert bool(intent.followup_sources) == chat.setting
        chat.oid = intent.handoff_ref.removeprefix("opportunity:")
        chat.expires = intent.expires_at
    return chat


@pytest.mark.parametrize("switch", [False, True])
async def test_foreground_can_inform_a_choice_without_becoming_its_contents(chat, monkeypatch, switch):
    from ling.domains.activity.service import ActivityService

    actor = chat.env.settings.actor_id
    async with session_scope() as db:
        tasks = ActivityService(db, actor_id=actor)
        task = await tasks.propose(kind="work", origin="tool_receipt", visibility="actor_private")
        await tasks.transition(task.activity_id, "running", now=chat.now)
        await tasks.observe(
            task.activity_id, receipt_ref="draft:9", foreground=True, at=chat.now,
            stopping_place="石榴班同学录收尾", waiting_environment=True,
        )

    async def resume():
        async with session_scope() as db:
            await ActivityService(db, actor_id=actor).observe(
                task.activity_id, receipt_ref="draft:10", at=chat.now, waiting_environment=False,
            )

    model = Model(before_expression=resume if switch else None)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    [consider] = model.decisions
    assert "等环境" in consider and "有停点" in consider and "石榴班" not in consider
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        if switch:
            assert not model.expressions and not row.draft_text and row.state == "candidate"
        else:
            [words] = model.expressions
            assert "等环境" not in words and "石榴班" not in words
            assert row.draft_text and row.state == "bound_candidate"


@pytest.mark.parametrize(("chat", "duration", "minutes", "change"), [
    ("later", "2小时", 120, "keep"),
    ("later", "2小时", 120, "decline"),
    ("far", "48小时", 2880, "beyond"),
    ("half", "1小时30分钟", 90, "keep"),
], indirect=["chat"])
async def test_requested_interval_is_measured_once_from_the_message(chat, monkeypatch, duration, minutes, change):
    async with session_scope() as db:
        source = await db.get_one(Message, chat.source)
        due = min(source.created_at + timedelta(minutes=minutes), chat.expires)
        original = source.text
    model = Model(f"draft {duration}")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    [first] = model.decisions
    assert original in first and OTHER not in first and not model.expressions
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        assert row.state == "candidate" and row.not_before == due and row.expires_at == chat.expires
        assert not row.draft_text and not row.sent_at and await db.get(ProactiveDraftBinding, row.id) is None
    _at(monkeypatch, chat, due - timedelta(seconds=1))
    if change == "decline":
        await _say(chat, UPDATE, "changed")
        model.choice = "skip"
    await worker.handle_proactive_draft({})
    assert len(model.decisions) == 1 and not model.expressions
    _at(monkeypatch, chat, due)
    if change == "beyond":
        await worker.handle_proactive_collect({})
    await worker.handle_proactive_draft({})
    await worker.handle_proactive_dispatch({})
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        assert row.state == {"keep": "sent", "decline": "rejected", "beyond": "expired"}[change]
        assert bool(row.sent_at) == (change == "keep")
        assert len(model.expressions) == int(change == "keep")
        if change == "keep":
            [expression] = model.expressions
            assert f'"从那句话算起已过": "{minutes} 分钟"' in expression
            assert OLD in expression and OTHER not in expression
            assert all(key not in expression for key in ("上回我的决定", "机会截止", "起初想联系的时间"))
            assert await db.scalar(select(Message.id).where(Message.text == DRAFT))
            assert (await db.scalars(select(ProactiveOpportunity.id))).all() == [chat.oid]
        if change == "beyond":
            assert len(model.decisions) == 1
        else:
            assert len(model.decisions) == 2 and original in model.decisions[1]
            assert (UPDATE in model.decisions[1]) == (change == "decline")


@pytest.mark.parametrize("can_reread", [True, False])
async def test_legacy_wish_needs_readable_words_and_cannot_reuse_unverified_goal(chat, monkeypatch, can_reread):
    from tests.integration.test_memory_policy import _publish

    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        intent = await db.get_one(IntentRow, row.source_event_id.removeprefix("intent:"))
        # Legacy topic after upgrade, with the original target, permission and source intact.
        intent.followup_sources, intent.goal, intent.rationale, row.reason = None, "", None, ""
    if not can_reread:
        await _publish(chat.env, {"memory": {"max_injected_memories": 0}})
    writer = Model()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", writer)
    await worker.handle_proactive_draft({})
    await worker.handle_proactive_dispatch({})
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        assert row.state == ("sent" if can_reread else "rejected")
        sent = list(await db.scalars(select(Message.text).where(Message.text == DRAFT)))
        assert sent == ([DRAFT] if can_reread else [])
    if can_reread:
        assert len(writer.decisions) == len(writer.expressions) == 1
        for prompt in writer.decisions + writer.expressions:
            assert SOURCE in prompt and OLD not in prompt
    else:
        assert not writer.decisions and not writer.expressions


@pytest.mark.parametrize("change", ["unchanged", "expiry", "source", "regrant", "actor", "audience", "persona"])
async def test_an_unbound_draft_still_needs_its_original_scope_when_review_resumes(chat, change):
    from ling.domains.proactive.service import ProactivityService
    from ling.kernel.continuity_sharing import share_decision
    from tests.integration.test_followup_relationship import _switch_persona

    class Enabled:
        async def effective(self):
            return SimpleNamespace(dialogue=SimpleNamespace(
                proactive_delivery_enabled=True, proactive_daily_limit=5,
                quiet_start=(0, 0), quiet_end=(0, 0),
            ))

    actor = chat.env.settings.actor_id

    async def send(*, review):
        async with session_scope() as db:
            result = await dispatch.dispatch_pending(
                db, actor_id=actor, connector=None, config_reader=Enabled(), now=chat.now, deliver_to_web=True,
                review_share=(lambda row, now: share_decision(db, row, now=now)) if review else None,
            )
            return result["sent"]

    async with session_scope() as db:
        await ProactivityService(db, actor_id=actor).set_draft(chat.oid, text=DRAFT)
    assert await send(review=False) == 0
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        assert row.state == "candidate" and row.draft_text == DRAFT and not row.delivery_operation_id
        if change == "expiry":
            intent = await db.get_one(IntentRow, row.source_event_id.removeprefix("intent:"))
            intent.expires_at = chat.now - timedelta(seconds=1)
        if change == "source":
            (await db.get_one(Message, chat.source)).retracted_at = chat.now
        if change == "actor":
            (await db.get_one(Window, "here")).actor_id = "other"
        if change == "audience":
            (await db.get_one(Window, "here")).visibility = "group_scope"
        if change == "regrant":
            await ConsentService(db).revoke(subject_id=chat.env.subject_id, scope="proactive_contact")
            await ConsentService(db).grant(subject_id=chat.env.subject_id, scope="proactive_contact")
    if change == "persona":
        await _switch_persona(chat)
    count = int(change == "unchanged")
    history = await chat.env.client.get("/v1/proactive")
    assert history.status_code == 200
    assert (DRAFT in history.text) == bool(count)
    assert (OLD in str(history.json()["recent"])) == bool(count)
    assert await send(review=True) == count
    assert await send(review=True) == 0
    history = await chat.env.client.get("/v1/proactive")
    assert history.status_code == 200 and OLD not in history.text and DRAFT not in history.text
    assert sum(item["web_saved"] for item in history.json()["recent"]) == count
    assert all(not item.get("preview_unavailable") for item in history.json()["recent"] if item["web_saved"])
    async with session_scope() as db:
        assert len(list(await db.scalars(select(Message.id).where(Message.text == DRAFT)))) == count


async def test_decide_after_hearing_the_original_request_and_what_changed(chat, monkeypatch):
    await _say(chat, UPDATE, "update")
    await _say(chat, LATEST, "rain")
    model = Model("skip")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    [decision] = model.decisions
    assert all(word in decision for word in (SOURCE, OLD, UPDATE, LATEST))
    assert OTHER not in decision and not model.expressions
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        assert row.state == "rejected" and not row.draft_text and not row.sent_at


@pytest.mark.parametrize("mode", ["latest", "none", "records", "sealed", "quoted", "withdrawn", "attachment"])
async def test_the_choice_cannot_expand_recall_or_relabel_an_earlier_message(chat, monkeypatch, mode):
    from tests.integration.test_awareness_isolation import _set_mode
    from tests.integration.test_memory_policy import _publish

    await _say(chat, UPDATE, "update")
    mid = await _say(chat, LATEST, "rain")
    if mode == "sealed":
        await _set_mode(chat.env, "sealed")
    elif mode in ("latest", "none", "records"):
        memory = {"gist_mode": "records"} if mode == "records" else {"max_injected_memories": int(mode == "latest")}
        await _publish(chat.env, {"memory": memory})
    else:
        async with session_scope() as db:
            msg = await db.get_one(Message, mid)
            if mode == "quoted":
                msg.reply_to_message_id = chat.source
            elif mode == "attachment":
                msg.attachments_json = [{"kind": "file"}]
            else:
                msg.retracted_at = chat.now
    model = Model("skip")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    [decision] = model.decisions
    assert OLD in decision and OTHER not in decision
    unavailable = mode in ("quoted", "withdrawn", "attachment")
    assert (UPDATE in decision) == unavailable
    assert ("这期间对方说" in decision) == unavailable
    assert ("后来对方说" in decision) == (mode == "latest")
    assert (LATEST in decision) == (mode == "latest")
    assert (SOURCE in decision) == (mode in ("quoted", "withdrawn", "attachment"))
    assert ("输出 recent" in decision) == (mode == "latest")
    assert not model.expressions


async def test_a_new_quiet_period_discards_the_old_draft_and_allows_a_new_choice_afterwards(chat, monkeypatch):
    from zoneinfo import ZoneInfo

    model = Model()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    local = chat.now.astimezone(ZoneInfo("Asia/Shanghai"))
    minute = local.hour * 60 + local.minute
    await _publish_dialogue(chat.env, {
        "quiet_start_minute": (minute - 1) % 1440, "quiet_end_minute": (minute + 2) % 1440,
    })
    await worker.handle_proactive_dispatch({})
    await worker.handle_proactive_draft({})
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        assert row.state == "candidate" and not row.sent_at and not row.draft_text
        assert len(model.decisions) == len(model.expressions) == 1
    _at(monkeypatch, chat, chat.now + timedelta(minutes=3))
    await _say(chat, UPDATE, "update")
    model.choice = "skip"
    await worker.handle_proactive_draft({})
    await worker.handle_proactive_dispatch({})
    assert len(model.decisions) == 2 and UPDATE in model.decisions[1] and len(model.expressions) == 1
    async with session_scope() as db:
        assert not await db.scalar(select(Message.id).where(Message.text == DRAFT))


@pytest.mark.parametrize("choice", ["skip", "recent", "draft"])
async def test_revisit_unsent_draft_after_new_message_once(chat, monkeypatch, choice):
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Model())
    await worker.handle_proactive_draft({})
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        assert row.state == "bound_candidate" and row.draft_text == DRAFT
    await _say(chat, LATEST, "rain")
    await worker.handle_proactive_dispatch({})
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        assert row.state == "candidate" and not row.draft_text and not row.sent_at
        assert await db.get(ProactiveDraftBinding, chat.oid) is None
    model = Model(choice, NEW if choice == "recent" else DRAFT)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    for _ in range(2):
        await worker.handle_proactive_draft({})
        await worker.handle_proactive_dispatch({})
    [decision] = model.decisions
    assert LATEST in decision and SOURCE in decision and OTHER not in decision
    if choice == "recent":
        [wording] = model.expressions
        assert LATEST in wording and OLD not in wording
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        sent = (await db.scalars(select(Message).where(Message.text.in_((DRAFT, NEW))))).all()
        if choice == "skip":
            assert row.state == "rejected" and not sent and not model.expressions
        else:
            assert row.state == "sent" and len(sent) == 1
            assert sent[0].window_id == "here" and sent[0].text == model.words


@pytest.mark.parametrize("indent", [None, 12])
async def test_choose_a_time_then_rethink_using_the_newest_information(chat, monkeypatch, indent):
    await _say(chat, UPDATE, "update")
    later = chat.now + timedelta(minutes=27)
    model = Model(json.dumps({"decision": "wait", "after_minutes": 27}, indent=indent))
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    assert len(model.decisions) == 1 and UPDATE in model.decisions[0] and not model.expressions
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        assert row.state == "candidate" and row.not_before == later and row.expires_at == chat.expires
        assert await db.get(ProactiveDraftBinding, row.id) is None
    _at(monkeypatch, chat, later - timedelta(minutes=1))
    welcome = "这边忙完了，我现在想聊地图了。"
    await _say(chat, welcome, "welcome")
    # A new worker must not draft early. No queue-local copy of the chat.
    again = Model()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", again)
    await worker.handle_intent_tick({})
    await worker.handle_proactive_draft({})
    assert not again.decisions
    _at(monkeypatch, chat, later)
    await worker.handle_proactive_draft({})
    [decision] = again.decisions
    assert decision.index(SOURCE) < decision.index(UPDATE) < decision.index(welcome)
    assert "上回我的决定" in decision and "27 分钟" in decision
    assert OLD in again.expressions[0] and "上回我的决定" not in again.expressions[0]
    assert "从那句话算起已过" not in again.expressions[0]
    async with session_scope() as db:
        [row] = (await db.scalars(select(ProactiveOpportunity))).all()
        assert row.draft_text == DRAFT and row.id == chat.oid
        meta = (await db.get_one(ProactiveDraftBinding, row.id)).snapshot
        assert meta["followup_revision"] and not any(s in str(meta) for s in (SOURCE, UPDATE, welcome))
    await worker.handle_proactive_dispatch({})
    async with session_scope() as db:
        [sent] = (await db.scalars(select(Message).where(Message.text == DRAFT))).all()
        assert sent.window_id == "here" and sent.role == "actor"


@pytest.mark.parametrize("change", ["new", "retract", "revoke"])
async def test_check_again_at_the_web_write(chat, monkeypatch, change):
    mid = await _say(chat, LATEST, "rain")
    model = Model("recent", NEW)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    assert len(model.expressions) == 1
    checked = []
    allowed = dispatch.bound_delivery_target_allowed

    async def inject(*args, **kwargs):
        result = await allowed(*args, **kwargs)
        if result and not checked:
            checked.append(True)
            if change == "new":
                await _say(chat, UPDATE, "update")
            else:
                async with session_scope() as db:
                    if change == "revoke":
                        await ConsentService(db).revoke(subject_id=chat.env.subject_id, scope="proactive_contact")
                    else:
                        (await db.get_one(Message, mid)).retracted_at = chat.now
        return result

    monkeypatch.setattr(dispatch, "bound_delivery_target_allowed", inject)
    await worker.handle_proactive_dispatch({})
    assert checked
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        assert not row.draft_text and not row.sent_at
        assert row.state == ("rejected" if change == "revoke" else "candidate")
        assert not await db.scalar(select(Message.id).where(Message.text == NEW))
    model.choice = "skip"
    await worker.handle_proactive_draft({})
    if change == "revoke":
        assert len(model.decisions) == 1
    else:
        assert len(model.decisions) == 2
        after = model.decisions[-1]
        assert (UPDATE in after) == (change == "new")
        assert (LATEST in after) == (change != "retract")


@pytest.mark.parametrize("stage", ["choice", "expression"])
async def test_change_while_queued_never_uses_a_stale_decision(chat, monkeypatch, stage):
    incoming = None
    received = asyncio.Event()
    original = chat.env.app.state.router.stream

    async def observe(*args, messages, **kwargs):
        if any(UPDATE in msg.content for msg in messages) and not _is_choice_call(messages):
            received.set()
        async for event in original(*args, messages=messages, **kwargs):
            yield event

    monkeypatch.setattr(chat.env.app.state.router, "stream", observe)

    async def update():
        nonlocal incoming
        # Let the two turns overlap. The inbound cannot finish speaking
        # until the obsolete proactive draft has released its speaking lease.
        incoming = asyncio.create_task(_say(chat, UPDATE, "changed"))
        await asyncio.wait_for(received.wait(), 10)

    model = Model(before_decision=update if stage == "choice" else None,
                  before_expression=update if stage == "expression" else None)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    assert incoming and await asyncio.wait_for(incoming, 10)
    assert len(model.decisions) == int(stage == "expression") and not model.expressions
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        assert row.state == "candidate" and not row.draft_text and not row.sent_at
        assert await db.get(ProactiveDraftBinding, row.id) is None
        _at(monkeypatch, chat, row.not_before + timedelta(seconds=1))
    new = Model("skip")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", new)
    await worker.handle_proactive_draft({})
    [decision] = new.decisions
    assert UPDATE in decision and not new.expressions


@pytest.mark.parametrize("past", [0, 30])
async def test_explicit_wait_until_or_past_expiry_cannot_retry_early(chat, monkeypatch, past):
    await _say(chat, UPDATE, "changed")
    until_expiry = int((chat.expires - chat.now).total_seconds() // 60)
    model = Model(json.dumps({"decision": "wait", "after_minutes": until_expiry + past}))
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        assert row.state == "candidate" and row.not_before == row.expires_at == chat.expires
    model.choice = "draft"
    _at(monkeypatch, chat, chat.expires - timedelta(seconds=1))
    await worker.handle_proactive_draft({})
    await worker.handle_proactive_dispatch({})
    _at(monkeypatch, chat, chat.expires)
    await worker.handle_proactive_collect({})
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        assert row.state == "expired" and not row.sent_at and not row.draft_text
    assert len(model.decisions) == 1 and not model.expressions


async def test_a_temporarily_unavailable_choice_can_recover_but_an_expired_wish_cannot(chat, monkeypatch):
    model = Model('{"decision":"wait","after_minutes":')
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        assert row.state == "candidate" and not row.sent_at and not row.draft_text
        assert row.not_before < chat.expires
        _at(monkeypatch, chat, row.not_before)
    model.choice = "draft"
    await worker.handle_proactive_draft({})
    assert len(model.decisions) == 2 and len(model.expressions) == 1
    assert "上回我的决定" not in model.decisions[1]
    _at(monkeypatch, chat, chat.expires)
    await worker.handle_proactive_dispatch({})
    async with session_scope() as db:
        assert not (await db.get_one(ProactiveOpportunity, chat.oid)).sent_at
        assert not await db.scalar(select(Message.id).where(Message.text == DRAFT))


@pytest.mark.parametrize("interruption", ["shutdown", "new_worker"])
async def test_an_interrupted_choice_cannot_override_a_new_workers_decision(chat, monkeypatch, interruption):
    from ling.domains.proactive.binding import CLAIM_STALE_SECONDS

    waiting, resume = asyncio.Event(), asyncio.Event()

    async def hold():
        waiting.set()
        await asyncio.wait_for(resume.wait(), 15)

    old = Model(before_decision=hold)
    task = asyncio.create_task(worker.handle_proactive_draft({}, model_router=old))
    try:
        await asyncio.wait_for(waiting.wait(), 10)
        if interruption == "shutdown":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            _at(monkeypatch, chat, chat.now + timedelta(seconds=CLAIM_STALE_SECONDS + 1))
        new = Model("skip")
        await worker.handle_proactive_draft({}, model_router=new)
        assert len(new.decisions) == 1
    finally:
        resume.set()
        await asyncio.gather(task, return_exceptions=True)
    assert not old.expressions
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        assert row.state == "rejected" and not row.draft_text and not row.sent_at


async def _interrupt_worker(config, moment, stage):
    """Exit a separate process after its choice or turn has reached the model."""
    import os
    from pathlib import Path

    from ling.config import Settings
    from ling.infra.db import init_engine
    from tests.integration.conftest import _local_test_database_url

    assert config["database_url"] == _local_test_database_url() and config["db_search_path"].startswith("t_")
    config["data_dir"] = Path(config["data_dir"])
    settings = Settings(**config, env="test", test_mode=True, onebot_ws_port=None, qqbot_enabled=False)
    init_engine(settings)

    async def interrupt():
        os._exit(77)

    model = Model(before_decision=interrupt if stage == "choice" else None,
                  before_expression=interrupt if stage == "turn" else None)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(worker, "get_settings", lambda: settings)
        _at(patch, SimpleNamespace(), datetime.fromisoformat(moment))
        await worker.handle_proactive_draft({}, model_router=model)


@pytest.mark.parametrize("stage", ["choice", "turn"])
async def test_restart_can_repeat_a_choice_but_not_a_possibly_executed_turn(chat, monkeypatch, stage):
    import sys

    from ling.domains.proactive.binding import CLAIM_STALE_SECONDS
    from tests.integration.test_work_restart import _config, _environment

    cfg = _config(chat.env)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c",
        "import asyncio,json,sys\n"
        "from tests.integration.test_followup_reconsideration import _interrupt_worker\n"
        "asyncio.run(_interrupt_worker(*json.load(sys.stdin)))",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, env=_environment(cfg),
    )
    try:
        _, err = await asyncio.wait_for(proc.communicate(json.dumps([cfg, chat.now.isoformat(), stage]).encode()), 40)
        assert proc.returncode == 77, err.decode()[-1000:]
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        assert row.state == "drafting" and not row.draft_text and not row.sent_at
        claim = await db.get_one(ProactiveDraftBinding, chat.oid)
        assert claim.state == "generating" and bool(claim.snapshot.get("choosing")) == (stage == "choice")
    model = Model()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    assert not model.decisions
    _at(monkeypatch, chat, chat.now + timedelta(seconds=CLAIM_STALE_SECONDS + 1))
    for _ in range(2):
        await worker.handle_proactive_draft({})
        await worker.handle_proactive_dispatch({})
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        binding = await db.get_one(ProactiveDraftBinding, row.id)
        outputs = list(await db.scalars(select(Message).where(Message.text == DRAFT)))
        if stage == "choice":
            assert len(model.decisions) == 1 and len(model.expressions) == 1
            assert row.state == "sent" and len(outputs) == 1
        else:
            assert binding.state == "uncertain" and not model.decisions and not outputs


async def test_an_activity_share_waits_for_unread_input_instead_of_borrowing_it(logged_in, monkeypatch):
    from tests.integration.test_independent_activity import (
        _activity,
        _base,
        _candidates,
        _SharingModel,
    )
    from tests.integration.test_work_invitation import _incoming

    transport, wid = await _base(logged_in, monkeypatch)
    await _activity(logged_in, place_id="qa-qingtong", state="completed", evidence_kind="simulated_outcome")
    await worker.handle_proactive_collect({})
    [candidate] = await _candidates()
    before = len(transport.sent)
    mid = await _incoming(logged_in, SimpleNamespace(now=datetime.now(UTC)), wid, LATEST, unread=True)
    model = _SharingModel()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    assert not model.prompts and not model.expressions and len(transport.sent) == before
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, candidate.id)
        assert row.state == "candidate" and any("未读" in r for r in row.last_gate_reasons)
        row.not_before = datetime.now(UTC) - timedelta(seconds=1)
        msg = await db.get_one(Message, mid)
        msg.attention_state, msg.seen_at = "seen", datetime.now(UTC)
    await worker.handle_proactive_draft({})
    [decision] = model.prompts
    assert json.loads(decision)["最近的话题"] == LATEST
    assert LATEST in model.expressions[0]
    async with session_scope() as db:
        (await db.get_one(Message, mid)).text = UPDATE
    await worker.handle_proactive_dispatch({})
    assert len(transport.sent) == before
    [candidate] = await _candidates()
    assert candidate.state == "candidate" and not candidate.draft_text


async def test_recalled_words_are_withdrawn_even_while_the_activity_choice_is_queued(logged_in, monkeypatch):
    from tests.integration.test_independent_activity import _activity, _base, _candidates
    from tests.integration.test_work_invitation import _incoming

    _, wid = await _base(logged_in, monkeypatch)
    await _activity(logged_in, place_id="qa-qingtong", state="completed", evidence_kind="simulated_outcome")
    await worker.handle_proactive_collect({})
    mid = await _incoming(logged_in, SimpleNamespace(now=datetime.now(UTC)), wid, LATEST)
    recalled = []

    async def recall():
        async with session_scope() as db:
            (await db.get_one(Message, mid)).recalled_at = datetime.now(UTC)
            recalled.append(mid)

    model = Model('{"action":"share"}', before_decision=recall)
    await worker.handle_proactive_draft({}, model_router=model)
    assert recalled == [mid] and not model.decisions and not model.expressions
    [candidate] = await _candidates()
    assert candidate.state == "candidate" and not candidate.draft_text and not candidate.sent_at


@pytest.mark.parametrize("stage", ["before", "claimed", "revoked", "after_first", "late_confirmation"])
async def test_only_an_unstarted_platform_delivery_can_start_over(logged_in, monkeypatch, stage):
    from ling.capabilities.delivery import DeliveryService
    from ling.domains.goals import delivery_reconcile
    from ling.infra.models import Operation
    from ling.kernel.bridge import WindowSendGate
    from tests.integration.test_independent_activity import FACT, _base
    from tests.integration.test_independent_onebot import _row
    from tests.integration.test_onebot_loop import CFG
    from tests.integration.test_work_invitation import _incoming

    transport, wid = await _base(logged_in, monkeypatch)
    before = len(transport.sent)
    source = await _row(FACT)
    async with session_scope() as db:
        wish = await service.IntentService(db, actor_id=logged_in.settings.actor_id).propose(
            kind="reach_out", goal="想和对方再聊聊青桐街", source_kind="message", source_ref=f"msg:{source.id}",
            subject_id=logged_in.subject_id, window_id=wid,
        )
    await worker.handle_intent_tick({})
    prefix, suffix = "还想聊青桐街吗？", "那里的梧桐现在什么样了？"
    model = Model("draft", prefix if stage == "late_confirmation" else f"{prefix}\n{suffix}")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    assert FACT in model.decisions[0] and len(model.expressions) == 1
    async with session_scope() as db:
        oid = (await db.get_one(IntentRow, wish.intent_id)).handoff_ref.removeprefix("opportunity:")
        assert (await db.get_one(ProactiveOpportunity, oid)).draft_text == model.words
    changed = []

    async def pace(self, *, first, typing_seconds=0):
        if not changed and ((stage == "before" and first) or (stage == "after_first" and not first)):
            changed.append(await _incoming(logged_in, SimpleNamespace(now=datetime.now(UTC)), wid, LATEST))
        return 0

    monkeypatch.setattr(WindowSendGate, "pace", pace)
    if stage in ("claimed", "revoked"):
        create = DeliveryService.create_operation

        async def interrupt(self, **kwargs):
            op = await create(self, **kwargs)
            if not changed and kwargs["payload"].get("opportunity_id") == oid:
                if stage == "revoked":
                    async with session_scope() as db:
                        await ConsentService(db).revoke(subject_id=logged_in.subject_id, scope="proactive_contact")
                else:
                    await _incoming(logged_in, SimpleNamespace(now=datetime.now(UTC)), wid, LATEST)
                changed.append(op.id)
            return op

        monkeypatch.setattr(DeliveryService, "create_operation", interrupt)
    reconsider = stage in ("before", "claimed")
    if stage == "late_confirmation":
        transport.result = "timeout"
    await worker.handle_proactive_dispatch({})
    if stage == "revoked":
        assert changed and len(transport.sent) == before
        async with session_scope() as db:
            assert (await db.get_one(Operation, changed[0])).state == "cancelled"
            row = await db.get_one(ProactiveOpportunity, oid)
            assert row.state == "rejected" and not row.sent_at and not row.draft_text
            await ConsentService(db).grant(subject_id=logged_in.subject_id, scope="proactive_contact")
        await worker.handle_proactive_draft({})
        await worker.handle_proactive_dispatch({})
        assert len(transport.sent) == before and len(model.decisions) == 1
        return
    if stage == "late_confirmation":
        assert transport.receipt_requested == 1
        async with session_scope() as db:
            row = await db.get_one(ProactiveOpportunity, oid)
            assert row.state == "uncertain" and not row.sent_at
            assert not await db.scalar(select(Message.id).where(Message.text == prefix))
            operation = await db.get_one(Operation, row.delivery_operation_id)
            operation.payload = {**operation.payload, "reconcile_next_at": None}
        transport.confirmed = [{
            "message_id": 903456, "sender": {"user_id": int(CFG.self_id)},
            "message": transport.sent[-1]["body"]["message"], "time": int(datetime.now(UTC).timestamp()),
        }]
        monkeypatch.setattr(delivery_reconcile, "RECONCILE_PAUSE_SECONDS", 0)
        await worker.handle_delivery_reconcile({})
        await worker.handle_delivery_reconcile({})
    elif reconsider:
        assert changed and len(transport.sent) == before
        async with session_scope() as db:
            if stage == "claimed":
                assert (await db.get_one(Operation, changed[0])).state == "cancelled"
            row = await db.get_one(ProactiveOpportunity, oid)
            assert row.state == "candidate" and not row.sent_at and not row.delivery_operation_id and not row.draft_text
        model.choice = "recent"
        model.words = NEW
    else:
        assert changed
    for _ in range(2):
        await worker.handle_proactive_draft({})
        await worker.handle_proactive_dispatch({})
    assert len(transport.sent) == before + 1 and suffix not in str(transport.sent[-1])
    assert len(model.decisions) == len(model.expressions) == (2 if reconsider else 1)
    if reconsider:
        assert LATEST in model.decisions[1]
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, oid)
        if stage == "after_first":
            assert row.state == "failed" and row.delivery_state == "partial"
        else:
            assert row.state == "sent"
        assert row.sent_at and row.delivery_operation_id and not row.acknowledged_message_id
        [saved] = (await db.scalars(select(Message).where(
            Message.window_id == wid, Message.role == "actor",
            Message.text.in_((prefix, NEW, suffix, f"{prefix}\n{suffix}")),
        ))).all()
        assert saved.text == (NEW if reconsider else prefix)
        assert saved.delivery_confirmed_at and saved.text in str(transport.sent[-1]["body"])


async def _voice(chat, monkeypatch, *, pause):
    from tests.integration.test_voice_reply_acceptance import (
        _install_voice_runtime,
        _publish_voice_settings,
        _VoiceModelEndpoint,
        _VoiceTtsEndpoint,
    )

    tts = _VoiceTtsEndpoint(pause=pause)
    previous = chat.env.app.state.router
    _install_voice_runtime(chat.env, monkeypatch, _VoiceModelEndpoint("unused"), tts)
    chat.env.app.state.router = previous
    await _publish_voice_settings(chat.env)
    return tts


@pytest.mark.parametrize("voice", [False, True])
@pytest.mark.parametrize("chat", ["direct", "setting", None], indirect=True)
async def test_web_write_locks_permission_and_source_even_without_extra_recall(chat, monkeypatch, voice):
    from sqlalchemy.exc import DBAPIError

    from ling.capabilities import voice_reply
    from ling.infra.models import ConsentRule, Subject
    from tests.integration.test_memory_policy import _publish

    if voice:
        await _voice(chat, monkeypatch, pause=False)
    await _publish(chat.env, {"memory": {"max_injected_memories": 0}})
    model = Model("draft", ("[speak] " if voice else "") + DRAFT)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    if chat.direct:
        from ling.domains.proactive.service import ProactivityService

        async with session_scope() as db:
            await ProactivityService(db, actor_id=chat.env.settings.actor_id).set_draft(
                chat.oid, text=DRAFT, output_modality="voice" if voice else "text",
            )
    else:
        await worker.handle_proactive_draft({})
        assert len(model.decisions) == 1 and SOURCE not in model.decisions[0]
    target, method = (voice_reply, "record_voice_reply") if voice else (dispatch, "_append_conversation_message")
    append = getattr(target, method)
    locked = set()

    async def check(*args, **kwargs):
        if voice:
            assert args[1].speech_delivery_state == "delivered"
        for label, query in (
            ("permission", select(ConsentRule.id).where(
                ConsentRule.subject_id == chat.env.subject_id, ConsentRule.scope == "proactive_contact",
            )),
            ("source", select(Message.id).where(Message.id == chat.source)),
            ("subject", select(Subject.id).where(Subject.id == chat.env.subject_id)),
        ):
            try:
                async with session_scope() as competing:
                    assert await competing.scalar(query.with_for_update(nowait=True))
            except DBAPIError as exc:
                assert exc.orig.sqlstate == "55P03"
                locked.add(label)
        return await append(*args, **kwargs)

    monkeypatch.setattr(target, method, check)
    await worker.handle_proactive_dispatch({})
    expected = {"permission", "source"}
    if chat.setting or chat.direct:
        expected.add("subject")
    assert locked == expected
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        assert row.state == "sent" and row.output_modality == ("voice" if voice else "text")
        await ConsentService(db).revoke(subject_id=chat.env.subject_id, scope="proactive_contact")


async def test_a_new_message_during_voice_preparation_can_change_an_unsent_choice(chat, monkeypatch):
    from ling.infra.models import SpeechSynthesisJob
    from tests.integration.test_proactive_voice_worker_acceptance import _wait_for_tts

    tts = await _voice(chat, monkeypatch, pause=True)
    model = Model("draft", "[speak] " + DRAFT)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        assert row.output_modality == "voice" and row.draft_text == DRAFT
    task = asyncio.create_task(worker.handle_proactive_dispatch({}))
    try:
        await _wait_for_tts(task, tts)
        await asyncio.wait_for(_say(chat, UPDATE, "changed"), 12)
        tts.release.set()
        await asyncio.wait_for(task, 20)
    finally:
        tts.release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    async with session_scope() as db:
        [job] = (await db.scalars(select(SpeechSynthesisJob))).all()
        voice = await db.get_one(Message, job.message_id)
        assert job.state == "cancelled" and voice.speech_state == "cancelled"
        assert not voice.audio_asset_id and not voice.text and not voice.delivery_confirmed_at
        row = await db.get_one(ProactiveOpportunity, chat.oid)
        assert row.state == "candidate" and not row.sent_at and not row.draft_text
        assert await db.get(ProactiveDraftBinding, row.id) is None
    model.choice = "skip"
    await worker.handle_proactive_draft({})
    await worker.handle_proactive_dispatch({})
    assert len(tts.calls) == len(model.expressions) == 1
    assert len(model.decisions) == 2 and UPDATE in model.decisions[-1]
