"""Timing a new invitation can reflect an actual, still available private exchange."""

import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import (
    ActorEvent,
    MemorySourceForgetMarker,
    Message,
    ProactiveDraftBinding,
    Turn,
    WorkRow,
)
from ling.kernel import scheduled_contact
from ling.kernel.work import invitation_context
from ling.kernel.work.runtime import advance
from ling.ports.config import MemoryPolicy
from tests.integration.test_life_creation import _choose, _erase
from tests.integration.test_life_motives import _visible
from tests.integration.test_life_phase2_simulation import ready_day
from tests.integration.test_scheduled_contact import _clock, _rows
from tests.integration.test_work import Model, get
from tests.integration.test_work_invitation import Choices, _revoke, allow, link, listings
from tests.integration.test_work_invitation import edition as edition
from tests.integration.test_work_invitation import motive_gap as motive_gap
from tests.integration.test_work_invitation import private_days as private_days
from tests.integration.test_work_invitation import route as route
from tests.integration.test_work_invitation import yesterday as yesterday

pytestmark = pytest.mark.w0_web
REPLY = "上回那篇我只看了开头，最近我想先自己写一写。"
AWAY = "稿子等我旅行回来再看吧，我这几天都不方便。"
NOW = "刚收拾完花盆，泡了杯茶。"
NEXT = "没有把手的杯子留在窗台，盛满了昨晚的雨。"


async def _web(env, route, text, *, quote=None, key="reader", sid="here"):
    body = {"client_turn_id": key, "text": text}
    if quote:
        body["reply_to_message_id"] = quote
    result = await env.client.post(f"/v1/sessions/{sid}/turns", json=body)
    assert result.status_code == 200 and "turn.completed" in result.text, result.text
    async with session_scope() as db:
        turn = (await db.scalars(select(Turn).where(Turn.client_turn_id == key, Turn.window_id == sid))).one()
        assert turn.state == "completed"
        msg = (await db.scalars(select(Message).where(Message.turn_id == turn.id, Message.role == "user"))).one()
        assert msg.reply_to_message_id == quote and msg.seen_at is None and msg.attention_state is None
        # Put Web's wall-clock timestamp on the simulated life clock, leaving the
        # actual attention, event provenance and links written by the route intact.
        msg.created_at = route.now - timedelta(hours=1)
        return msg.id


async def _next(env, route, edition, monkeypatch, *, text=REPLY, sid="here", days=3):
    approval = await allow(env, edition, expires_at=(route.now + timedelta(days=days)).isoformat())
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Choices("draft"))
    await worker.handle_scheduled_contact({})
    [item] = await listings(env)
    route.now += timedelta(hours=2)
    _clock(monkeypatch, route.now)
    reply = await _web(env, route, text, quote=item["message_id"])
    route.now += timedelta(hours=22)
    _clock(monkeypatch, route.now)
    await _another_work(env, route, edition, monkeypatch, sid)
    return approval, reply


async def _another_work(env, route, edition, monkeypatch, sid):
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", route)
    await _choose(env, route, {"action": "work", "ref": "m1"})
    async with session_scope() as db:
        wid = (await db.scalars(select(WorkRow.id).where(WorkRow.id != edition[0]))).one()
    settings = worker.get_settings()
    writer = Model(dict(action="write", text=NEXT))
    assert await advance(settings, writer, clock=lambda: route.now)
    ref = (await get(env, wid))["latest"]
    assert await advance(settings, Model(dict(action="submit", ref=ref, note="这次想留住雨声")), clock=lambda: route.now)
    work = await get(env, wid)
    assert work["state"] == "completed", work
    draft = await get(env, wid, f"/artifacts/{ref}")
    assert draft["body"] == NEXT
    await allow(env, (wid, {**edition[1], "window_id": sid, "revision": work["revision"],
                "version": work["version"], "ref": ref, "digest": draft["digest"], "excerpt": "",
                "expires_at": (route.now + timedelta(hours=4)).isoformat()}), key="next")
    return wid, writer.inputs[0]


