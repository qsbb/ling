"""Check transaction visibility, real claim and acknowledgement for a production producer."""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import OutboxEvent


async def test_maintenance_rollback_then_dispatch_once(web_env, monkeypatch):
    topic = "memory.archive"
    query = select(OutboxEvent).where(OutboxEvent.topic == topic)

    @asynccontextmanager
    async def rolled_back():
        async with session_scope() as session:
            yield session
            await session.flush()
            assert await session.scalar(query)
            await session.rollback()

    with monkeypatch.context() as patch:
        patch.setattr(worker, "session_scope", rolled_back)
        await worker.enqueue_maintenance()
    async with session_scope() as session:
        assert not await session.scalar(query)
    await worker.enqueue_maintenance()
    await worker.enqueue_maintenance()
    async with session_scope() as session:
        row = (await session.scalars(query)).one()
        assert row.state == "pending"
        payload = row.payload
    invoked = AsyncMock(wraps=worker.HANDLERS[topic])
    monkeypatch.setitem(worker.HANDLERS, topic, invoked)
    assert await worker.drain_outbox(limit=1, only_topic=topic) == 1
    assert await worker.drain_outbox(limit=1, only_topic=topic) == 0
    invoked.assert_awaited_once_with(payload)
    async with session_scope() as session:
        row = (await session.scalars(query)).one()
        assert row.state == "done" and row.processed_at


async def test_app_has_registered_connection_factories(web_env):
    assert web_env.app.state.connector_runtime.registration_status("unused") == {
        "access": "settings", "onebot": "factory", "qqbot": "factory",
    }
