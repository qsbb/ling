"""Originals must stay behind the same request and current authorization."""

from __future__ import annotations

import json

import pytest

from ling.capabilities.tools import MEMORY_SOURCE_TOOL_ID, build_default_registry
from ling.contracts.v1 import TurnState
from ling.domains.conversation.service import ConversationService
from ling.domains.memory.recall import _assertion_hit
from ling.infra.db import session_scope
from ling.kernel.audience import AudienceSnapshot
from tests.integration.conftest import TestEnv, read_sse
from tests.integration.test_memory_policy import _publish
from tests.integration.test_memory_recall_quality import _fact, _window
from tests.integration.test_tools_turn_wiring import (
    LOCAL_TOOLS,
    _bind_model,
    _tool_payload,
    _ToolEndpoint,
)
from tests.integration.test_tools_turn_wiring import endpoint as endpoint

pytestmark = pytest.mark.w0_web
RAW = "我喜欢薄荷糖。顺便说，晚会上的暗号是珊瑚贝壳。"
FACT = "对方喜欢薄荷糖"
CUE = "咱们接着聊薄荷糖吧，不用给我原话。"


async def _source(env: TestEnv):
    window = await _window(env)
    async with session_scope() as db:
        conversation = ConversationService(db)
        turn = await conversation.create_turn(window, client_turn_id="party", config_revision=0)
        msg = await conversation.add_message(window, role="user", text=RAW, turn_id=turn.id)
        await conversation.set_turn_state(turn.id, TurnState.completed)
        await conversation.save_summary(window, summary="聊过糖果。", through_sequence=msg.sequence, message_count=1)
        row = _fact(
            env, "mint", FACT, slot="likes", value="薄荷糖",
            source_window_id=window, turn_id=turn.id, source_message_id=msg.message_id,
            source_visibility="subject_private",
        )
        row.source_event_ids = [f"turn:{turn.id}", f"message:{msg.message_id}"]
        db.add(row)
        await db.flush()
        audience = await AudienceSnapshot.freeze(
            db, subject_id=env.subject_id, window_id=window, window_visibility="subject_private",
        )
        return audience, _assertion_hit(row, 0.8), msg.message_id


@pytest.mark.parametrize("mode", ["off", "active", "records"])
async def test_ordinary_fact_does_not_unlock_the_whole_utterance(
    logged_in: TestEnv, endpoint: _ToolEndpoint, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    monkeypatch.setenv("LING_RECALL_TIMEOUT_SECONDS", "30")
    await _bind_model(logged_in, enabled=True)
    if mode != "off":
        await _publish(logged_in, {"memory": {"gist_mode": mode}})
    endpoint.tool_name = MEMORY_SOURCE_TOOL_ID
    endpoint.arguments = {"ref": "m1"}
    audience, _, _ = await _source(logged_in)
    response = await logged_in.client.post(
        f"/v1/sessions/{audience.window_id}/turns",
        json={"client_turn_id": "chat", "text": CUE},
    )
    assert response.status_code == 200
    await read_sse(response)
    first = json.dumps(endpoint.requests[0]["messages"], ensure_ascii=False)
    assert FACT in first and "珊瑚贝壳" not in first
    second = json.dumps(endpoint.requests[1], ensure_ascii=False)
    if mode == "off":
        payload = _tool_payload(endpoint, available=(*LOCAL_TOOLS, MEMORY_SOURCE_TOOL_ID))
        assert "[m1]" in first and payload["outcome"] == "succeeded" and RAW in second
    else:
        payload = _tool_payload(endpoint)
        assert "[m1]" not in first and payload["error"]["code"] == "tool_not_available"
        assert "珊瑚贝壳" not in second


async def test_preselected_ref_rechecks_published_limits(logged_in: TestEnv) -> None:
    audience, hit, mid = await _source(logged_in)
    for changes in ({}, {"max_injected_memories": 0}, {"max_injected_memories": 3, "gist_mode": "active"}):
        refs: set[str] = set()
        registry = build_default_registry(knowledge_audience=audience, memory_sources={"m1": hit}, context_sources=refs)
        if changes:
            await _publish(logged_in, {"memory": changes})
        result = await registry.call(MEMORY_SOURCE_TOOL_ID, {"ref": "m1"})
        assert result.output is not None
        messages = json.loads(result.output)["messages"]
        if changes:
            assert not messages and not refs
        else:
            assert messages[0]["text"] == RAW and refs == {f"message:{mid}"}


@pytest.mark.parametrize("change", ["none", "retract", "replace", "budget"])
@pytest.mark.parametrize("second", ["", "另外，最后一支舞叫什么？"])
async def test_quote_generation_rechecks_the_exact_source_before_streaming(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, change: str, second: str,
) -> None:
    from datetime import timedelta

    from sqlalchemy import select, update

    from ling.infra.models import Message, utcnow
    from tests.integration.test_conversation_choices import model_outputs
    from tests.integration.test_memory_gists import RAW as source
    from tests.integration.test_memory_gists import start

    window = await start(logged_in)
    async with session_scope() as db:
        db.add(_fact(logged_in, "music", "最后一支舞叫《蓝玻璃》。", source_window_id=window, visibility="window_private"))
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=7),
        ))
    answer = "我查到的那句是「" + source + "」" + ("舞曲叫《蓝玻璃》。" if second else "")
    model_outputs(monkeypatch, logged_in, [answer])
    live = logged_in.app.state.router
    stream = live.stream
    prompts = []

    async def inspect(config, *, profile, messages, **kwargs):
        if profile == "dialogue.fast":
            prompts.append("\n".join(m.content for m in messages))
            if change == "budget":
                await _publish(logged_in, {"memory": {"max_injected_memories": 0}})
            if change in {"replace", "retract"}:
                async with session_scope() as db:
                    edit = {"text": "只是散步。"} if change == "replace" else {"retracted_at": utcnow()}
                    await db.execute(update(Message).where(Message.text == source).values(**edit))
        async for event in stream(config, profile=profile, messages=messages, **kwargs):
            yield event

    monkeypatch.setattr(live, "stream", inspect)
    response = await logged_in.client.post(f"/v1/sessions/{window}/turns", json={
        "client_turn_id": "original", "text": "我形容路灯的原话是什么？" + second,
    })
    events = await read_sse(response)
    assert prompts and source in prompts[-1]
    assert ("蓝玻璃" in prompts[-1]) == bool(second)
    assert any(event == "turn.completed" for event, _ in events)
    assert ("我查到的那句" in json.dumps(events, ensure_ascii=False)) == (change == "none")
    async with session_scope() as db:
        actor = await db.scalar(select(Message).where(Message.text == answer))
        if change == "none":
            assert actor and any(ref.startswith("gist_original:") for ref in actor.context_sources)
        else:
            assert actor is None