async def test_a_web_turn_seen_by_this_role_can_inform_timing_only(logged_in, route, edition, monkeypatch):
    mid = await _web(logged_in, route, NOW)
    await allow(logged_in, edition)
    [candidate] = await _rows()
    async with session_scope() as db:
        message = await db.get_one(Message, mid)
        event = (await db.scalars(select(ActorEvent).where(
            ActorEvent.type == "turn.completed", ActorEvent.causation_id == message.turn_id,
        ))).one()
        original = dict(event.payload)
        for changed in (
            {"persona_id": "someone-else"}, {"subject_id": "someone-else"}, {"window_id": "elsewhere"},
            {"origin": "verified_source"}, {"type": "turn.stopped"},
            {"payload": {**original, "attempt": original["attempt"] + 1}},
            {"payload": {**original, "suppressed": True}}, {"payload": {**original, "staged": True}},
        ):
            async with db.begin_nested() as savepoint:
                for field, value in changed.items():
                    setattr(event, field, value)
                await db.flush()
                packet = await scheduled_contact.scheduled_input(db, candidate, route.now)
                assert packet and "recent" not in packet.decision_context, changed
                await savepoint.rollback()
            await db.refresh(event)
        # A role can see a message and deliberately stay silent.
        message.handled_as = "ignored"
        event.payload = {**original, "decision": "silence", "decision_hard": False, "model_status": "ok"}
        await db.flush()
        packet = await scheduled_contact.scheduled_input(db, candidate, route.now)
        assert packet.decision_context["recent"] == NOW
        await db.rollback()
    model = Choices("draft")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_scheduled_contact({})
    assert model.calls[0]["最近对方说"]["原话"] == NOW
    assert NOW not in model.prompts[1]
    [row] = await _rows()
    assert row.state == "sent"


async def test_reconsidering_may_use_the_original_remark_but_not_a_copy_or_an_edited_message(
    logged_in, route, edition, monkeypatch,
):
    mid = await _web(logged_in, route, AWAY)
    await allow(logged_in, edition)
    model = Choices("later", "draft")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_scheduled_contact({})
    [candidate] = await _rows()
    assert AWAY not in candidate.reason and mid not in candidate.reason
    route.now = candidate.not_before
    _clock(monkeypatch, route.now)
    async with session_scope() as db:
        packet = await scheduled_contact.scheduled_input(db, candidate, route.now)
        assert str(packet.decision_context).count(AWAY) == 1
    await _web(logged_in, route, NOW, key="later")
    policy = MemoryPolicy()

    async def memory(_):
        return policy

    monkeypatch.setattr(invitation_context, "published_memory_policy", memory)
    async with session_scope() as db:
        async def decision():
            return await scheduled_contact.scheduled_input(db, candidate, route.now)

        original = await decision()
        assert AWAY in str(original.decision_context) and NOW in str(original.decision_context)
        assert AWAY not in str(original.references) and mid not in str(original.references)
        for restricted in (MemoryPolicy(max_injected_memories=0), MemoryPolicy(gist_mode="records"),
                           MemoryPolicy(max_injected_memories=1)):
            policy = restricted
            fresh = await decision()
            assert AWAY not in str(fresh.decision_context) and fresh.references != original.references
        assert fresh.decision_context["recent"] == NOW
        policy = MemoryPolicy()
        msg = await db.get_one(Message, mid)
        for field, replacement in (
            ("text", "我想读"), ("memory_hidden_at", route.now), ("retracted_at", route.now),
            ("attachments_json", [{"name": "私人附件"}]), ("context_sources", ["private"]),
        ):
            prior = getattr(msg, field)
            setattr(msg, field, replacement)
            await db.flush()
            changed = await decision()
            assert AWAY not in str(changed.decision_context) and changed.references != original.references
            assert "我想读" not in str(changed.decision_context) and changed.decision_context["recent"] == NOW
            setattr(msg, field, prior)
            await db.flush()
        assert (await decision()).references == original.references
    await worker.handle_scheduled_contact({})
    first, second, wording = model.calls
    assert second["上次考虑时听到的原话"] == first["最近对方说"]
    assert second["后来对方说"]["原话"] == NOW
    assert AWAY not in str(wording) and NOW not in str(wording)
    assert len(await listings(logged_in)) == 1


