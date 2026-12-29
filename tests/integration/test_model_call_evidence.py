"""Caller identity, the actual request, and delivery each require separate evidence."""

from dataclasses import replace

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import InboundDiagnostic, MemoryRow, Message, utcnow
from ling.models.call_evidence import record_delivery, track_calls
from ling.ports.model import ChatMessageIn, ModelChunk, ModelError
from tests.integration.test_logs_api import _login_as_member
from tests.integration.test_memory_context_recall import _memory
from tests.integration.test_speech_routes import read, save
from tests.integration.test_tools_turn_wiring import _bind_model, _web_turn
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.test_economical_interaction import _configure
from tests.unit.test_chain_model_routing import _config, _primary, _router

URL = "/v1/logs/model-calls"
ROLE = "dialogue.fast"


async def test_combined_call_for_real_message_uses_recorded_route_after_reconfiguration(logged_in, endpoint, monkeypatch):
    await _configure(logged_in, monkeypatch)
    c = logged_in.client
    endpoint.script = [({"content": "好呀。"}, "stop")]
    await _web_turn(logged_in, text="这句私聊不应出现在诊断。")
    async with session_scope() as db:
        message = (await db.scalars(select(Message).where(Message.role == "actor"))).one()
    assert len(endpoint.requests) == 1
    before = await c.get(URL, params={"message_id": message.id})
    assert before.status_code == 200 and "私聊" not in before.text and "好呀" not in before.text
    row, = before.json()["items"]
    assert row["purpose"] == "combined" and row["reference"] == message.turn_id
    assert row["endpoint"] == "message:web" and row["source"] == "speech"
    assert row["primary"]["model_id"] == row["attempts"][0]["model_id"] == endpoint.requests[0]["model"]
    assert row["attempts"][0]["called"] and row["delivery"] == "web_visible"
    await save(c, await read(c), model_routing={"scenes": {
        "message": {"provider_id": "fixture", "model_id": "other"},
    }})
    again = await c.get(URL, params={"reference": message.turn_id, "attempt": message.attempt})
    assert again.json() == before.json()
    for params in ({"reference": "missing"}, {"entry_id": "expired"}, {"message_id": "deleted"},
                   {"reference": message.turn_id, "attempt": message.attempt + 1}):
        assert (await c.get(URL, params=params)).json() == {"items": []}
    await _login_as_member(logged_in)
    assert (await c.get(URL)).status_code == 403


@pytest.mark.parametrize(("case", "policy"), [
    ("backup", None), ("restricted", "restricted"), ("partial", "partial_output"), ("breaker", None),
])
async def test_fallback_reason_and_no_synthetic_receipt(logged_in, case, policy):
    cfg = _config(_primary(ROLE)).for_speech("live:custom_http:stage")
    calls = []
    router = _router(calls, partial=ModelChunk(delta="partial signal") if case == "partial" else None)
    if case == "breaker":
        from ling.models.router import HealthRecord
        router._health["p/dialogue.fast"] = HealthRecord(opened_until=float("inf"))
    messages = [ChatMessageIn("user", "private")]
    async with track_calls("live", "speech_demo"):
        try:
            async for _ in router.stream(cfg, profile=ROLE, messages=messages, allow_fallback=case != "restricted"):
                pass
        except ModelError:
            assert case in {"partial", "restricted"}
    response = await logged_in.client.get(URL)
    assert "partial signal" not in response.text and "private" not in response.text
    row, = response.json()["items"]
    assert row["delivery"] is None and row["policy"] == policy
    assert row["primary"]["model_id"] == ROLE
    assert [a["model_id"] for a in row["attempts"] if a["called"]] == [m for _, m, _ in calls]
    initial = row["attempts"][0]
    assert initial["result"] == ("circuit_open" if case == "breaker" else "provider_unavailable")
    assert initial["called"] == (case != "breaker")
    if policy:
        assert len(calls) == len(row["attempts"]) == 1
    else:
        assert row["attempts"][-1]["fallback"] and row["result"] == "returned"
    await record_delivery("speech_demo", "failed")
    assert (await logged_in.client.get(URL)).json()["items"][0]["delivery"] == "failed"


async def test_group_batch_selects_only_exact_sources(logged_in):
    cfg = replace(_config(_primary("dialogue.group")), revision=5)
    async with session_scope() as db:
        for key in ("a", "b", "c"):
            db.add(InboundDiagnostic(
                id="in_" + key * 40, message_id=None, channel="onebot", is_group=True,
                phases=[{"status": "rule_skip", "reason": "group_poll_pass",
                         "at": utcnow().isoformat(), "turn_id": "turn_" + key * 24}],
                updated_at=utcnow(),
            ))
    async with track_calls("group_choice", "batch", sources=["turn_" + k * 24 for k in "ab"]):
        async for _ in _router([], primary_ok=True).stream(
            cfg, profile="dialogue.group", messages=[ChatMessageIn("user", "private")],
        ):
            pass
    for key in ("a", "b", "c"):
        data = (await logged_in.client.get(URL, params={"entry_id": "in_" + key * 40})).json()
        assert [r["revision"] for r in data["items"]] == ([5] if key in "ab" else [])


