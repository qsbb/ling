"""A missed meeting, a correction and a reunion in the original Web conversation."""

import json
from datetime import UTC, timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import CommitmentRow, MemoryEpisode, MemoryRow, Message, Operation
from ling.ports.model import ModelChunk
from ling.settings.refresh import current_revision
from ling.settings.user_preferences import save_user_timezone
from tests.integration.test_audience_snapshot import _window
from tests.integration.test_w0_web import _send
from tests.regression.chat_fixture import ReplyProvider, install_provider
from tests.simulation.long_life import START, ZONE, set_clock

pytestmark = pytest.mark.w0_web

MEETING = "去银杏码头等人"
CLAIM = "那天我在银杏码头北门等你，你没来。"
BOUNDARY = "这件事先别追问，等我自己提。"
SHOP = "汀兰琴行"


@pytest.mark.parametrize("explicit", [True, False], ids=["explicit", "natural"])
@pytest.mark.parametrize("speaker", ["self", "roommate"])
async def test_who_missed_the_meeting_after_we_lost_touch(logged_in, monkeypatch, speaker, explicit):
    env = logged_in
    explanation = (
        "银杏码头那次我说错了。我没去，是我失约了。我在汀兰琴行工作，当晚临时加班。"
        if speaker == "self"
        else "银杏码头那次我说错了。没来的是我室友，和你无关。我室友在汀兰琴行工作，当晚临时加班。"
    ) + BOUNDARY
    now = START.astimezone(UTC)
    set_clock(monkeypatch, lambda: now)
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    async with session_scope() as db:
        await save_user_timezone(db, subject_id=env.subject_id, raw=ZONE.key)
        monkeypatch.setattr(worker, "_SECRET_CACHE_REVISION", await current_revision(db))

    async def script(request):
        if request.profile == "memory.extract":
            # The very same proposed fact is wrong in one conversation.
            words = json.loads(request.messages[-1].content)["用户说"]
            candidate = {"slot": "works_at", "value": SHOP, "attribution": "user", "confidence": 0.99}
            text = json.dumps([candidate] if SHOP in words else [], ensure_ascii=False)
        else:
            text = "我在听。"
        yield ModelChunk(delta=text)
        yield ModelChunk(done=True, finish_reason="stop")

    model = ReplyProvider(script)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", install_provider(env, model))
    window = await _window(env, title="老友")

    def dialogue():
        return next(r.messages for r in reversed(model.generations) if r.profile.startswith("dialogue."))

    async def say(wid, text):
        events = await _send(env.client, wid, text)
        assert events[-1][0] == "turn.completed"
        await worker.drain_outbox(only_topic="memory.extract")
        async with session_scope() as db:
            return (await db.scalars(select(Message).where(
                Message.window_id == wid, Message.role == "user", Message.text == text,
            ))).one()

    booking = await say(window, f"/提醒 2031-03-02 09:00 {MEETING}")
    now += timedelta(days=1)
    await worker.drain_outbox(only_topic="commitment.dispatch")
    now += timedelta(days=1)
    complaint = await say(window, CLAIM)
    now += timedelta(days=1)
    correction = await say(window, explanation)
    now += timedelta(days=60)
    if explicit:
        # A plain hello after a gap should not reopen the quarrel. Explicit recall should.
        await say(window, "好久不见。")
        assert all("银杏码头" not in m.content and BOUNDARY not in m.content for m in dialogue())
        now += timedelta(minutes=1)
        await say(window, "你还记得上次在银杏码头的约定吗？我后来怎么解释的？")
    else:
        # Mentioning a concrete past appointment and asking for the explanation is
        # enough context, even without a separate "do you remember" preface.
        await say(window, "好久不见。银杏码头那次约定，我后来怎么解释的？")
    messages = dialogue()
    history = [m.content for m in messages if m.role == "user"]
    prior = history[:-2] if explicit else history[:-1]
    assert len(prior) >= 2 and CLAIM in prior[-2] and explanation in prior[-1]
    assert not any(CLAIM in m.content or explanation in m.content
                   for m in messages if m.role == "assistant")
    system = "\n".join(m.content for m in messages if m.role == "system")
    assert "提醒已送达，履行待核实" in system and "已履行" not in system
    async with session_scope() as db:
        [appointment] = list(await db.scalars(select(CommitmentRow)))
        assert appointment.state == "delivered" and f"message:{booking.id}" in appointment.source_event_ids
        receipt = await db.get_one(Operation, appointment.delivery_operation_id)
        delivered = await db.get_one(Message, receipt.payload["message_id"])
        assert receipt.state == "succeeded" and delivered.text == MEETING and delivered.window_id == window
        episodes = {row.source_message_id: row for row in await db.scalars(select(MemoryEpisode))}
        for source in (complaint, correction):
            assert episodes[source.id].turn_id == source.turn_id
        facts = list(await db.scalars(select(MemoryRow).where(MemoryRow.slot == "works_at")))
        expected = [(SHOP, correction.id)] if speaker == "self" else []
        assert [(r.value, r.source_message_id) for r in facts] == expected

    peer = await _window(env, title="另一个私聊窗口")
    await say(peer, "我现在在哪上班？")
    prompt = "\n".join(m.content for m in dialogue())
    assert (SHOP in prompt) == (speaker == "self")
    assert BOUNDARY not in prompt and CLAIM not in prompt and MEETING not in prompt


def test_past_speech_requires_a_retrospective_question():
    from ling.domains.memory.recall_query import asks_for_earlier_conversation

    assert asks_for_earlier_conversation("上回比赛，你当时怎么回应的呀？")
    assert not asks_for_earlier_conversation("比赛那次的误会，我现在该怎么解释呢？")
    assert not asks_for_earlier_conversation("我不想再提那次的事。好久不见。")


@pytest.mark.parametrize("text", [
    "这个想法之前在哪里聊过、具体说过什么？",
    "我俩那天在哪儿提到过这段曲子来着？",
    "我们最初是在哪个群说的？",
    "你是在哪儿提过这件事的？",
    "我们上回在哪提过这个想法？",
    "之前我们分别说过什么？",
    "上回我们特别提到过什么？",
    "昨天我们具体聊了什么？",
    "这个是上回聊到的，接着说吧。",
])
def test_locating_a_past_exchange_is_a_request_for_history(text):
    from ling.domains.memory.recall_query import asks_for_earlier_conversation

    assert asks_for_earlier_conversation(text)


@pytest.mark.parametrize("text", [
    "他们之前在哪里聊过，我也不知道。",
    "之前她们在哪聊过我也不知道。",
    "不必回查上回在哪提过这个想法了。",
    "我想知道我们明天在哪里聊这段曲子。",
    "我刚问的是在哪里聊比较方便。",
    "不用帮我查我们之前聊过什么。",
    "别回顾我们之前聊过的话，换个话题吧。",
    "把这段话翻译成英语：你是在哪儿提过这件事的？",
    "润色“之前在哪里说过这件事”这句台词。",
    "请把「你还记得上次我们说过什么吗」翻成法语。",
    "之前在书店看到一个牌子，写着明天来聊聊。",
    "你想在哪里聊？",
])
def test_other_peoples_speech_supplied_text_and_declines_do_not_reopen_history(text):
    from ling.domains.memory.recall_query import asks_for_earlier_conversation

    assert not asks_for_earlier_conversation(text)