async def test_recheck_while_reconsidering_cannot_reuse_forgotten_words(logged_in, route, edition, monkeypatch):
    mid = await _web(logged_in, route, AWAY)
    await allow(logged_in, edition)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Choices("later"))
    await worker.handle_scheduled_contact({})
    [candidate] = await _rows()
    route.now = candidate.not_before
    _clock(monkeypatch, route.now)
    await _web(logged_in, route, NOW, key="today")
    attempts = []

    class Queued(Choices):
        async def stream(self, config, *, messages, **kwargs):
            if not attempts:
                attempts.append(messages[-1].content)
                async with session_scope() as db:
                    msg = await db.get_one(Message, mid)
                    db.add(MemorySourceForgetMarker(
                        message_id=mid, window_id="here", subject_id=logged_in.subject_id,
                        turn_id=msg.turn_id, forgotten_at=route.now,
                    ))
                await kwargs["recheck_authorization"]()
            async for item in super().stream(config, messages=messages, **kwargs):
                yield item

    model = Queued("pass")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_scheduled_contact({})
    assert AWAY in attempts[0] and not model.calls
    [retry] = await _rows()
    assert retry.state == "candidate"
    route.now = retry.not_before
    _clock(monkeypatch, route.now)
    await worker.handle_scheduled_contact({})
    [current] = model.calls
    assert NOW in str(current) and AWAY not in str(current)
    assert datetime.fromisoformat(current["我上次对这份邀请的决定"]["想再考虑的时间"]) == candidate.not_before
    assert not await listings(logged_in)


async def test_the_three_remarks_share_the_same_recall_budget(logged_in, route, edition, monkeypatch):
    await _next(logged_in, route, edition, monkeypatch)
    await _web(logged_in, route, AWAY, key="away")
    model = Choices("later", "pass")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_scheduled_contact({})
    [_, pending] = await _rows()
    route.now = pending.not_before
    _clock(monkeypatch, route.now)
    await _web(logged_in, route, NOW, key="later")

    async def memory(_):
        return MemoryPolicy(max_injected_memories=budget)

    monkeypatch.setattr(invitation_context, "published_memory_policy", memory)
    async with session_scope() as db:
        for budget in range(4):
            packet = await scheduled_contact.scheduled_input(db, pending, route.now)
            seen = str(packet.decision_context)
            for i, statement in enumerate((NOW, AWAY, REPLY)):
                assert (statement in seen) == (i < budget)
                assert statement not in str(packet.references) and statement not in str(packet.context)
    await worker.handle_scheduled_contact({})
    _, again = model.calls
    assert again["上次考虑时听到的原话"]["原话"] == AWAY
    assert again["上次收到邀请后，对方说"]["原话"] == REPLY
    assert again["后来对方说"]["原话"] == NOW
    assert len(await listings(logged_in)) == 1


async def test_returning_to_an_invitation_keeps_the_readers_words_and_my_own_timing_separate(
    logged_in, route, edition, monkeypatch,
):
    await _next(logged_in, route, edition, monkeypatch)
    model = Choices("later", "later", "draft")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_scheduled_contact({})
    for _ in range(2):
        [_, pending] = await _rows()
        route.now = pending.not_before + timedelta(minutes=3)
        _clock(monkeypatch, route.now)
        await worker.handle_scheduled_contact({})
    first, second, third, wording = model.calls
    field = "我上次对这份邀请的决定"
    assert field not in first
    for past, current in ((first, second), (second, third)):
        assert REPLY in str(current["上次收到邀请后，对方说"])
        assert current[field]["当时"] == past["now"]
        chosen = datetime.fromisoformat(past["now"]) + timedelta(minutes=10)
        assert current[field]["想再考虑的时间"] == chosen.isoformat()
        assert chosen < datetime.fromisoformat(current["now"])
    assert field not in wording and REPLY not in model.prompts[-1]
    assert len(await listings(logged_in)) == 2


async def test_quoted_reply_survives_a_change_of_topic_only_for_the_decision(logged_in, route, edition, monkeypatch):
    await _next(logged_in, route, edition, monkeypatch)
    await _web(logged_in, route, NOW, key="today")
    model = Choices("draft")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_scheduled_contact({})
    assert model.calls, [(r.state, r.last_gate_reasons, r.not_before, r.rejected_reason) for r in await _rows()]
    decision, words = model.calls
    previous, recent = decision["上次收到邀请后，对方说"], decision["后来对方说"]
    assert previous["原话"] == REPLY and recent["原话"] == NOW
    assert previous["当时"] < recent["当时"] < decision["now"]
    assert NOW not in model.prompts[1] and REPLY not in model.prompts[1]
    assert NEXT not in str(model.prompts) and "上次收到邀请后，对方说" not in words
    assert len(await listings(logged_in)) == 2
    async with session_scope() as db:
        for row in await _rows():
            binding = await db.get_one(ProactiveDraftBinding, row.id)
            assert all(s not in str((row.reason, row.draft_text, binding.snapshot)) for s in (REPLY, NOW, NEXT))


