"""Exercise scope before search, during consolidation and before final delivery."""

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.audience import AudienceSnapshot
from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.domains.consent.service import ConsentService
from ling.domains.conversation.service import PLATFORM_MESSAGE_ID_SCOPE
from ling.domains.memory.gist_store import projections_current, schedule
from ling.infra.db import session_scope
from ling.infra.models import (
    IdempotencyKey,
    MemoryEpisode,
    MemoryGist,
    MemoryGistBatch,
    Message,
    Window,
)
from ling.kernel.context import ContextCompiler
from ling.kernel.memory_tools import recall_memory_lookup
from ling.ports.config import MemoryPolicy
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gists import (
    GIST,
    RAW,
    Router,
    consolidate,
    latest,
    start,
    submit,
)
from tests.integration.test_memory_policy import _new_session

pytestmark = pytest.mark.w0_web


async def test_authorized_continuity_and_revocation(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch):
    subject = logged_in.subject_id
    origin = await consolidate(logged_in, monkeypatch)
    target = await _new_session(logged_in)
    async with session_scope() as db:
        event = (await db.scalars(select(MemoryGist))).one()
        event.detail = "雨后街上的灯光还照着一把蓝伞。"
        batch = await db.get_one(MemoryGistBatch, event.batch_id)
        batch.recent = {"topic": "这会儿在看路灯", "questions": ["要回去吗？"], "refs": batch.message_ids}
        batch.recent_until = batch.valid_until
        await ConsentService(db).grant(subject_id=subject, scope="memory.cross_device")

    async def render():
        async with session_scope() as db:
            context = await ContextCompiler(db, memory_policy=MemoryPolicy(gist_mode="active")).compile(
                subject_id=subject, window_id=target, user_text="还记得旧书店外雨后街上的路灯吗？",
            )
            return "\n".join(m.content for m in context.annotated), context.context_sources

    async def current(refs):
        async with session_scope() as db:
            return await projections_current(db, sources=refs, subject_id=subject, window_id=target)

    assert GIST not in (await render())[0]
    async with session_scope() as db:
        await AwarenessService(db).set_mode(subject, IsolationMode.continuous)
    text, refs = await render()
    assert GIST in text and RAW not in text and "蓝伞" not in text and "要回去吗" not in text
    assert any(ref.startswith("gist:") and ref.count(":") == 3 for ref in refs)
    assert await current(refs)
    async with session_scope() as db:
        await ConsentService(db).revoke(subject_id=subject, scope="memory.cross_device")
    assert not await current(refs) and GIST not in (await render())[0]
    async with session_scope() as db:
        await ConsentService(db).grant(subject_id=subject, scope="memory.cross_device")
    assert not await current(refs) and GIST in (await render())[0]
    async with session_scope() as db:
        (await db.get_one(Window, origin)).platform_identity = "detached"
    assert GIST not in (await render())[0]


class Group:
    connector_id = "onebot"
    instance_id = "demo"
    configured_account_id = "100200300"
    grants = frozenset({"p1", "p2"})

    async def whole_group_history(self, ref):
        assert ref == "demo:group:600"
        return self.grants


async def test_whole_group_requires_every_input(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch):
    subject = logged_in.subject_id
    window = await start(logged_in)
    await submit(logged_in, window, "今天街口的店开门了。")
    other = await _new_session(logged_in)
    policy = MemoryPolicy(gist_mode="active", shared_events="enabled")
    async with session_scope() as db:
        old = (await db.scalars(select(MemoryGistBatch))).one()
        await db.delete(old)
        group = await db.get_one(Window, window)
        group.channel, group.origin_status = "onebot", "unknown"
        group.visibility = "group_scope"
        group.platform_account_ref = Group.configured_account_id
        group.connector_window_ref = "demo:group:600"
        (await db.get_one(Window, other)).visibility = "group_scope"
        sources = (await db.scalars(select(Message).where(
            Message.window_id == window, Message.role == "user",
        ).order_by(Message.sequence))).all()
        ids = frozenset(m.id for m in sources)
        assert len(ids) == 2
        for i, source in enumerate(sources, start=1):
            source.sender_subject_id = subject
            ep = (await db.scalars(select(MemoryEpisode).where(MemoryEpisode.source_message_id == source.id))).one()
            ep.source_visibility = ep.visibility = "group_scope"
            db.add(IdempotencyKey(id=f"key{i}", scope=PLATFORM_MESSAGE_ID_SCOPE, key=source.id, result_ref=f"p{i}"))
            assert not await schedule(db, window=group, subject_id=subject, source=source, reply=None, policy=policy)
            assert await schedule(
                db, window=group, subject_id=subject, source=source, reply=None, policy=policy, group_sources=ids,
            )
    connector = Group()

    async def resolve(_):
        return connector

    router = Router()
    monkeypatch.setattr(worker, "_connector_for_window", resolve)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    payload = await latest()
    connector.grants = frozenset({"p1"})
    await worker.handle_memory_gist(payload)
    assert not router.calls
    connector.grants = Group.grants
    await worker.handle_memory_gist(payload)
    assert len(router.calls) == 1

    async def ask(target, allowed):
        async with session_scope() as db:
            audience = await AudienceSnapshot.freeze(
                db, subject_id=subject, window_id=target, window_visibility="group_scope",
                whole_group_source_ids=allowed,
            )
        refs: set[str] = set()
        value = await recall_memory_lookup({"query": "路灯"}, audience=audience, context_sources=refs)
        return value, refs

    value, refs = await ask(window, ids)
    assert GIST in value and RAW not in value and any(s.startswith("gist:") for s in refs)
    assert GIST not in (await ask(other, ids))[0]
    partial = frozenset({sources[0].id})
    assert GIST not in (await ask(window, partial))[0]
    async with session_scope() as db:
        arguments = dict(sources=refs, subject_id=subject, window_id=window)
        assert await projections_current(db, **arguments, group_sources=ids)
        assert not await projections_current(db, **arguments, group_sources=partial)
    assert (await logged_in.client.get("/v1/memory/gists")).json()["items"] == []
