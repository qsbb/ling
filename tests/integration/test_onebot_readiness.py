"""Connection changes are operational evidence, not a change in person or a send receipt."""

from __future__ import annotations

import asyncio
import json
from functools import partial

import pytest
from connectors.onebot import ws_session
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import OneBotConnection, OneBotIntakeNode
from ling.kernel import onebot_intake, onebot_readiness
from tests.integration.test_group_directory import _pair
from tests.integration.test_group_routing import _bot

pytestmark = pytest.mark.w0_web


async def test_worker_checks_its_own_direct_generation_without_sending(logged_in, monkeypatch):
    env = logged_in
    await _pair(env)
    connector, fake = _bot(False)
    worker, remote = _bot(False)
    env.app.state.onebot_connector = connector
    connector._ling_config_generation = worker._ling_config_generation = 0
    seen = []

    async def check_api(*, refresh=False):
        assert refresh
        return "100001"

    async def check_worker(*, refresh=False):
        assert refresh
        seen.append("worker")
        return "100001"

    async def resolve(channel, ref, *, instance_key):
        assert (channel, ref, instance_key) == ("onebot", "onebot-loop:group:97888", ("onebot", "default"))
        return worker

    monkeypatch.setattr(connector, "verified_recovery_receiver", check_api)
    monkeypatch.setattr(worker, "verified_recovery_receiver", check_worker)
    monkeypatch.setattr(onebot_readiness, "load_window_connector", resolve)
    monkeypatch.setattr(onebot_readiness, "POLL", 0.04)
    first = await onebot_readiness.probe(env.app, "default", "97888")
    assert first["login"] and not first["ready"]
    await onebot_intake.synchronize(env.settings, "worker-test")

    async def request():
        result = asyncio.create_task(onebot_readiness.probe(env.app, "default", "97888"))
        async with asyncio.timeout(3):
            while not result.done():
                await onebot_readiness.direct_check(env.settings)
                await asyncio.sleep(0.01)
        return await result

    assert (await request())["ready"]
    worker._ling_config_generation = 2
    assert (await request())["worker"] == "incompatible"
    assert seen == ["worker"] and fake.sent == remote.sent == []
    async with session_scope() as db:
        nodes = await onebot_intake.peers(db, env.settings.actor_id)
        assert all(node.role in ("api", "worker") for node in nodes)
        assert await db.scalar(select(OneBotIntakeNode).where(OneBotIntakeNode.role == "checked"))


async def test_queue_overflow_and_reconnect_have_distinct_persistent_boundaries(logged_in, monkeypatch):
    connector, _ = _bot(False)
    connector._ling_link_observer = partial(onebot_readiness.observe_link, logged_in.app, "default", connector)
    connector._ling_config_generation = 3
    transport = ws_session.WsTransport(connector, reverse=True)
    monkeypatch.setattr(ws_session, "MAX_EVENTS", 2)

    async def fixture():
        for _ in range(3):
            yield json.dumps({"post_type": "meta_event", "meta_event_type": "heartbeat"})

    for _ in range(2):
        async with transport.connect(fixture()) as socket:
            await asyncio.wait_for(socket.events.get(), 2)
            assert transport.reason == "event_queue_full"
    async with session_scope() as db:
        rows = list(await db.scalars(select(OneBotConnection).order_by(OneBotConnection.opened_at)))
        assert len(rows) == 2 and rows[0].id != rows[1].id
        assert all(row.generation == 3 and row.receiver == "100001" and row.closed_at
                   and not row.verified_at and row.reason == "event_queue_full" and row.unprocessed > 0
                   for row in rows)
