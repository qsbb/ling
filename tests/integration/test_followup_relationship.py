"""A follow-up can depend on relationship material absent from both sides of the chat."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.consent.service import ConsentService
from ling.infra.db import session_scope
from ling.infra.models import (
    IntentRow,
    Message,
    ProactiveOpportunity,
    Window,
    WindowDialogueOverride,
)
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_exchange_reflection import Script, configure, drain, extract
from tests.integration.test_followup_reconsideration import Model, _at, _is_choice_call, _say
from tests.integration.test_proactive_dispatch_policy import _publish_dialogue
from tests.integration.test_relationship_settings import BASE, save

pytestmark = pytest.mark.w0_web
DETAIL = "石桥下的纸灯"
TOPIC = f"想问问他{DETAIL}画好没有。"
WORDS = f"{DETAIL}画好了吗？"


@pytest.fixture
async def conversation(logged_in, monkeypatch):
    env = logged_in
    chat = SimpleNamespace(env=env, url=BASE + "person/" + env.subject_id, silent=False, waiting=None)
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    await _publish_dialogue(env, {"proactive_daily_limit": 5})
    async with session_scope() as db:
        db.add(Window(id="here", actor_id=env.settings.actor_id, subject_id=env.subject_id,
                      visibility="subject_private", persona_id=env.settings.persona_id, title="画室"))
        await ConsentService(db).grant(subject_id=env.subject_id, scope="proactive_contact")

    async def think(config, *, messages, **kwargs):
        answer = "好呀。"
        if _is_choice_call(messages):
            chat.observed = DETAIL in "\n".join(m.content for m in messages)
            if chat.waiting:
                await chat.waiting()
            answer = json.dumps({
                "respond": not chat.silent, "reason": "想改天再问",
                "followup": getattr(chat, "followup", {
                    "after_minutes": 60, "goal": TOPIC if chat.observed else "聊聊近况",
                }),
            }, ensure_ascii=False)
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=answer)

    monkeypatch.setattr(env.app.state.router, "stream", think)
    _at(monkeypatch, chat, datetime.now(UTC) + timedelta(minutes=1))
    return chat


@pytest.mark.parametrize("silent", [False, True])
async def test_malformed_followup_preserves_the_current_turn_only(conversation, silent):
    chat = conversation
    chat.silent = silent
    chat.followup = {"after_minutes": True, "goal": "以后再说"}
    mid = await _say(chat, "我今天在整理画册。", "invalid-time")
    async with session_scope() as db:
        source = await db.get_one(Message, mid)
        replies = await db.scalars(select(Message.text).where(
            Message.turn_id == source.turn_id, Message.role == "actor", Message.text != "",
        ))
        assert list(replies) == ([] if silent else ["好呀。"])
        assert not await db.scalar(select(IntentRow.id).where(IntentRow.source_ref == "msg:" + mid))


@pytest.mark.parametrize("withdraw", [False, True])
async def test_a_persons_own_clarification_depends_on_their_original_message(conversation, monkeypatch, withdraw):
    chat = conversation
    with monkeypatch.context() as mp:
        mp.setattr(chat.env.app.state.router, "stream", Script().stream)
        mid = await _say(chat, f"我刚才没有生气，只是在画{DETAIL}。", "explanation")
    async with session_scope() as db:
        source = await db.get_one(Message, mid)
        await worker.handle_relationship_update({
            "subject_id": chat.env.subject_id, "window_id": source.window_id,
            "turn_id": source.turn_id, "user_text": source.text,
        })
    await _say(chat, "上次的事有空再说。", "source")
    assert chat.observed
    if withdraw:
        async with session_scope() as db:
            (await db.get_one(Message, mid)).retracted_at = chat.now
    _at(monkeypatch, chat, chat.now + timedelta(minutes=61))
    await worker.handle_intent_tick({})
    model = Model(words=WORDS)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    await worker.handle_proactive_dispatch({})
    async with session_scope() as db:
        sent = list(await db.scalars(select(Message.id).where(Message.text == WORDS)))
        assert len(sent) == len(model.decisions) == len(model.expressions) == (0 if withdraw else 1)


async def _wish(chat):
    mid = await _say(chat, "上次的事有空再说。", "source")
    assert chat.observed
    async with session_scope() as db:
        assert not any(DETAIL in text for text in await db.scalars(select(Message.text)))
        intent = await db.scalar(select(IntentRow).where(IntentRow.source_ref == "msg:" + mid))
        if chat.waiting:
            assert not intent
            return
        assert intent.goal == TOPIC and intent.followup_sources
        assert DETAIL not in str(intent.followup_sources) + str(intent.rationale)
        chat.intent = intent.id


async def _handoff(chat, monkeypatch):
    _at(monkeypatch, chat, chat.now + timedelta(minutes=61))
    await worker.handle_intent_tick({})


async def _draft_then_change(chat, monkeypatch, change):
    model = Model(words=WORDS)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    assert len(model.decisions) == len(model.expressions) == 1
    await change()
    await worker.handle_proactive_dispatch({})
    # A draft reset alone would let the old intent recreate its wording.
    _at(monkeypatch, chat, chat.now + timedelta(minutes=2))


async def _check_delivery(chat, monkeypatch, *, allowed, before_decision=None):
    model = Model(words=WORDS, before_decision=before_decision)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    await worker.handle_proactive_dispatch({})
    async with session_scope() as db:
        linked = await db.get_one(IntentRow, chat.intent)
        row = await db.get_one(ProactiveOpportunity, linked.handoff_ref.removeprefix("opportunity:"))
        assert not row.reason
        sent = list(await db.scalars(select(Message.id).where(Message.text == WORDS)))
        if allowed:
            assert row.state == "sent" and len(sent) == 1
            assert TOPIC in model.decisions[0] and TOPIC in model.expressions[0]
        else:
            assert not sent and not model.decisions and not model.expressions
            assert row.state == "rejected" and not row.draft_text and not linked.goal


async def _switch_persona(chat):
    selected = await chat.env.client.post("/v1/personas", json={
        "display_name": "邻居", "system_prompt": "喜欢剪纸。",
    })
    assert selected.status_code == 201
    async with session_scope() as db:
        db.add(WindowDialogueOverride(window_id="here", updated_by="test",
                                      overrides={"persona_id": selected.json()["persona_id"]}))


@pytest.mark.parametrize("change", ["setting", "role", "source", "grant", "new_message", "elsewhere"])
async def test_preview_rechecks_the_draft_without_delivering_or_retiring_it(conversation, monkeypatch, change):
    chat = conversation
    client = chat.env.client
    assert (await save(client, chat.url, DETAIL)).status_code == 200
    await _wish(chat)
    await _handoff(chat, monkeypatch)
    model = Model(words=WORDS)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})

    async def check(visible):
        panel = await client.get("/v1/dashboard")
        assert panel.status_code == 200
        contact = panel.json()["sections"]["proactive"]
        assert contact["status"] == ("ok" if visible else "empty")
        assert (WORDS in str(contact)) == visible
        for view in ("participant", "operator"):
            response = await client.get("/v1/proactive", params={"view": view})
            assert response.status_code == 200
            assert (WORDS in response.text) == visible
            assert bool(response.json()["pending"]) == visible
            [record] = response.json()["recent"]
            assert bool(record.get("preview_unavailable")) == (not visible)
            assert DETAIL not in str(response.json()["recent"])

    await check(True)
    if change == "setting":
        assert (await save(client, chat.url)).status_code == 200
        assert (await save(client, chat.url, DETAIL)).status_code == 200
    elif change == "role":
        await _switch_persona(chat)
    elif change == "source":
        async with session_scope() as db:
            intent = await db.get_one(IntentRow, chat.intent)
            (await db.get_one(Message, intent.source_ref.removeprefix("msg:"))).memory_hidden_at = chat.now
    elif change == "grant":
        async with session_scope() as db:
            await ConsentService(db).revoke(subject_id=chat.env.subject_id, scope="proactive_contact")
    elif change == "new_message":
        await _say(chat, "换个话题吧。", "update")
    else:
        async with session_scope() as db:
            db.add(Window(id="other", actor_id=chat.env.settings.actor_id, subject_id=chat.env.subject_id,
                          visibility="subject_private", persona_id=chat.env.settings.persona_id, title="另一处"))
        await _say(chat, "换个话题吧。", "update", sid="other")
    await check(change == "elsewhere")
    async with session_scope() as db:
        intent = await db.get_one(IntentRow, chat.intent)
        row = await db.get_one(ProactiveOpportunity, intent.handoff_ref.removeprefix("opportunity:"))
        assert intent.goal == TOPIC and row.state == "bound_candidate" and row.draft_text == WORDS
        assert not row.delivery_operation_id and not row.sent_at
        assert not await db.scalar(select(Message.id).where(Message.text == WORDS))
    assert len(model.decisions) == len(model.expressions) == 1


@pytest.mark.parametrize("choice", ["wait", "skip", "invalid"])
async def test_distinguish_choosing_to_wait_from_a_retry_or_giving_up(conversation, monkeypatch, choice):
    chat = conversation
    client = chat.env.client
    assert (await save(client, chat.url, DETAIL)).status_code == 200
    await _wish(chat)
    await _handoff(chat, monkeypatch)
    model = Model(choice=json.dumps({"decision": choice, "after_minutes": 20}) if choice == "wait" else choice,
                  words=WORDS)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})

    async def inspect():
        response = await client.get("/v1/proactive")
        assert response.status_code == 200
        body = response.json()
        assert DETAIL not in str(body["recent"])
        [record] = body["recent"]
        return body["pending"], record

    pending, record = await inspect()
    assert not record["web_saved"] and not record["receipt"]
    assert len(model.decisions) == 1 and not model.expressions
    if choice == "skip":
        assert not pending and record["state"] == "rejected"
        assert record["terminal_reason"] == "角色选择这次不联系"
        return
    [item] = pending
    assert record["state"] == "candidate" and not item["draft_available"]
    assert not record["terminal_reason"] and not item["draft_text"]
    if choice == "invalid":
        assert not item.get("reconsider_at")
        assert "暂未取得有效的联系决定" in str(record["gate"]["reasons"])
        return
    later = chat.now + timedelta(minutes=20)
    assert item["reconsider_at"] == later.isoformat()
    assert await inspect() == (pending, record)
    _at(monkeypatch, chat, later)
    model.choice = "draft"
    await worker.handle_proactive_draft({})
    pending, _ = await inspect()
    [item] = pending
    assert not item.get("reconsider_at") and item["draft_text"] == WORDS
    await worker.handle_proactive_dispatch({})
    pending, record = await inspect()
    assert not pending and record["web_saved"] and record["state"] == "sent"
    assert len(model.decisions) == 2 and len(model.expressions) == 1


@pytest.mark.parametrize("legacy", [True, False])
async def test_a_vague_draft_does_not_bypass_a_boundary_on_the_original_topic(conversation, monkeypatch, legacy):
    from ling.domains.relationship.service import RelationshipService

    chat = conversation
    assert (await save(chat.env.client, chat.url, DETAIL)).status_code == 200
    await _wish(chat)
    await _handoff(chat, monkeypatch)
    model = Model(words="要继续聊上次的事吗？")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    async with session_scope() as db:
        if legacy:
            relation = await RelationshipService(db, actor_id=chat.env.settings.actor_id).state(chat.env.subject_id)
            relation.boundaries = [DETAIL]
        else:
            from ling.domains.relationship.preferences import save_preference

            await save_preference(
                db, actor_id=chat.env.settings.actor_id, subject_id=chat.env.subject_id, scope="private",
                kind="boundary", proactive_only=True, text=DETAIL, state="active",
            )
        linked = await db.get_one(IntentRow, chat.intent)
        row = await db.get_one(ProactiveOpportunity, linked.handoff_ref.removeprefix("opportunity:"))
        assert not row.reason and row.draft_text == model.words
    await worker.handle_proactive_dispatch({})
    async with session_scope() as db:
        saved = await db.get_one(ProactiveOpportunity, row.id)
        assert saved.state == "rejected" and "话题边界" in saved.rejected_reason
        assert not await db.scalar(select(Message.id).where(Message.text == model.words))


@pytest.mark.parametrize("change", ["keep", "pending_choice", "silent", "restore_same", "queued", "draft", "persona"])
async def test_a_revoked_setting_cannot_return_via_an_old_choice(conversation, monkeypatch, change):
    chat = conversation
    assert (await save(chat.env.client, chat.url, DETAIL)).status_code == 200

    async def withdraw():
        assert (await save(chat.env.client, chat.url)).status_code == 200

    chat.silent = change == "silent"
    chat.waiting = withdraw if change == "pending_choice" else None
    await _wish(chat)
    if change == "pending_choice":
        return
    if change in {"silent", "restore_same"}:
        await withdraw()
        if change == "restore_same":
            assert (await save(chat.env.client, chat.url, DETAIL)).status_code == 200
    await _handoff(chat, monkeypatch)
    if change in {"draft", "persona"}:
        await _draft_then_change(chat, monkeypatch, withdraw if change == "draft" else lambda: _switch_persona(chat))
    await _check_delivery(chat, monkeypatch, allowed=change == "keep",
                          before_decision=withdraw if change == "queued" else None)


@pytest.mark.parametrize("change", ["view", "habit", "source", "reappraisal", "other_view", "same_role", "new_role"])
async def test_recheck_the_particular_view_under_the_effective_persona(conversation, monkeypatch, change):
    chat = conversation
    client = chat.env.client
    if change in {"source", "reappraisal"}:
        assert (await save(client, chat.url, "曾一起画过画。")).status_code == 200
    if change == "same_role":
        await _switch_persona(chat)
    await configure(chat.env, "explicit")

    async def reflect(item, words="我最近在学画夜景。"):
        model = Script()
        model.answers = [item]
        with monkeypatch.context() as mp:
            mp.setattr(worker, "_MEMORY_ROUTER", model)
            mp.setattr(chat.env.app.state.router, "stream", model.stream)
            await extract(chat.env, "here", words)
            await drain()

    async def withdraw():
        path = "/v1/relationship/reflections/here"
        view = (await client.get(path)).json()["current"]
        if change == "source":
            path += "/sources/" + view["evidence"][0]["message_id"]
        assert (await client.delete(path, params={"revision": view["revision"]})).status_code == 200

    if change == "habit":
        await reflect({"relationship": {"habit": "画画", "view": DETAIL, "change": "想听他聊聊"}})
    else:
        await reflect({"reflection": f"也许他想画{DETAIL}。"})
    await _wish(chat)
    if change == "other_view":
        await reflect({"reflection": "也许他还想试试画海。"}, "我准备去海边写生。")
    await _handoff(chat, monkeypatch)
    if change == "reappraisal":
        await _draft_then_change(chat, monkeypatch, withdraw)
    elif change == "new_role":
        await _switch_persona(chat)
    elif change in {"view", "habit", "source"}:
        await withdraw()
    await _check_delivery(chat, monkeypatch, allowed=change in {"other_view", "same_role"})
