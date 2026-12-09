"""PostgreSQL contracts of read metadata in the existing short window context."""

import asyncio
from datetime import timedelta

from sqlalchemy import select

from ling.domains.conversation.service import ConversationService
from ling.infra.models import WindowContext, utcnow


def _entry(item: str = "attachment", **override):
    return {
        "receiver": "bot", "instance": "bridge", "message_id": "msg", "attachment_id": item,
        "turn_id": "turn", "kind": "forward", "platform_id": "4488",
        "coverage": {"offset": 0, "length": 100, "total_chars": 100, "partial": False},
        "signature": "a" * 64,
        **override,
    }


async def test_reads_are_expiring_metadata_not_rolling_summary(postgres_session_factory):
    async with postgres_session_factory.begin() as db:
        service = ConversationService(db)
        ctx = await service.upsert_window_context("window", topic="刚才的话题")
        await service.save_summary("window", summary="早些对话", through_sequence=5, message_count=3)
        summarized_at = ctx.updated_at
        picked = await service.upsert_read_observation("window", _entry(body="不应写入", digest="不应走此入口"))
        assert picked == {**_entry(), "digest": None}
        assert ctx.updated_at == summarized_at and ctx.topic == "刚才的话题"
        assert ctx.summary == "早些对话" and ctx.summary_through_sequence == 5
        expires = ctx.expires_at
        assert await service.set_read_digest("window", _entry(), "实际摘要")
        assert ctx.expires_at == expires and ctx.updated_at == summarized_at

    async with postgres_session_factory.begin() as db:
        service = ConversationService(db)
        assert not await service.read_window_context("another-window")
        reread = await service.upsert_read_observation("window", _entry(turn_id="later"))
        assert reread == {**_entry(turn_id="later"), "digest": "实际摘要"}
        changed = _entry(signature="b" * 64)
        assert await service.upsert_read_observation("window", changed) == {**changed, "digest": None}
        assert not await service.set_read_digest("window", _entry(), "过时后台摘要")
        assert await service.set_read_digest("window", changed, "新版摘要")
        ctx = await service.read_window_context("window")
        assert ctx and ctx.read_observations == [{**changed, "digest": "新版摘要"}]
        ctx.expires_at = utcnow() - timedelta(seconds=10)
        await db.flush()
        assert not await service.read_window_context("window")
        assert not await service.set_read_digest("window", changed, "迟来的摘要")
        assert await service.upsert_read_observation("window", _entry("new"))
        assert ctx.read_observations == [{**_entry("new"), "digest": None}]
        assert ctx.topic is None and ctx.summary == "早些对话"


async def test_existing_short_context_does_not_revive_expired_metadata(postgres_session_factory):
    async with postgres_session_factory.begin() as db:
        service = ConversationService(db)
        assert await service.upsert_read_observation("window", _entry())
        ctx = await service.read_window_context("window")
        assert ctx
        ctx.expires_at = utcnow() - timedelta(seconds=10)
        await db.flush()
        assert not await service.set_read_digest("window", _entry(), "过时")
        await service.upsert_window_context("window", topic="新话题")
        assert ctx.topic == "新话题" and not ctx.read_observations
        assert not await service.set_read_digest("window", _entry(), "过时")


async def test_concurrent_reads_of_new_window_keep_only_three(postgres_session_factory):
    async def add(item):
        async with postgres_session_factory.begin() as db:
            return await ConversationService(db).upsert_read_observation("window", _entry(item))

    assert all(await asyncio.wait_for(asyncio.gather(*(add(str(i)) for i in range(4))), 15))
    async with postgres_session_factory() as db:
        rows = (await db.scalars(select(WindowContext))).all()
        assert len(rows) == 1
        assert rows[0].read_observations and len(rows[0].read_observations) == 3
        assert len({row["attachment_id"] for row in rows[0].read_observations}) == 3


async def test_subject_purge_removes_only_matching_read_sources(postgres_session_factory):
    from ling.domains.memory.purge import purge_subject, request_purge
    from ling.infra.models import Message, Subject, Window

    async with postgres_session_factory.begin() as db:
        db.add_all([Subject(id="alice", display_name="Alice"), Subject(id="bob", display_name="Bob")])
        db.add_all([
            Window(id="alice-private", actor_id="actor", persona_id="persona", subject_id="alice"),
            Window(id="shared", actor_id="actor", persona_id="persona", subject_id="bob", visibility="group_scope"),
            Window(id="other", actor_id="actor", persona_id="persona", subject_id="bob"),
        ])
        await db.flush()
        service = ConversationService(db)
        for index, (window, sender, mid) in enumerate([
            ("alice-private", "alice", "only-alice"),
            ("shared", "bob", "first-bob"),
            ("shared", "alice", "group-alice"),
            ("shared", "bob", "second-bob"),
            ("other", "bob", "other-bob"),
        ], 1):
            db.add(Message(id=mid, window_id=window, sequence=index, sender_subject_id=sender, role="user",
                           text="原始对话保留", origin="user_statement"))
            entry = _entry(mid, message_id=mid)
            assert await service.upsert_read_observation(window, entry)
            assert await service.set_read_digest(window, entry, f"摘要：{mid}")
        await service.upsert_window_context("shared", topic="旧话题", open_questions=["原问题"])
        await service.save_summary("shared", summary="原滚动摘要", through_sequence=4, message_count=3)

    async with postgres_session_factory.begin() as db:
        request = await request_purge(db, subject_id="alice")
    async with postgres_session_factory.begin() as db:
        result = await purge_subject(db, tombstone_id=request.tombstone_id)
        assert result.details["window_read_contexts_scrubbed"] == 2
    async with postgres_session_factory.begin() as db:
        service = ConversationService(db)
        private = await service.read_window_context("alice-private")
        shared = await service.read_window_context("shared")
        other = await service.read_window_context("other")
        assert private and private.read_observations is None
        assert shared and shared.read_observations and [
            row["message_id"] for row in shared.read_observations
        ] == ["second-bob", "first-bob"]
        assert shared.summary == "原滚动摘要" and shared.topic == "旧话题" and shared.open_questions == ["原问题"]
        assert other and other.read_observations and other.read_observations[0]["digest"] == "摘要：other-bob"
        assert await db.get(Message, "group-alice") is not None
        assert not await service.set_read_digest("shared", _entry("group-alice", message_id="group-alice"), "迟到的摘要")
