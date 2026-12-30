"""Drive the real private entries and inspect the adapter's outgoing HTTP bodies."""

import pytest
from sqlalchemy import select
from sqlalchemy import text as sql

from ling.infra.db import session_scope
from ling.infra.models import IntentRow, Message
from ling.kernel.autonomy import CHOICE_PROMPT, Situation
from ling.kernel.private_interaction import PRIVATE_CHOICE_PROMPT, FollowupStream
from tests.integration.conftest import logged_in as logged_in
from tests.integration.conftest import web_env as web_env
from tests.integration.test_onebot_loop import FakeOneBot, _bind, _event_body, _install, _post
from tests.integration.test_tools_turn_wiring import _bind_model, _draft, _publish, _web_turn
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.integration.test_w0_web import _new_session, _send

pytestmark = pytest.mark.w0_web


SILENT = "<<动作 {code} 沉默>>"


def _revisit(topic, reply):
    head = "沉默 | " if reply == SILENT else ""
    tail = "" if reply == SILENT else "\n" + reply
    return f"<<动作 {{code}} {head}再提 30 {topic}>>{tail}"


async def _configure(env, monkeypatch, *, tools=False, availability="available"):
    async def read():
        return Situation(availability=availability)

    monkeypatch.setattr("ling.kernel.autonomy.make_situation_reader", lambda *args, **kwargs: read)
    await _bind_model(env, enabled=tools)
    await _publish(env, await _draft(env, {"dialogue": {"private_may_stay_silent": True}}))


def _prompt(body):
    return "\n".join(m["content"] for m in body["messages"])


@pytest.mark.parametrize("reply", ["那我听着。", SILENT])
@pytest.mark.parametrize("tools", [False, True])
async def test_same_private_request_makes_choice_and_speaks(logged_in, monkeypatch, endpoint, tools, reply, caplog):
    await _configure(logged_in, monkeypatch, tools=tools)
    text = "我想聊聊答辩的事。"
    raw = _revisit("答辩", reply)
    endpoint.script = [({"content": raw}, "stop")]
    events = await _web_turn(logged_in, text=text)
    assert len(endpoint.requests) == 1
    assert "私聊跟进判断 route=dialogue status=parsed" in caplog.text
    assert "对话跟进登记 status=flushed" in caplog.text
    prompt = _prompt(endpoint.requests[0])
    assert PRIVATE_CHOICE_PROMPT in prompt and text in prompt and CHOICE_PROMPT not in prompt
    assert ("tools" in endpoint.requests[0]) is tools
    assert events[0][1]["decision"] == "pending"
    final = next(data for name, data in events if name == "turn.completed")
    silent = reply == SILENT
    assert final["decision"] == ("silence" if silent else "reply")
    assert "".join(data["text"] for name, data in events if name == "delta") == ("" if silent else reply)
    async with session_scope() as session:
        source = await session.scalar(select(Message).where(Message.role == "user"))
        assert source.handled_as == ("ignored" if silent else "replied")
        output = await session.scalar(select(Message.text).where(Message.role == "actor"))
        assert (output or "") == ("" if silent else reply)
        intent = await session.scalar(select(IntentRow).where(IntentRow.source_ref == f"msg:{source.id}"))
        assert intent and "答辩" in intent.goal and intent.window_id == source.window_id


