"""提前沉默也已收信，回复不是登记收信的条件。"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from ling.api.routes import chat
from ling.domains.persona.living_state import LIVING_STATE_FILENAME, LivingStateStore
from ling.domains.world.open_loops import OPEN_LOOPS_FILENAME, OpenLoopStore
from ling.infra import db
from ling.infra.models import Message, OutboxEvent, Turn, Window
from ling.kernel import living_effects
from ling.kernel.autonomy import TurnChoice
from tests.integration.conftest import read_sse
from tests.regression.chat_fixture import new_window

pytestmark = pytest.mark.w0_web


async def _silent(*args, **kwargs):
    return TurnChoice(respond=False, reason="先听着")


@pytest.mark.parametrize("change", ["none", "withdrawn", "lost_confirmation"])
async def test_early_silence_commits_one_incoming_effect(logged_in, monkeypatch, change):
    env = logged_in
    window_id = await new_window(env)
    path = f"/v1/sessions/{window_id}/turns"
    body = {"client_turn_id": "silent", "text": "明天我要参加面试。"}
    store = LivingStateStore(env.settings.data_dir / LIVING_STATE_FILENAME)
    loops = OpenLoopStore(env.settings.data_dir / OPEN_LOOPS_FILENAME)
    registered, projected = [], []
    queue = living_effects.queue_incoming
    flush = living_effects.flush_effects

    async def register(session, **kwargs):
        key = await queue(session, **kwargs)
        assert key and kwargs["subject_id"] == env.subject_id and kwargs["window_id"] == window_id
        async with db.independent_session_scope() as reader:
            assert await reader.get(OutboxEvent, key) is None
            assert await reader.get(Message, kwargs["message_id"]) is None
        registered.append((key, kwargs["message_id"]))
        return key

    async def after_commit(key, *, data_dir):
        assert key and data_dir == env.settings.data_dir
        async with db.independent_session_scope() as reader:
            job = await reader.get(OutboxEvent, key)
            original = await reader.get(Message, job.payload["incoming_id"])
            assert original.text == body["text"] and original.handled_as == "ignored"
            assert (await reader.get(Turn, original.turn_id)).state == "completed"
            if change == "withdrawn":
                original.retracted_at = datetime.now(UTC)
        assert not store.path.exists()
        projected.append(key)
        if change != "lost_confirmation":
            await flush(key, data_dir=data_dir)

    monkeypatch.setattr(chat, "_evaluate_turn_decision", _silent)
    monkeypatch.setattr(living_effects, "queue_incoming", register)
    monkeypatch.setattr(living_effects, "flush_effects", after_commit)
    first = await read_sse(await env.client.post(path, json=body))
    assert first[-1][0] == "turn.completed" and first[-1][1]["decision"] == "silence"
    assert first[-1][1]["message"] is None
    source_id = first[0][1]["user_message"]["message_id"]
    assert len(registered) == 1 and registered[0][1] == source_id
    key = registered[0][0]
    assert projected == [key]
    replay = await read_sse(await env.client.post(path, json=body))
    assert replay[-1][1]["replayed"] and replay[-1][1]["decision"] == "silence"
    assert len(registered) == len(projected) == 1
    if change == "lost_confirmation":
        assert not store.path.exists()
    await flush(key, data_dir=env.settings.data_dir)
    await flush(key, data_dir=env.settings.data_dir)
    if change == "withdrawn":
        assert not store.path.exists() and not loops.path.exists()
    else:
        assert len(store.get(env.settings.actor_id).effect_keys) == 1
        assert any(loop.source_event_ids == [f"message:{source_id}"] for loop in loops.list_loops())
    async with db.session_scope() as session:
        jobs = (await session.scalars(select(OutboxEvent).where(
            OutboxEvent.topic == living_effects.TOPIC,
        ))).all()
        assert [row.id for row in jobs] == [key]


@pytest.mark.parametrize("excluded", ["quote", "isolated", "group"])
async def test_early_silence_does_not_derive_from_other_scopes(logged_in, monkeypatch, excluded):
    env = logged_in
    window_id = await new_window(env)
    path = f"/v1/sessions/{window_id}/turns"
    body = {"client_turn_id": "isolated", "text": "明天我要参加面试。"}
    async with db.session_scope() as session:
        if excluded == "quote":
            session.add(Message(
                id="msg_quoted", window_id=window_id, role="actor", state="completed", sequence=1,
                text="引用的消息",
            ))
            body["reply_to_message_id"] = "msg_quoted"
        else:
            window = await session.get(Window, window_id)
            window.visibility = "window_private" if excluded == "isolated" else "group_scope"
    monkeypatch.setattr(chat, "_evaluate_turn_decision", _silent)
    frames = await read_sse(await env.client.post(path, json=body))
    assert frames[-1][0] == "turn.completed" and frames[-1][1]["decision"] == "silence"
    async with db.session_scope() as session:
        assert not await session.scalar(select(OutboxEvent.id).where(OutboxEvent.topic == living_effects.TOPIC))
        assert await session.get(Message, frames[0][1]["user_message"]["message_id"])
