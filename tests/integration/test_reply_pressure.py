"""A speaker can distinguish a wish from hurrying the reader before any words escape."""

import json
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import Message
from ling.kernel.self_recall import RECALL_PROMPT
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk, ModelError, ModelErrorKind, ModelTarget
from tests.integration.test_independent_activity import _base
from tests.integration.test_independent_onebot import _qq
from tests.integration.test_reply_failure_diagnosis import _is_choice_call
from tests.integration.test_voice_reply_acceptance import (
    _actor_messages,
    _completed_message,
    _install_voice_runtime,
    _publish_voice_settings,
    _start_web_turn,
    _VoiceModelEndpoint,
    _VoiceTtsEndpoint,
)
from tests.integration.test_w0_web import _new_session, _send

WISH = "快点儿好起来呀。"
RAIN = "赶紧下雨吧，小苗都蔫了。"
HURRY = "别磨蹭了，马上把作业交了！"
BOOK = "我把书带来了。"


async def _boundary(client, text="催促"):
    r = await client.post("/v1/relationship/preferences/boundary", json={"text": text})
    assert r.status_code == 200
    return r.json()


def _reply(env, monkeypatch, draft, review, *, hook=None):
    calls = []
    router = env.app.state.router
    original = router.stream

    async def stream(config, *, profile, messages, **kwargs):
        target = ModelTarget("example", "writer", profile, config.revision, fallback_used=True)
        if messages[0].content == RECALL_PROMPT:
            answer = '{"action":"continue"}'
        elif _is_choice_call(messages):
            answer = '{"respond":true,"reason":"有话想说。"}'
        elif profile.startswith("dialogue."):
            if kwargs.get("pinned_target"):
                calls.append((target, messages, kwargs))
                if hook:
                    await hook()
                answer = review
            else:
                answer = draft
        else:
            async for event in original(config, profile=profile, messages=messages, **kwargs):
                yield event
            return
        result = StreamOutcome(target=target, text=answer, finish_reason="stop")
        yield ModelChunk(delta=answer), result
        yield ModelChunk(done=True, finish_reason="stop"), result

    monkeypatch.setattr(router, "stream", stream)
    return calls


@pytest.mark.parametrize(("parts", "flags", "expected"), [
    ([WISH], [False], WISH),
    ([RAIN], [False], RAIN),
    ([HURRY], [True], None),
    ([WISH, HURRY, BOOK], [False, True, False], WISH + BOOK),
    (["他说“还不快点交？”，我让他等等。", BOOK], [False, False], "他说“还不快点交？”，我让他等等。" + BOOK),
])
async def test_review_checks_the_whole_draft_before_web_stream_or_history(logged_in, monkeypatch, parts, flags, expected):
    client = logged_in.client
    sid = await _new_session(client)
    await _boundary(client)
    calls = _reply(logged_in, monkeypatch, "".join(parts), json.dumps({"催对方": flags}, ensure_ascii=False))
    events = await _send(client, sid, "我在紫藤架下等车。")
    event, outcome = events[-1]
    assert event == "turn.completed"
    assert not any(name == "delta" for name, _ in events)
    assert HURRY not in str(events)
    assert (outcome["message"] or {}).get("text") == expected
    assert (outcome.get("decision") == "boundary_blocked") == (expected is None)
    history = (await client.get(f"/v1/sessions/{sid}/messages")).json()["messages"]
    assert [m["text"] for m in history if m["role"] == "actor"] == ([expected] if expected else [])
    [(target, messages, options)] = calls
    assert options["pinned_target"] == target and not options["allow_fallback"]
    assert not options.get("tools") and "紫藤架" not in str(messages)
    assert [m.role for m in messages] == ["system", "user"]
    assert json.loads(messages[-1].content.split("\n", 1)[1]) == {"回复": parts}


async def test_review_is_limited_to_the_requested_behavior_and_cannot_clear_topic_rules(logged_in, monkeypatch):
    client = logged_in.client
    sid = await _new_session(client)
    calls = _reply(logged_in, monkeypatch, "月考取消了。" + BOOK, '{"催对方":[false,false]}')
    await _boundary(client, "月考")
    assert (await _send(client, sid, "上回的事呢？"))[-1][1]["message"]["text"] == BOOK
    assert not calls
    await _boundary(client)
    assert (await _send(client, sid, "还有什么事吗？"))[-1][1]["message"]["text"] == BOOK
    assert len(calls) == 1


async def test_onebot_only_sends_and_persists_the_kept_sentences(logged_in, monkeypatch):
    transport, _ = await _base(logged_in, monkeypatch)
    await _boundary(logged_in.client)
    calls = _reply(logged_in, monkeypatch, HURRY + BOOK, '{"催对方":[true,false]}')
    previous = len(transport.sent)
    result = await _qq(logged_in, 681013, "刚刚收拾完书桌。")
    sent = str(transport.sent[previous:])
    assert result["delivered"] and BOOK in sent and HURRY not in sent
    assert len(calls) == 1
    async with session_scope() as db:
        saved = await db.scalar(select(Message.text).where(
            Message.turn_id == result["turn_id"], Message.role == "actor",
        ))
    assert saved == BOOK


