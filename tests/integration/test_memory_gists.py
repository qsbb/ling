"""Private memory consolidation through the actual turn, worker and read boundaries."""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.memory.gist_proposal import validate_proposal
from ling.domains.memory.gist_store import TOPIC
from ling.infra.db import session_scope
from ling.infra.models import MemoryGist, MemoryGistBatch, OutboxEvent
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.conftest import TestEnv, read_sse
from tests.integration.test_memory_policy import _new_session, _publish

pytestmark = pytest.mark.w0_web
RAW = "昨晚十点四十七才下班，特地绕了二十分钟去旧书店那边看雨后路灯的倒影。"
TITLE = "旧书店外的那条街"
GIST = "下班绕路去看雨后街上的路灯倒影。"


def proposal(text: str = GIST) -> dict:
    return {"recent": None, "events": [{
        "previous": None, "title": {"text": TITLE, "refs": ["a"]},
        "gist": [{"text": text, "refs": ["a"]}], "detail": None,
    }]}


class Router:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.result = proposal()

    async def stream(self, config, *, profile, messages, **kw):
        assert profile == "memory.extract" and not kw["allow_fallback"]
        self.calls.append(json.loads(messages[1].content))
        yield ModelChunk(delta=json.dumps(self.result, ensure_ascii=False)), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome()


async def submit(env: TestEnv, window: str, text: str = RAW) -> None:
    response = await env.client.post(f"/v1/sessions/{window}/turns", json={
        "client_turn_id": uuid.uuid4().hex, "text": text,
    })
    assert response.status_code == 200
    assert any(name == "turn.completed" for name, _ in await read_sse(response))
    async with session_scope() as db:
        payload = await db.scalar(select(OutboxEvent.payload).where(
            OutboxEvent.topic == "memory.extract",
        ).order_by(OutboxEvent.created_at.desc()).limit(1))
        assert payload and payload["window_id"] == window
    await worker.handle_memory_extract(payload)


async def latest() -> dict:
    async with session_scope() as db:
        payload = await db.scalar(select(OutboxEvent.payload).where(
            OutboxEvent.topic == TOPIC,
        ).order_by(OutboxEvent.created_at.desc()).limit(1))
        assert payload and set(payload) == {"batch_id", "version"}
        return payload


async def start(env: TestEnv, mode: str = "active") -> str:
    await _publish(env, {"memory": {"gist_mode": mode}})
    window = await _new_session(env)
    await submit(env, window)
    return window


async def test_refresh_idempotence(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    await start(logged_in)
    payload = await latest()
    router = Router()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_memory_gist(payload)
    await worker.handle_memory_gist(payload)
    assert len(router.calls) == 1
    assert router.calls[0]["messages"][0]["text"] == RAW
    async with session_scope() as db:
        assert (await db.scalars(select(MemoryGist.gist))).all() == [GIST]
        batch = await db.get_one(MemoryGistBatch, payload["batch_id"])
        assert batch.version == batch.processed == 1


def test_proposal_checks() -> None:
    assert validate_proposal(proposal(), {"a": RAW}, set()).events
    assert not validate_proposal({"events": [], "recent": None}, {}, set()).events
    for item in ({}, proposal(RAW), proposal("用户：" + RAW), proposal("绕路了58分钟。")):
        with pytest.raises(ValueError):
            validate_proposal(item, {"a": RAW}, set())
    with pytest.raises(ValueError):
        validate_proposal(proposal(), {"b": RAW}, set())


async def test_failure_empty_and_revision(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    window = await start(logged_in, "shadow")
    first = await latest()
    router = Router()
    with monkeypatch.context() as patch:
        patch.setattr(worker, "_MEMORY_ROUTER", router)
        router.result = proposal(RAW)
        with pytest.raises(RuntimeError, match="校验"):
            await worker.handle_memory_gist(first)
        async with session_scope() as db:
            assert (await db.get_one(MemoryGistBatch, first["batch_id"])).processed == 0
        router.result = {"recent": None, "events": []}
        await worker.handle_memory_gist(first)
        await worker.handle_memory_gist(first)
        assert len(router.calls) == 2
    async with session_scope() as db:
        assert (await db.get_one(MemoryGistBatch, first["batch_id"])).processed == 1
        assert not await db.scalar(select(MemoryGist.id))
    await submit(logged_in, window, "那条小街我画下来了，下次有机会给你看看。")
    second = await latest()
    assert second["batch_id"] == first["batch_id"] and second["version"] == 2
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    router.result = proposal()
    await worker.handle_memory_gist(first)
    await worker.handle_memory_gist(second)
    assert len(router.calls) == 3
    async with session_scope() as db:
        assert (await db.scalars(select(MemoryGist.title))).all() == [TITLE]


async def test_retraction_during_generation(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    from ling.infra.models import Message, utcnow

    window = await start(logged_in)
    await submit(logged_in, window, "今天去看猫了。")
    payload = await latest()

    class Changed(Router):
        async def stream(self, *args, **kwargs):
            async for chunk in super().stream(*args, **kwargs):
                yield chunk
            async with session_scope() as db:
                other = (await db.scalars(select(Message).where(Message.text == "今天去看猫了。"))).one()
                other.retracted_at = utcnow()

    router = Changed()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_memory_gist(payload)
    assert len(router.calls) == 1 and len(router.calls[0]["messages"]) >= 2
    async with session_scope() as db:
        assert not await db.scalar(select(MemoryGist.id))
        assert (await db.get_one(MemoryGistBatch, payload["batch_id"])).processed == 0


async def consolidate(env: TestEnv, monkeypatch: pytest.MonkeyPatch) -> str:
    window = await start(env)
    with monkeypatch.context() as patch:
        patch.setattr(worker, "_MEMORY_ROUTER", Router())
        await worker.handle_memory_gist(await latest())
    return window


async def test_context_and_scope(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import timedelta

    from sqlalchemy import update

    from ling.infra.models import Message
    from ling.kernel.context import ContextCompiler
    from ling.ports.config import MemoryPolicy

    window = await consolidate(logged_in, monkeypatch)
    other = await _new_session(logged_in)

    async def render(here: str, limit: int = 3, mode: str = "active"):
        async with session_scope() as db:
            result = await ContextCompiler(db, memory_policy=MemoryPolicy(
                gist_mode=mode, max_injected_memories=limit,
            )).compile(subject_id=logged_in.subject_id, window_id=here, user_text="还记得旧书店外的路灯吗？")
            return "\n".join(m.content for m in result.annotated), result.context_sources

    # The immediate original is already in the conversation.
    immediate, _ = await render(window)
    assert RAW in immediate and GIST not in immediate
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=7),
        ))
    text, sources = await render(window)
    assert GIST in text and RAW not in text
    assert any(s.startswith("gist:") for s in sources)
    assert GIST not in (await render(other))[0]
    assert GIST not in (await render(window, 0))[0]
    legacy = (await render(window, mode="shadow"))[0]
    assert GIST not in legacy and RAW in legacy
