"""对比网页与语音任务的真实接收边界，外部识别和生成使用本地替身。"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from ling.api.routes import chat
from ling.application import asr_runtime, chat_input
from ling.domains.conversation.service import ConversationService
from ling.domains.speech.transcription import TranscriptionError
from ling.infra.asr_jobs import AsrJob
from ling.infra.db import session_scope
from ling.infra.models import Message, Turn
from tests.integration.conftest import TestEnv
from tests.integration.test_asr_acceptance import (
    _create,
    _idle_worker,
    _messages,
    _setup,
    _state,
)

pytestmark = pytest.mark.w0_web


@pytest.fixture(autouse=True)
def controlled_claims(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(asr_runtime, "worker_loop", _idle_worker)


async def test_submit_without_transport_and_recover_lost_ack(logged_in: TestEnv, monkeypatch) -> None:
    env = logged_in
    window, asset, recognition, wire = await _setup(env, monkeypatch)
    accepted = []
    receive = chat_input.receive_input

    async def observe(*args, **kwargs):
        result = await receive(*args, **kwargs)
        async with session_scope() as verify:
            saved = await verify.get(Turn, result.turn_id)
            assert saved is not None and saved.attempt == result.attempt
        accepted.append((type(kwargs["source"]), result.turn_id))
        return result

    monkeypatch.setattr(chat_input, "receive_input", observe)
    path = f"/v1/sessions/{window}/turns"
    body = {"client_turn_id": "keyboard", "text": "输入框的问题"}
    first = await env.client.post(path, json=body)
    assert first.status_code == 200 and "turn.completed" in first.text
    count = len(wire.requests)
    assert count and any(body["text"] in text for text in wire.inputs())
    replay = await env.client.post(path, json=body)
    assert '"replayed": true' in replay.text and len(wire.requests) == count
    created = await _create(env, window, asset)
    job_id = created["job_id"]

    def no_http(*args, **kwargs):
        pytest.fail("语音提交不应经过 Web 路由或 SSE 编码")

    monkeypatch.setattr(chat, "_sse", no_http)
    monkeypatch.setattr(chat, "StreamingResponse", no_http)
    assert await asr_runtime.process_job(env.app, job_id)
    state = await _state(env, window, job_id)
    assert state["submission"] == "committed"
    assert any(recognition.phrase in text for text in wire.inputs())
    assert len(wire.requests) > count
    count = len(wire.requests)
    async with session_scope() as session:
        job = await session.get(AsrJob, job_id)
        job.submission = "dispatching"
        job.lease_until = datetime.now(UTC) - timedelta(seconds=1)
        job.submitted_at = None
    await asr_runtime.submit_job(env.app, job_id)
    assert (await _state(env, window, job_id))["submission"] == "committed"
    assert recognition.calls == 1 and len(wire.requests) == count
    assert [kind for kind, _ in accepted] == [
        chat_input.WebInput, chat_input.WebInput, chat_input.TranscribedInput,
    ]
    assert accepted[0][1] == accepted[1][1] != accepted[2][1]
    async with session_scope() as session:
        turn = (await session.scalars(select(Turn).where(
            Turn.window_id == window, Turn.client_turn_id == f"asr:{job_id}",
        ))).one()
        users = (await session.scalars(select(Message).where(
            Message.turn_id == turn.id, Message.role == "user",
        ))).all()
        assert [item.id for item in users] == [created["message_id"]]
        assert users[0].sender_subject_id == env.subject_id and users[0].handled_as != "ignored"


async def test_web_cannot_claim_a_voice_request_key(logged_in: TestEnv, monkeypatch) -> None:
    env = logged_in
    window, asset, recognition, wire = await _setup(env, monkeypatch)
    created = await _create(env, window, asset)
    job_id = created["job_id"]
    path = f"/v1/sessions/{window}/turns"
    body = {"client_turn_id": f"asr:{job_id}", "text": "文字输入不能占用转写键"}
    blocked = await env.client.post(path, json=body)
    assert blocked.status_code == 409 and not wire.requests
    assert await asr_runtime.process_job(env.app, job_id)
    assert any(recognition.phrase in text for text in wire.inputs())
    count = len(wire.requests)
    again = await env.client.post(path, json=body)
    assert again.status_code == 409 and recognition.phrase not in again.text
    assert len(wire.requests) == count


@pytest.mark.parametrize("change", ["sender", "actor", "hidden", "role", "withdrawn"])
async def test_asr_checks_source_before_overwriting_it(logged_in: TestEnv, monkeypatch, change: str) -> None:
    env = logged_in
    window, asset, _, wire = await _setup(env, monkeypatch)
    created = await _create(env, window, asset)
    async with session_scope() as session:
        job = await session.get(AsrJob, created["job_id"])
        job.state, job.text = "succeeded", "不能写回当前消息"
        source = await session.get(Message, job.source_message_id)
        source.text = "原始内容"
        if change == "sender":
            source.sender_subject_id = None
        elif change == "actor":
            job.actor_id = "another-actor"
        elif change == "hidden":
            source.memory_hidden_at = datetime.now(UTC)
        elif change == "role":
            source.role = "actor"
        else:
            source.retracted_at = datetime.now(UTC)
    with pytest.raises(TranscriptionError):
        await asr_runtime.submit_job(env.app, created["job_id"])
    assert not wire.requests
    rows = await _messages(window)
    assert [(row.text, row.turn_id) for row in rows] == [("原始内容", None)]


async def test_retraction_after_decision_rolls_back_adoption(logged_in: TestEnv, monkeypatch) -> None:
    window, asset, _, wire = await _setup(logged_in, monkeypatch)
    created = await _create(logged_in, window, asset)
    job_id = created["job_id"]
    async with session_scope() as session:
        job = await session.get(AsrJob, job_id)
        job.state, job.text = "succeeded", "晚到的语音"
    original = ConversationService.create_turn

    async def withdraw(*args, **kwargs):
        turn = await original(*args, **kwargs)
        async with session_scope() as other:
            msg = await other.get(Message, created["message_id"])
            msg.retracted_at = datetime.now(UTC)
        return turn

    monkeypatch.setattr(ConversationService, "create_turn", withdraw)
    with pytest.raises(TranscriptionError):
        await asr_runtime.submit_job(logged_in.app, job_id)
    async with session_scope() as check:
        job = await check.get(AsrJob, job_id)
        assert job.submission == "suppressed"
        row = await check.get(Message, created["message_id"])
        assert row.retracted_at and row.turn_id is None and not row.text
        assert not await check.scalar(select(Turn.id).where(Turn.window_id == window))
    assert not wire.requests


@pytest.mark.parametrize("read_first", [False, True])
async def test_web_generation_survives_unread_or_disconnected_stream(
    logged_in: TestEnv, monkeypatch, read_first: bool,
) -> None:
    env = logged_in
    window, _, _, wire = await _setup(env, monkeypatch)
    receipts = []
    original = chat_input.receive_input

    async def observe(*args, **kwargs):
        result = await original(*args, **kwargs)
        receipts.append(result)
        return result

    class Disconnected(chat.StreamingResponse):
        async def __call__(self, scope, receive, send):
            if read_first:
                event = await anext(self.body_iterator)
                assert b"turn.started" in event
                await self.body_iterator.aclose()
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

    monkeypatch.setattr(chat_input, "receive_input", observe)
    monkeypatch.setattr(chat, "StreamingResponse", Disconnected)
    sent = await env.client.post(f"/v1/sessions/{window}/turns", json={
        "client_turn_id": "one-stream", "text": "活动还顺利吗？",
    })
    assert sent.status_code == 204
    receipt, = receipts
    await asyncio.wait_for(receipt.wait_finished(), 12)
    async with session_scope() as session:
        turn = await session.get(Turn, receipt.turn_id)
        assert turn.state == "completed" and turn.attempt == receipt.attempt
    assert len(wire.requests) == 1
    assert [m.role for m in await _messages(window)] == ["user", "actor"]