@pytest.mark.parametrize("change", ["release", "add_topic", "stop", "withdraw_input"])
async def test_late_review_cannot_undo_a_new_choice(logged_in, monkeypatch, change):
    client = logged_in.client
    sid = await _new_session(client)
    rule = await _boundary(client)

    async def change_during_review():
        if change == "release":
            result = await client.patch(f"/v1/relationship/preferences/{rule['id']}", json={"state": "disabled"})
            assert result.status_code == 200
        elif change == "add_topic":
            await _boundary(client, "月考")
        elif change == "withdraw_input":
            async with session_scope() as db:
                row = await db.scalar(select(Message).where(Message.window_id == sid, Message.role == "user"))
                row.memory_hidden_at = datetime.now(UTC)
        else:
            async with session_scope() as db:
                tid = await db.scalar(select(Message.turn_id).where(Message.window_id == sid, Message.role == "user"))
            assert (await client.post(f"/v1/turns/{tid}/stop?attempt=1")).status_code == 200

    body = HURRY + "月考取消了。" + BOOK
    calls = _reply(logged_in, monkeypatch, body, '{"催对方":[true,false,false]}', hook=change_during_review)
    events = await _send(client, sid, "你回来了？")
    assert len(calls) == 1
    if change == "withdraw_input":
        assert events[-1][0] == "turn.stopped" and BOOK not in str(events)
        assert not any(row.text for row in await _actor_messages(sid))
    elif change == "stop":
        assert events[-1][0] == "turn.stopped" and BOOK not in str(events)
        [interrupted] = await _actor_messages(sid)
        assert interrupted.state == "stopped" and interrupted.text == ""
    else:
        [message] = await _actor_messages(sid)
        assert message.text == events[-1][1]["message"]["text"] == (body if change == "release" else BOOK)


@pytest.mark.parametrize("boundary", ["催促", "月考"])
async def test_removal_cannot_turn_an_inline_example_into_a_voice_request(logged_in, monkeypatch, boundary):
    sid = await _new_session(logged_in.client)
    await _boundary(logged_in.client, boundary)
    omitted = HURRY if boundary == "催促" else "今天月考。"
    calls = _reply(logged_in, monkeypatch, omitted + "[speak]" + BOOK, '{"催对方":[true,false]}')
    events = await _send(logged_in.client, sid, "我想看例子。")
    assert bool(calls) == (boundary == "催促")
    message = _completed_message(events)
    assert message["output_modality"] == "text" and message["text"] == "[speak]" + BOOK
    assert omitted not in str(events)


@pytest.mark.parametrize("offline", [True, False])
async def test_unavailable_review_preserves_existing_boundary_and_logs_only_status(logged_in, monkeypatch, caplog, offline):
    client = logged_in.client
    sid = await _new_session(client)
    await _boundary(client)

    async def unavailable():
        raise ModelError(ModelErrorKind.unavailable, "模型端的隐私信息")

    with caplog.at_level("INFO", logger="ling.kernel.reply_pressure"):
        calls = _reply(logged_in, monkeypatch, "快点交作业！" + BOOK, '{"催对方":[false]}',
                       hook=unavailable if offline else None)
        events = await _send(client, sid, "雨停了吗？")
    assert len(calls) == 1 and events[-1][1]["message"]["text"] == BOOK
    logs = [r.getMessage() for r in caplog.records if r.name == "ling.kernel.reply_pressure"]
    expected = ModelErrorKind.unavailable.value if offline else "format"
    assert len(logs) == 1 and f"reason={expected}" in logs[0]
    assert all(secret not in str(logs) for secret in (BOOK, "快点交作业", "模型端的隐私信息"))


@pytest.mark.parametrize(("draft", "flags", "spoken"), [
    (BOOK + "<speech>" + HURRY + "</speech>", [False, True], BOOK),
    (HURRY + BOOK, [True, False], BOOK),
    (BOOK + "<speech>书给你带来啦</speech>", [False, False], "书给你带来啦"),
    (HURRY, [True], None),
])
async def test_only_reviewed_words_reach_synthesis(logged_in, monkeypatch, draft, flags, spoken):
    model = _VoiceModelEndpoint(json.dumps({"催对方": flags}, ensure_ascii=False))
    model.script.append(({"content": "<<动作 {code} 语音>>\n" + draft}, "stop"))
    tts = _VoiceTtsEndpoint()
    _install_voice_runtime(logged_in, monkeypatch, model, tts)
    await _publish_voice_settings(logged_in)
    await _boundary(logged_in.client)
    sid, events = await _start_web_turn(logged_in)
    assert len(model.requests) == 2 and not model.requests[-1].get("tools")
    assert HURRY not in str(events)
    if spoken:
        assert _completed_message(events)["speech_state"] == "ready"
        assert [row.text for row in await _actor_messages(sid)] == [BOOK]
        assert [req["text"] for req in tts.calls] == [spoken]
    else:
        assert not tts.calls and not await _actor_messages(sid)
