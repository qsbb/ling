"""私聊收消息只读当前生活状态，不能和生成中的轮次互等。"""
import asyncio
from datetime import timedelta

from ling.domains.presence.service import PresenceService
from ling.infra.db import session_scope
from ling.infra.models import PresenceState, utcnow
from tests.integration.conftest import TestEnv
from tests.integration.test_attention_tickets import _rows, _say, _setup


async def test_inbound_does_not_need_the_generating_turns_presence_lock(logged_in: TestEnv) -> None:
    await _setup(logged_in)
    actor = logged_in.settings.actor_id
    async with session_scope() as session:
        await PresenceService(session, actor_id=actor).settle()

    async with session_scope() as generating:
        await generating.get(PresenceState, actor, with_for_update=True)
        # 入站必须能在写锁释放前完成。超时只用于打断错误实现的无限等待。
        result = await asyncio.wait_for(_say(logged_in, "改成周日吧", 77112), timeout=5)
        assert result["accepted"] and result["decision"] == "deferred_attention"
        assert len(await _rows(["改成周日吧"])) == 1


async def test_snapshot_projects_the_same_decay_without_writing(logged_in: TestEnv) -> None:
    actor = logged_in.settings.actor_id
    now = utcnow()
    async with session_scope() as session:
        presence = PresenceService(session, actor_id=actor)
        row = await presence.settle(now=now)
        row.energy, row.social_load = 10, 84
        row.settled_at = now - timedelta(hours=3)
        await session.flush()
        before = (row.energy, row.social_load, row.satiety, row.settled_at, row.revision)
        view = await presence.snapshot(now=now)
        await session.refresh(row)
        assert before == (row.energy, row.social_load, row.satiety, row.settled_at, row.revision)
        assert not hasattr(view, "energy") and view.social_load < before[1] and view.satiety < before[2]
        assert view == await presence.view(now=now)
        assert row.revision == before[-1] + 1


async def test_snapshot_sees_committed_changes_without_initializing_an_actor(logged_in: TestEnv) -> None:
    actor = "new-presence"
    async with session_scope() as session:
        view = await PresenceService(session, actor_id=actor).snapshot()
        assert view.satiety == 70
        assert await session.get(PresenceState, actor) is None
    async with session_scope() as seed:
        await PresenceService(seed, actor_id=actor).settle()
    async with session_scope() as reader:
        cached = await reader.get(PresenceState, actor)
        assert cached.satiety == 70
        async with session_scope() as writer:
            row = await writer.get(PresenceState, actor)
            row.satiety = 10
        assert (await PresenceService(reader, actor_id=actor).snapshot()).satiety == 10
