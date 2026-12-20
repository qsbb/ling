"""Only the recorded Web choice can identify a silent turn on reconnect."""

import json

import pytest

from ling.contracts.v1 import Origin, TurnState
from ling.domains.conversation.service import ConversationService
from ling.infra import db
from ling.kernel.autonomy import CHOICE_PROMPT
from ling.kernel.turn import ActorSequencer
from ling.models.fake import FakeProvider
from ling.ports.model import ModelChunk
from tests.integration.conftest import read_sse
from tests.integration.test_turn_settlement import INPUT, _facts
from tests.regression.chat_fixture import new_window

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("respond", [True, False])
async def test_replay_keeps_original_web_choice_without_calling_model_again(logged_in, monkeypatch, respond):
    calls = []

    async def stream(self, request):
        choosing = any(CHOICE_PROMPT in (message.content or "") for message in request.messages)
        calls.append("choose" if choosing else "answer")
        output = json.dumps({"respond": respond, "reason": "我听见了", "length": "normal"}) if choosing else "我在。"
        yield ModelChunk(delta=output)
        yield ModelChunk(done=True, finish_reason="stop")

    monkeypatch.setattr(FakeProvider, "stream", stream)
    client = logged_in.client
    path = f"/v1/sessions/{await new_window(logged_in)}/turns"
    first = await read_sse(await client.post(path, json=INPUT))
    assert first[0][1]["decision"] == ("reply" if respond else "silence")
    assert first[0][1]["model_status"] == "ok"
    tid = first[0][1]["turn_id"]
    turn, source, replies, events = await _facts(tid)
    assert turn.state == "completed" and source.handled_reason == "我听见了"
    assert [row.text for row in replies] == (["我在。"] if respond else [])

    replay = await read_sse(await client.post(path, json=INPUT))
    resume = await read_sse(await client.get(f"/v1/turns/{tid}/resume?attempt=1"))
    assert [wire[-1][0] for wire in (first, replay, resume)] == ["turn.completed", "turn.completed", "turn.finished"]
    assert replay[-1][1]["replayed"] is True
    assert all(wire[-1][1]["state"] == "completed" for wire in (first, replay, resume))
    assert (await client.post(f"/v1/turns/{tid}/retry?attempt=1")).status_code == 409
    assert calls == (["choose", "answer"] if respond else ["choose"])
    if respond:
        assert replay[-1][1]["message"]["message_id"] == replies[0].id
        assert resume[-1][1].get("decision") != "silence"
    else:
        assert [wire[-1][1].get("decision") for wire in (first, replay, resume)] == ["silence"] * 3
        assert all(wire[-1][1].get("message") is None for wire in (first, replay, resume))
        event, = events
        assert (event.type, event.origin, event.window_id) == ("turn.completed", "model_inference", turn.window_id)
        assert event.payload["decision"] == "silence" and event.payload["attempt"] == 1
        assert event.payload["message_id"] is None and not event.payload["staged"] and not event.payload["suppressed"]
        assert "我听见了" not in str(event.payload) and INPUT["text"] not in str(event.payload)
        timeline = (await client.get("/v1/actor/timeline")).json()["events"]
        assert [row["summary"] for row in timeline if row["id"] == event.id] == ["本轮未发言"]
    _, same_source, same_replies, same_events = await _facts(tid)
    assert same_source.id == source.id
    assert [m.id for m in same_replies] == [m.id for m in replies]
    assert [e.id for e in same_events] == [e.id for e in events]