@pytest.mark.parametrize("availability", ["available", "low", "resting"])
@pytest.mark.parametrize("respond", [True, False])
async def test_private_choice_uses_energy_without_forcing_silence(
    logged_in, monkeypatch, endpoint, availability, respond,
):
    await _configure(logged_in, monkeypatch, availability=availability)
    text = "今天的书真好看。"
    reply = "我也喜欢这本书。"
    # Both low and resting describe energy. Neither input simulates actual sleep.
    combined = availability == "available"
    if not combined:
        verdict = '{"respond":true}' if respond else '{"respond":false}'
        endpoint.script.append(({"content": verdict}, "stop"))
    if combined or respond:
        endpoint.script.append(({"content": reply if respond else SILENT}, "stop"))

    events = await _web_turn(logged_in, text=text)
    assert len(endpoint.requests) == (2 if respond and not combined else 1)
    first = _prompt(endpoint.requests[0])
    assert text in first
    assert (CHOICE_PROMPT in first) is not combined
    assert (PRIVATE_CHOICE_PROMPT in first) is combined
    decision = "reply" if respond else "silence"
    assert events[0][1]["decision"] == ("pending" if combined else decision)
    if not combined:
        assert events[0][1]["model_status"] == "ok"
        assert Situation(availability=availability).energy_label in first
        if respond:
            second = _prompt(endpoint.requests[1])
            assert text in second and CHOICE_PROMPT not in second and PRIVATE_CHOICE_PROMPT not in second
    assert events[-1][0] == "turn.completed" and events[-1][1]["decision"] == decision
    assert "".join(data["text"] for name, data in events if name == "delta") == (reply if respond else "")
    async with session_scope() as session:
        output = await session.scalars(select(Message.text).where(Message.role == "actor"))
        assert output.all() == ([reply] if respond else [])


async def test_qq_private_silence_is_not_delivered(logged_in, monkeypatch, endpoint):
    await _configure(logged_in, monkeypatch)
    fake = FakeOneBot()
    _install(logged_in, fake)
    await _bind(logged_in)
    endpoint.script = [({"content": SILENT}, "stop")]
    data = (await _post(logged_in, _event_body())).json()
    assert data["decision"] == "silence" and not fake.sent
    assert len(endpoint.requests) == 1
    assert PRIVATE_CHOICE_PROMPT in _prompt(endpoint.requests[0])


async def test_joined_choice_keeps_deferred_receipt(logged_in, monkeypatch, endpoint):
    await _configure(logged_in, monkeypatch)
    endpoint.script = [({"content": "<<动作 {code} 延后 90>>"}, "stop")]
    events = await _web_turn(logged_in, text="你写完我们再聊。")
    assert len(endpoint.requests) == 1 and PRIVATE_CHOICE_PROMPT in _prompt(endpoint.requests[0])
    assert any(name == "turn.deferred" for name, _ in events)
    assert not any(name == "delta" for name, _ in events)
    async with session_scope() as session:
        source = await session.scalar(select(Message).where(Message.role == "user"))
        assert source.handled_as == "deferred"


@pytest.mark.parametrize("reply", [SILENT, "在呢。"])
async def test_history_shows_whether_the_request_got_a_reply(logged_in, monkeypatch, endpoint, reply):
    await _configure(logged_in, monkeypatch)
    window = await _new_session(logged_in.client)
    endpoint.script = [({"content": reply}, "stop"), ({"content": "我记得。"}, "stop")]
    await _send(logged_in.client, window, "先陪我坐一会儿吧。")
    await _send(logged_in.client, window, "上次我说希望你怎么陪我来着？")
    # A prior assistant message may also make recall available before the reply.
    history = [m["content"] for m in endpoint.requests[-1]["messages"]
               if m["role"] == "user" and "先陪我坐一会儿吧" in m["content"]]
    assert len(history) == 1
    assert ("当时这条没有回复" in history[0]) == (reply == SILENT)