@pytest.mark.parametrize("withdraw", [False, True])
async def test_tool_result_rechecked_before_next_model_request(
    logged_in: TestEnv, endpoint: _ToolEndpoint, monkeypatch: pytest.MonkeyPatch, withdraw: bool,
) -> None:
    """Withdrawing after a successful lookup must prevent the next provider call."""
    from datetime import timedelta

    from sqlalchemy import update

    from ling.infra.models import Message
    from ling.kernel import turn
    from tests.integration.test_memory_gists import RAW as source
    from tests.integration.test_memory_gists import start

    monkeypatch.setenv("LING_RECALL_TIMEOUT_SECONDS", "30")
    window = await start(logged_in)
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=7),
        ))
    await _bind_model(logged_in, enabled=True, search_sources=None)
    endpoint.tool_name = "memory_experience"
    endpoint.arguments = {"query": "路灯"}
    lookup = turn.recall_experience
    observed: list[str] = []

    async def after_lookup(*args, **kwargs):
        value = await lookup(*args, **kwargs)
        observed.append(value)
        if withdraw:
            await _publish(logged_in, {"memory": {"max_injected_memories": 0}})
        return value

    monkeypatch.setattr(turn, "recall_experience", after_lookup)
    response = await logged_in.client.post(f"/v1/sessions/{window}/turns", json={
        "client_turn_id": "lookup", "text": "我形容路灯的原话是什么？",
    })
    events = await read_sse(response)
    assert len(observed) == 1 and source in observed[0]
    assert len(endpoint.requests) == (1 if withdraw else 2)
    if withdraw:
        assert source not in json.dumps(events, ensure_ascii=False)
    else:
        assert any(m["role"] == "tool" and source in m["content"] for m in endpoint.requests[1]["messages"])


@pytest.mark.parametrize("withdraw", [False, True])
async def test_replacement_reply_rechecks_after_initial_silence(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, withdraw: bool,
) -> None:
    from datetime import timedelta

    from sqlalchemy import update

    from ling.infra.models import Message
    from ling.kernel.autonomy import SILENCE_MARKER
    from ling.kernel.turn import TurnCoordinator
    from tests.integration.test_conversation_choices import model_outputs
    from tests.integration.test_memory_gists import RAW as source
    from tests.integration.test_memory_gists import start

    window = await start(logged_in)
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=7),
        ))
    run_turn = TurnCoordinator.run_turn

    async def direct(self, **kwargs):
        kwargs["direct_inbound_debug"] = True
        return await run_turn(self, **kwargs)

    monkeypatch.setattr(TurnCoordinator, "run_turn", direct)
    answer = "那句是「" + source + "」"
    model_outputs(monkeypatch, logged_in, [SILENCE_MARKER, answer])
    live = logged_in.app.state.router
    stream = live.stream
    requests: list[str] = []

    async def respond(config, *, profile, messages, **kwargs):
        if profile == "dialogue.fast":
            requests.append("\n".join(m.content for m in messages))
        async for event in stream(config, profile=profile, messages=messages, **kwargs):
            yield event
        if withdraw and profile == "dialogue.fast" and len(requests) == 1:
            await _publish(logged_in, {"memory": {"max_injected_memories": 0}})

    monkeypatch.setattr(live, "stream", respond)
    response = await logged_in.client.post(f"/v1/sessions/{window}/turns", json={
        "client_turn_id": "again", "text": "我形容路灯的原话是什么？",
    })
    events = await read_sse(response)
    assert len(requests) == (1 if withdraw else 2)
    assert all(source in item for item in requests)
    assert (answer in json.dumps(events, ensure_ascii=False)) == (not withdraw)
