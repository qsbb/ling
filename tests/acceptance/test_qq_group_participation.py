"""Offline acceptance through the real HTTP entrypoints, never through a QQ account."""

import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select
from tests.integration import test_qqbot_loop as official
from tests.integration.conftest import TestEnv, enabled_group_replies, logged_in, web_env  # noqa: F401
from tests.integration.test_attention_tickets import _rows, _say, _sends, _set_scene, _setup
from tests.integration.test_onebot_loop import QQ_USER, FakeOneBot, _install

from ling.app import create_app
from ling.infra.db import dispose_engine, session_scope
from ling.infra.models import AttentionTicketRow, PromptSnapshot, Turn, utcnow
from ling.kernel.attention_tickets_runtime import process_due_tickets
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk


@pytest.mark.usefixtures("enabled_group_replies")
async def test_official_at_round_trip_does_not_enable_plain_group_ingress(logged_in: TestEnv) -> None:  # noqa: F811
    """The same route and group reject an unsupported event with a fresh ID."""
    _, fake = official._install(logged_in)
    await official._bind(logged_in)
    positive = await official._post(logged_in, official._group_event(msg_id="fixture-qq-at"))
    assert positive.status_code == 200
    assert positive.json()["accepted"] and positive.json()["delivered"]
    delivered = list(fake.sends)
    assert delivered and all(call["body"]["msg_id"] == "fixture-qq-at" for call in delivered)

    # Synthetic unsupported type, not a claim that Tencent emits this event.
    plain = json.loads(official._group_event("只在群里发普通文字", msg_id="fixture-qq-plain"))
    plain["t"] = "GROUP_MESSAGE_CREATE"
    negative = await official._post(logged_in, json.dumps(plain).encode())
    assert negative.status_code == 200
    assert negative.json()["accepted"] is False
    assert fake.sends == delivered, "unsupported event triggered an external action"

    rows = await _rows(["大家好", "只在群里发普通文字"])
    assert [row.text for row in rows] == ["大家好"], "unsupported event wrote chat content"


async def test_private_attention_rebuilds_runtime_from_durable_ticket(
    logged_in: TestEnv,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """New application and connector instances recover two pending messages from PostgreSQL."""
    original = await _setup(logged_in)
    await _set_scene(logged_in, "focus", activity_id="fixture-private-focus")
    texts = ["验收私聊第一句", "验收私聊第二句"]
    for message_id, body in enumerate(texts, 45101):
        event = await _say(logged_in, body, message_id)
        assert event["decision"] == "deferred_attention", event
    assert _sends(original) == []
    async with session_scope() as session:
        before = await session.scalar(select(AttentionTicketRow))
        assert before is not None and before.state == "pending" and len(before.message_ids) == 2
        ticket_id, window_id, due_at = before.id, before.window_id, before.due_at

    # Never call the original runtime to flush. Stop its ingress acknowledgement state
    # and dispose the connection pool before rebuilding app state against the same schema.
    logged_in.app.state.attention_tickets_active = False
    await logged_in.app.state.connector_runtime.shutdown()
    await dispose_engine()
    recovered = create_app(logged_in.settings)
    assert recovered is not logged_in.app
    substitute = FakeOneBot()
    async with (
        recovered.router.lifespan_context(recovered),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=recovered), base_url="http://testserver"
        ) as client,
    ):
        env = TestEnv(
            client=client,
            settings=logged_in.settings,
            schema=logged_in.schema,
            app=recovered,
            subject_id=logged_in.subject_id,
        )
        _install(env, substitute)
        router = recovered.state.router
        assert router is not logged_in.app.state.router
        original_stream = router.stream

        async def stream(config, *, profile, **kwargs):
            if profile != "dialogue.fast":
                async for event in original_stream(config, profile=profile, **kwargs):
                    yield event
                return
            output = "合起来看到了。"
            yield ModelChunk(delta=output), StreamOutcome()
            yield ModelChunk(done=True), StreamOutcome(text=output)

        monkeypatch.setattr(router, "stream", stream)
        assert await process_due_tickets(recovered, now=due_at - timedelta(microseconds=1)) == []
        assert _sends(substitute) == []
        await _set_scene(env, None)
        now = max(due_at, utcnow()) + timedelta(seconds=1)
        assert await process_due_tickets(recovered, now=now) == ["done"]
        assert await process_due_tickets(recovered, now=now + timedelta(seconds=1)) == []

        rows = await _rows(texts)
        assert [row.text for row in rows] == texts
        assert all(row.attention_state == "seen" and row.window_id == window_id for row in rows)
        assert rows[-1].turn_id
        async with session_scope() as session:
            after = await session.get(AttentionTicketRow, ticket_id)
            assert after is not None and after.state == "done" and after.due_at == due_at
            turn_count = await session.scalar(
                select(func.count()).select_from(Turn).where(Turn.window_id == window_id)
            )
            assert turn_count == 1
            snapshot = await session.scalar(
                select(PromptSnapshot).where(PromptSnapshot.turn_id == rows[-1].turn_id)
            )
            assert snapshot is not None
            payload = json.dumps(snapshot.payload, ensure_ascii=False)
            assert all(text in payload for text in texts)

    assert _sends(original) == []
    sent, = _sends(substitute)
    assert str(sent["body"]["user_id"]) == QQ_USER