async def test_unproven_empty_completion_cannot_borrow_another_choice(logged_in):
    client = logged_in.client
    window = await new_window(logged_in)
    other = await new_window(logged_in)
    async with db.session_scope() as session:
        service = ConversationService(session)
        turn = await service.create_turn(window, client_turn_id=INPUT["client_turn_id"], config_revision=0)
        tid = turn.id
        await service.add_message(window, role="user", text=INPUT["text"], turn_id=tid, handled_as="ignored")
        await service.set_turn_state(tid, TurnState.completed)
        writer = ActorSequencer(
            session, actor_id=logged_in.settings.actor_id, persona_id=logged_in.settings.persona_id,
        )
        for wid, attempt in [(other, 1), (window, 2)]:
            await writer.commit_event(
                type="turn.completed", origin=Origin.model_inference,
                subject_id=logged_in.subject_id, window_id=wid, causation_id=tid,
                payload={"turn_id": tid, "window_id": wid, "attempt": attempt, "decision": "silence"},
            )
    duplicate = await read_sse(await client.post(f"/v1/sessions/{window}/turns", json=INPUT))
    resumed = await read_sse(await client.get(f"/v1/turns/{tid}/resume"))
    for wire in (duplicate, resumed):
        assert wire[-1][1]["state"] == "completed" and wire[-1][1]["turn_id"] == tid
        assert "decision" not in wire[-1][1] and wire[-1][1].get("message") is None


async def test_policy_silence_is_not_attributed_to_a_model(logged_in, monkeypatch):
    from ling.api.routes import chat
    from ling.kernel.autonomy import TurnChoice

    async def policy(*args, **kwargs):
        return TurnChoice(respond=False, reason="当前窗口暂停接话")

    monkeypatch.setattr(chat, "_evaluate_turn_decision", policy)
    client = logged_in.client
    path = f"/v1/sessions/{await new_window(logged_in)}/turns"
    first = await read_sse(await client.post(path, json=INPUT))
    tid = first[0][1]["turn_id"]
    assert first[-1][1]["model_status"] == "not_asked"
    replay = await read_sse(await client.post(path, json=INPUT))
    resume = await read_sse(await client.get(f"/v1/turns/{tid}/resume"))
    assert [wire[-1][1].get("decision") for wire in (first, replay, resume)] == ["silence"] * 3
    _, _, messages, events = await _facts(tid)
    event, = events
    assert not messages and event.origin != "model_inference"
    assert event.payload["model_status"] == "not_asked" and event.payload["decision_hard"] is True


async def test_timeline_distinguishes_explicit_silence_from_zero_chars(logged_in):
    window = await new_window(logged_in)
    payloads = {
        "silent": {"decision": "silence", "chars": 0, "message_id": None, "staged": False, "suppressed": False},
        "early": {"decision": "silence", "decision_hard": True, "model_status": "not_asked"},
        "empty": {"chars": 0},
        "reply": {"decision": "reply", "chars": 6, "model": "dialogue"},
        "deferred": {"deferred": {"turn_id": "deferred"}, "chars": 0},
        "recall": {"recall_result": {"state": "recalled"}, "chars": 0},
        "mixed": {"decision": "silence", "chars": 4},
        "reserved": {"decision": "silence", "message_id": "msg_voice"},
        "staged": {"decision": "silence", "staged": True},
        "held": {"decision": "silence", "suppressed": True},
        "later": {"decision": "silence", "deferred": {"turn_id": "later"}},
        "withdrawal": {"decision": "silence", "recall_result": {"state": "recalled"}},
    }
    ids = {}
    async with db.session_scope() as session:
        writer = ActorSequencer(
            session, actor_id=logged_in.settings.actor_id, persona_id=logged_in.settings.persona_id,
        )
        for name, payload in payloads.items():
            event = await writer.commit_event(
                type="turn.completed", window_id=window, subject_id=logged_in.subject_id,
                origin=Origin.verified_source, causation_id=name, payload=payload,
            )
            ids[event.id] = name
    response = await logged_in.client.get("/v1/actor/timeline")
    assert response.status_code == 200
    summaries = {ids[row["id"]]: row["summary"] for row in response.json()["events"] if row["id"] in ids}
    assert summaries.keys() == payloads.keys()
    assert summaries["reply"] == "完成一轮回复（6 字，dialogue）"
    assert {key for key, text in summaries.items() if text == "本轮未发言"} == {"silent", "early"}