async def test_readers_comments_stay_distinct_from_verbatim_manuscript_text(logged_in, route, edition, monkeypatch):
    passage = "缺口转向窗外"
    comment = "这个动词我喜欢。下次等我来问你吧。"
    original = f"「{passage}」\n{comment}"
    _, mid = await _next(logged_in, route, edition, monkeypatch, text=original)
    [_, candidate] = await _rows()
    async with session_scope() as db:
        response = await db.get_one(Message, mid)
        assert response.text == original

        async def feedback(text):
            response.text = text
            await db.flush()
            packet = await scheduled_contact.scheduled_input(db, candidate, route.now)
            return packet.decision_context["previous_invitation_reply"]

        # Quotation marks alone do not authorize discarding the reader's words.
        for other in (f"「这句不是原稿」\n{comment}", f"「{passage}」很贴切。", f"我也想起一句「{passage}」"):
            assert (await feedback(other))["原话"] == other
        fragment = await feedback(f"「{passage}」")
        assert passage not in str(fragment) and "原话" not in fragment
        annotated = await feedback(f"「{passage}」\n我喜欢这句里的「转」")
        assert "我喜欢这句里的「转」" in annotated.values() and passage not in str(annotated)
        await db.rollback()

    model = Choices("pass")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_scheduled_contact({})
    previous = model.calls[0]["上次收到邀请后，对方说"]
    assert comment in previous.values() and passage not in str(model.prompts)
    async with session_scope() as db:
        assert (await db.get_one(Message, mid)).text == original


async def test_reopening_locates_only_the_readers_live_quote_of_this_edition(logged_in, route, edition, monkeypatch):
    grant = await allow(logged_in, edition, expires_at=(route.now + timedelta(days=3)).isoformat())
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Choices("draft"))
    await worker.handle_scheduled_contact({})
    [entry] = await listings(logged_in)
    url = link(edition, grant)
    original = await listings(logged_in, url)
    assert "last_quote" not in original and "last_quote_message_id" not in original
    route.now += timedelta(hours=2)
    _clock(monkeypatch, route.now)
    passage = "缺口转向窗外"
    await _web(logged_in, route, f"「{passage}」\n这句很好。", key="unrelated")
    assert await listings(logged_in, url) == original
    mid = await _web(logged_in, route, f"「{passage}」\n特别喜欢「转」", quote=entry["message_id"])
    opened = await listings(logged_in, url)
    start, end = opened["last_quote"]
    assert opened["body"][start:end] == passage
    assert opened == {**original, "last_quote": [start, end], "last_quote_message_id": mid}
    newer = await _web(logged_in, route, f"「{passage}」\n我又想到了另一个字。", quote=entry["message_id"], key="another")
    assert newer != mid
    assert await listings(logged_in, url) == {**opened, "last_quote_message_id": newer}
    assert [entry] == await listings(logged_in)
    async with session_scope() as db:
        latest = await db.get_one(Message, newer)
        db.add(MemorySourceForgetMarker(message_id=newer, window_id="here", subject_id=logged_in.subject_id,
                                        turn_id=latest.turn_id, forgotten_at=route.now))
    await _web(logged_in, route, "去散步啦。", key="later")
    assert await listings(logged_in, url) == opened
    async with session_scope() as db:
        response = await db.get_one(Message, mid)
        db.add(MemorySourceForgetMarker(message_id=mid, window_id="here", subject_id=logged_in.subject_id,
                                        turn_id=response.turn_id, forgotten_at=route.now))
    assert await listings(logged_in, url) == original
    assert (await _revoke(logged_in, edition, grant)).status_code == 200
    assert (await logged_in.client.get(url)).status_code == 404


def test_location_requires_one_unambiguous_verbatim_passage():
    locate = invitation_context.quote_position
    assert locate("「星星」", "星星星") is None
    assert locate("「星星」\n喜欢", "星星和星星") is None
    assert locate("「星星」很亮", "星星很亮") is None
    assert locate("「星星」\n很亮", "字句已经改了") is None
    assert locate("「星\n星」\n很亮", "🫧雨夜星\n星。") == (3, 6)