@pytest.mark.parametrize("case", ["normal", "tools", "trimmed", "overflow", "unavailable"])
async def test_only_received_memory_counts_once_per_turn(logged_in, endpoint, case):
    await _bind_model(
        logged_in, enabled=case == "tools", context_window={"trimmed": 1024, "overflow": 128}.get(case),
    )
    text = "面试改期到下周一，地点在科技馆"
    async with session_scope() as db:
        db.add(_memory(logged_in, "mem_interview", text))
    if case == "unavailable":
        endpoint.fail_request = 1
    events = await _web_turn(logged_in, text="面试")
    sent = [any(text in m["content"] for m in req["messages"]) for req in endpoint.requests]
    assert sent == {
        "normal": [True], "tools": [True, True], "trimmed": [False], "overflow": [], "unavailable": [True],
    }[case]
    success = case in {"normal", "tools"}
    async with session_scope() as db:
        row = await db.get(MemoryRow, "mem_interview")
        assert row.access_count == int(success) and bool(row.last_injected_at) == success
        if case in {"overflow", "unavailable"}:
            assert events[-1][0] == "turn.failed"
            return
        actor = await db.scalar(select(Message).where(Message.role == "actor"))
        snapshot = await logged_in.client.get(f"/v1/messages/{actor.id}/prompt")
        assert snapshot.is_success and text in snapshot.text
        assert ("窗口限制移除了记忆线索" in (snapshot.json()["note"] or "")) == (case == "trimmed")


@pytest.mark.parametrize("reason", ["length", "content_filter", "stop"])
async def test_unsent_initiative_needs_a_complete_draft(logged_in, monkeypatch, endpoint, reason):
    from ling import worker
    from ling.kernel import bridge
    from tests.integration.test_independent_activity import _activity, _base, _candidates
    from tests.integration.test_proactive_dispatch_policy import _publish_dialogue

    monkeypatch.setattr(bridge, "_part_interval_base", lambda: 0)
    transport, window = await _base(logged_in, monkeypatch)
    history = select(Message.text).where(
        Message.window_id == window, Message.role == "actor",
    ).order_by(Message.sequence)
    async with session_scope() as db:
        previous = list(await db.scalars(history))
    await _bind_model(logged_in, enabled=False)
    await _publish_dialogue(logged_in, {"quiet_start_minute": 0, "quiet_end_minute": 0})
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", logged_in.app.state.router)
    await _activity(logged_in, place_id="qa-qingtong", state="completed", evidence_kind="simulated_outcome")
    await worker.handle_proactive_collect({})
    before = len(transport.sent)
    # Neither punctuation nor length determines completion.
    text = "今天想跟你聊青桐街的"
    if reason == "stop":
        text = "我一路画了" + "、".join(f"第{i}棵" for i in range(1, 65)) + "。最后想画的还是青桐街的梧桐"
    endpoint.requests.clear()
    endpoint.script = [({"content": '{"action":"share"}'}, "stop"), ({"content": text}, reason)]
    for _ in range(2):
        await worker.handle_proactive_draft({})
        await worker.handle_proactive_dispatch({})
    row, = await _candidates()
    assert len(endpoint.requests) == 2, row.rejected_reason
    assert any("此刻自己的意愿" in m["content"] for m in endpoint.requests[1]["messages"])
    async with session_scope() as db:
        records = list(await db.scalars(history))
    if reason == "stop":
        parts = [
            part["data"]["text"] for call in transport.sent[before:]
            for part in call["body"]["message"] if part["type"] == "text"
        ]
        assert row.sent_at and "".join(parts) == text
        assert records == [*previous, "\n".join(parts)]
    else:
        assert len(transport.sent) == before and records == previous
        assert not row.sent_at and not row.draft_text and row.state == "failed"
        assert "未说完" in row.rejected_reason


@pytest.mark.parametrize("reason", ["stop", "length", "content_filter"])
async def test_visible_fragment_keeps_its_finish_reason_in_following_context(logged_in, endpoint, reason):
    from ling.domains.conversation.service import ConversationService
    from ling.kernel.context import render_rollup
    from tests.integration.conftest import read_sse
    from tests.integration.test_context_history_window import _window

    await _bind_model(logged_in, enabled=False)
    window = await _window(logged_in)
    fragment = "先定在周六的"
    endpoint.script = [
        ({"content": fragment}, reason),
        ({"content": '{"action":"continue"}'}, "stop"),
        ({"content": "我看看。"}, "stop"),
    ]

    async def ask(key, text, **fields):
        resp = await logged_in.client.post(
            f"/v1/sessions/{window}/turns", json={"client_turn_id": key, "text": text, **fields},
        )
        events = await read_sse(resp)
        assert events[-1][0] == "turn.completed"
        return events[-1][1]["message"]

    msg = await ask("first", "说说周六的安排吧。")
    assert msg["text"] == fragment
    async with session_scope() as session:
        messages = await ConversationService(session).messages_for_prompt(window)
        assert ("回复未说完" in render_rollup(messages)) == (reason != "stop")
    assert (msg.get("handled_as") == "incomplete") == (reason != "stop")
    audit = (await logged_in.client.get(URL, params={"message_id": msg["message_id"]})).json()
    assert audit["items"][0]["attempts"][0]["finish_reason"] == reason
    await ask("second", "还有要提前准备的物品吗？")
    history = next(m["content"] for m in endpoint.requests[-1]["messages"] if m["role"] == "assistant")
    assert fragment in history and ("回复未说完" in history) == (reason != "stop")
    await ask("third", "刚才说的这句呢？", reply_to_message_id=msg["message_id"])
    quote = next(m["content"] for m in endpoint.requests[-1]["messages"] if fragment in m["content"])
    assert ("回复未说完" in quote) == (reason != "stop")
