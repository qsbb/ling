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