async def test_an_invitation_reply_must_still_be_recallable(logged_in, route, edition, monkeypatch):
    approval, mid = await _next(logged_in, route, edition, monkeypatch)
    await _web(logged_in, route, NOW, key="today")
    [_, candidate] = await _rows()
    policy = MemoryPolicy()

    async def memory(_):
        return policy

    monkeypatch.setattr(invitation_context, "published_memory_policy", memory)
    async with session_scope() as db:
        async def decision():
            packet = await scheduled_contact.scheduled_input(db, candidate, route.now)
            assert packet and packet.decision_context["topic"]
            return packet

        original = await decision()
        assert REPLY in str(original.decision_context) and NOW in str(original.decision_context)
        assert REPLY not in str(original.references)
        for restricted in (MemoryPolicy(max_injected_memories=0), MemoryPolicy(gist_mode="active"),
                           MemoryPolicy(gist_mode="records")):
            policy = restricted
            private = await decision()
            assert NOW not in str(private.decision_context) and REPLY not in str(private.decision_context)
        policy = MemoryPolicy(max_injected_memories=1)
        limited = await decision()
        assert limited.decision_context["recent"] == NOW and REPLY not in str(limited.decision_context)
        policy = MemoryPolicy()
        response = await db.get_one(Message, mid)
        parent = await db.get_one(Message, response.reply_to_message_id)
        # Each loss is independent. Keep the latest ordinary remark in the same chat.
        for target, field, replacement in (
            (response, "retracted_at", route.now), (response, "memory_hidden_at", route.now),
            (response, "context_sources", ["private"]), (response, "attachments_json", [{"file": "private"}]),
            (response, "sender_subject_id", "unknown"), (response, "origin", "simulated"),
            (response, "created_at", route.now - timedelta(days=policy.max_retention_days + 1)),
            (response, "reply_to_message_id", None),
            (parent, "delivery_confirmed_at", None), (parent, "recalled_at", route.now),
            (parent, "text", "另一条邀请"),
        ):
            async with db.begin_nested() as savepoint:
                setattr(target, field, replacement)
                await db.flush()
                changed = await decision()
                assert REPLY not in str(changed.decision_context), field
                assert changed.decision_context["recent"] == NOW and changed.references != original.references
                await savepoint.rollback()
            await db.refresh(target)
        assert (await decision()).references == original.references
        async with db.begin_nested() as savepoint:
            response.attention_state = "missed"
            await db.flush()
            assert await scheduled_contact.scheduled_input(db, candidate, route.now) is None
            await savepoint.rollback()
        await db.refresh(response)
        db.add(MemorySourceForgetMarker(message_id=mid, window_id="here", subject_id=logged_in.subject_id,
                                        turn_id=response.turn_id, forgotten_at=route.now))
        await db.flush()
        assert REPLY not in str((await decision()).decision_context)
        await db.rollback()
    assert (await _revoke(logged_in, edition, approval)).status_code == 200
    model = Choices("pass")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_scheduled_contact({})
    assert model.calls[0]["最近对方说"]["原话"] == NOW and REPLY not in str(model.prompts)


@pytest.mark.parametrize("loss", ["other_chat", "expired", "before_words", "before_dispatch"])
async def test_only_a_still_live_invitation_can_influence_sending(logged_in, route, edition, monkeypatch, loss):
    sid = "elsewhere" if loss == "other_chat" else "here"
    approval, mid = await _next(logged_in, route, edition, monkeypatch, sid=sid, days=1 if loss == "expired" else 3)

    async def retract():
        async with session_scope() as db:
            (await db.get_one(Message, mid)).retracted_at = route.now

    model = Choices("draft", "pass", before_words=retract if loss == "before_words" else None)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await asyncio.wait_for(worker.handle_proactive_draft({}), 15)
    if loss in {"other_chat", "expired"}:
        assert REPLY not in str(model.prompts) and len(model.calls) == 2
        await worker.handle_proactive_dispatch({})
        assert (await _rows())[-1].state == "sent"
        return
    assert model.calls[0]["上次收到邀请后，对方说"]["原话"] == REPLY
    assert "后来对方说" not in model.calls[0]
    if loss == "before_words":
        assert len(model.calls) == 1
    else:
        assert len(model.calls) == 2
        assert (await _revoke(logged_in, edition, approval)).status_code == 200
    await worker.handle_proactive_dispatch({})
    [sent, candidate] = await _rows()
    assert sent.state == "sent" and candidate.state == "candidate" and not candidate.delivery_operation_id
    assert not candidate.draft_text
    assert not any(item["id"] != edition[0] for item in await listings(logged_in))
    route.now += timedelta(minutes=2)
    _clock(monkeypatch, route.now)
    await worker.handle_scheduled_contact({})
    assert not model.decisions and REPLY not in model.prompts[-1]
    assert (await _rows())[-1].state == "rejected"