@pytest.mark.parametrize("known_zone", [True, False])
async def test_prior_private_requests_are_dated_at_the_model_boundary(logged_in, monkeypatch, endpoint, known_zone):
    from datetime import UTC, datetime
    from zoneinfo import ZoneInfo

    from ling.domains.conversation.service import ConversationService
    from ling.kernel import env_facts
    from tests.simulation.week import PRIVATE

    await _configure(logged_in, monkeypatch)
    window = await _new_session(logged_in.client)
    endpoint.script = [({"content": "想接着画画。"}, "stop")]
    async def facts(*args, **kwargs):
        if not known_zone:
            return env_facts.EnvFacts(channel="web")
        return env_facts.EnvFacts(
            channel="web", timezone="Asia/Shanghai",
            local_now=datetime(2027, 1, 10, 8, 30, tzinfo=ZoneInfo("Asia/Shanghai")),
        )

    monkeypatch.setattr(env_facts, "collect", facts)
    older = [
        (PRIVATE[0], datetime(2027, 1, 4, 1, tzinfo=UTC)),
        (PRIVATE[2], datetime(2027, 1, 6, 11, 15, tzinfo=UTC)),
        ("刚醒。", datetime(2027, 1, 9, 16, 5, tzinfo=UTC)),
    ]
    async with session_scope() as db:
        for text, when in older:
            message = await ConversationService(db).add_message(
                window, role="user", text=text, sender_subject_id=logged_in.subject_id, handled_as="replied",
            )
            (await db.get(Message, message.message_id)).created_at = when

    events = await _send(logged_in.client, window, PRIVATE[4])
    assert endpoint.requests, events[-1]
    sent = [m["content"] for m in endpoint.requests[-1]["messages"] if m["role"] == "user"]
    first, = [s for s in sent if PRIVATE[0] in s]
    update, = [s for s in sent if PRIVATE[2] in s]
    assert ("2027-01-04" in first and "周一" in first and "09:00" in first and "对方" in first) == known_zone
    assert ("2027-01-06" in update and "周三" in update and "19:15" in update and "对方" in update) == known_zone
    assert all("2027-01-" not in s for s in sent if "刚醒。" in s or PRIVATE[4] in s)
    async with session_scope() as db:
        original = (await db.scalars(select(Message.text).where(
            Message.window_id == window, Message.role == "user",
        ).order_by(Message.sequence))).all()
    assert original == [*(text for text, _ in older), PRIVATE[4]]


async def test_tool_turn_decides_only_after_observation(logged_in, monkeypatch, endpoint):
    await _configure(logged_in, monkeypatch, tools=True)
    endpoint.script = [
        ([{"content": "<<再提 30 手表>>不能发"}, {"tool_calls": [{
            "index": 0, "id": "clock", "type": "function",
            "function": {"name": "clock_now", "arguments": '{"tz":"Asia/Shanghai"}'},
        }]}], "tool_calls"),
        ({"content": "这次我核对过了。"}, "stop"),
    ]
    events = await _web_turn(logged_in, text="手表好像慢了。")
    assert len(endpoint.requests) == 2 and PRIVATE_CHOICE_PROMPT in _prompt(endpoint.requests[0])
    assert endpoint.requests[1]["messages"][-1]["role"] == "tool"
    assert "".join(data["text"] for name, data in events if name == "delta") == "这次我核对过了。"
    async with session_scope() as session:
        assert not await session.scalar(select(IntentRow))


@pytest.mark.parametrize("reply", ["我在。", SILENT])
async def test_followup_database_failure_does_not_lose_private_choice(logged_in, monkeypatch, endpoint, reply):
    await _configure(logged_in, monkeypatch)
    invoked = []

    async def broken(session, **kwargs):
        invoked.append(kwargs["source_ref"])
        await session.execute(sql("SELECT 1 / 0"))

    monkeypatch.setattr("ling.domains.intent.service.record_followup", broken)
    endpoint.script = [({"content": _revisit("手表", reply)}, "stop")]
    events = await _web_turn(logged_in, text="手表好像慢了。")
    assert events[-1][0] == "turn.completed"
    async with session_scope() as session:
        source = await session.scalar(select(Message).where(Message.role == "user"))
        assert invoked == [f"msg:{source.id}"]
        assert source.handled_as == ("ignored" if reply == SILENT else "replied")
        output = await session.scalar(select(Message.text).where(Message.role == "actor"))
        assert (output or "") == ("" if reply == SILENT else reply)


@pytest.mark.parametrize("text", ["1 < 2", "1<<2", "尾巴 <", "尾巴 <<", "abc <<等会回 90>>"])
def test_private_stream_preserves_text_and_other_markers(text):
    stream = FollowupStream()
    assert "".join(stream.feed(c) for c in text) + stream.finish() == text


@pytest.mark.parametrize("raw", [
    "<<再提 30 不在这条消息里的事>>", "<<再提 30 答辩", "<<再提 30 答辩>><<再提 30 答辩>>",
    "<<再提 0 答辩>>", "<<再提 10000 答辩>>",
])
def test_incomplete_or_unattributable_intent_never_leaks_or_schedules(raw):
    stream = FollowupStream()
    assert "".join(stream.feed(c) for c in raw) == ""
    assert stream.followup("答辩") is None