@pytest.mark.parametrize("waiting", ["decision", "wording"])
async def test_a_queued_request_loses_the_readers_previous_reply_but_can_reconsider(
    logged_in, route, edition, monkeypatch, waiting,
):
    approval, _ = await _next(logged_in, route, edition, monkeypatch)
    received = []
    withdrawn = []

    class Queued(Choices):
        async def stream(self, config, *, messages, **kwargs):
            step = "decision" if messages[-1].role == "user" else "wording"
            if not withdrawn and step == waiting:
                withdrawn.append((await _revoke(logged_in, edition, approval)).status_code)
                await kwargs["recheck_authorization"]()
            received.append(step)
            async for item in super().stream(config, messages=messages, **kwargs):
                yield item

    model = Queued("draft", "draft")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_scheduled_contact({})
    assert withdrawn == [200]
    assert received == ([] if waiting == "decision" else ["decision"])
    [_, pending] = await _rows()
    assert pending.state == "candidate" and not pending.draft_text
    assert pending.last_gate_reasons == ["联系资料已变化，稍后重新考虑"]
    assert not await listings(logged_in)
    route.now = pending.not_before
    _clock(monkeypatch, route.now)
    await worker.handle_scheduled_contact({})
    assert received[-2:] == ["decision", "wording"]
    assert REPLY not in str(model.prompts[-2:])
    assert "我上次对这份邀请的决定" not in model.calls[-2]
    [fresh] = await listings(logged_in)
    assert fresh["id"] != edition[0]


async def test_a_month_of_private_life_between_two_invitations(
    logged_in, route, motive_gap, yesterday, edition, monkeypatch,
):
    """Fixed choices test what can happen, including 27 days with no conversation."""
    env = logged_in
    settings = worker.get_settings()
    first = route.now  # the first motive was saved the previous day
    grant = await allow(env, edition, expires_at=(first + timedelta(days=31)).isoformat())
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Choices("draft"))
    await worker.handle_scheduled_contact({})
    [entry] = await listings(env)
    route.now += timedelta(hours=2)
    _clock(monkeypatch, route.now)
    response = "这几天我一直在赶稿，等到下个月，我也许就能有空多读一点了。"
    await _web(env, route, response, quote=entry["message_id"])

    async def messages():
        async with session_scope() as db:
            return list(await db.scalars(select(Message.id).order_by(Message.sequence)))

    pause = "/v1/life/observations/contact-pause"
    assert (await env.client.put(pause, json={"paused": True})).status_code == 200
    before = await messages()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", route)
    thought = "想写写旧柜子里的其他杯碟"
    revised = "想再写一回那只杯子，这回把它放在雨里"
    choices = {
        10: {"decision": "remember_motive", "note": thought, "basis": []},
        19: {"decision": "revise_motive", "ref": "m1", "note": revised, "basis": ["m1"]},
    }
    for day in range(3, 30):
        route.now = first + timedelta(days=day - 2)
        _clock(monkeypatch, route.now)
        await ready_day(settings, env, route.now.date(), "Asia/Shanghai")
        packet = await motive_gap(choices.get(day, {"decision": "pass", "basis": []}), advance=False)
        assert response not in packet
        await worker.handle_scheduled_contact({})
        assert await messages() == before
    assert revised in await _visible(env)
    assert (await env.client.put(pause, json={"paused": False})).status_code == 200
    route.now = first + timedelta(days=28)
    _clock(monkeypatch, route.now)
    wid, materials = await _another_work(env, route, edition, monkeypatch, "here")
    assert revised in materials["授权材料"] and response not in str(materials)
    today = "新稿我能看一眼吗？"
    await _web(env, route, today, key="next-month")
    choice = Choices("draft")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", choice)
    await worker.handle_scheduled_contact({})
    decision, words = choice.prompts
    assert response in decision and today in decision
    assert all(s not in words for s in (response, today, revised, thought, NEXT))
    assert len(await listings(env)) == 2
    assert (await _revoke(env, edition, grant)).status_code == 200
    assert [item["id"] for item in await listings(env)] == [wid]
    await _erase(env, route, yesterday)
    assert not await listings(env)
