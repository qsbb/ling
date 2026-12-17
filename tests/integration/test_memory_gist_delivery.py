"""A retained draft is not evidence of what the other person received."""

from __future__ import annotations

import pytest
from sqlalchemy import select, update

from ling.domains.memory.service import active_source
from ling.infra.db import session_scope
from ling.infra.models import MemoryRow, Message, Turn, utcnow
from tests.integration.conftest import TestEnv
from tests.integration.test_independent_activity import _base
from tests.integration.test_memory_gist_retrieval import render
from tests.integration.test_memory_gists import RAW, start
from tests.integration.test_memory_policy import _publish

pytestmark = pytest.mark.w0_web
CLAIM = "我已经把照片发给你了。"
CHECK = "你照片发成功了吗？"


async def reply(env: TestEnv, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str, str]:
    _, window = await _base(env, monkeypatch, fact=RAW)
    await _publish(env, {"memory": {"gist_mode": "active"}})
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == window).values(created_at=utcnow()))
        row = (await db.scalars(select(Message).where(
            Message.window_id == window, Message.role == "actor",
        ))).one()
        assert row.turn_id and row.delivery_confirmed_at is not None
        row.text = CLAIM
        row.delivery_confirmed_at = None
        row.context_sources = []
        return window, row.id, row.turn_id


async def test_web_text_does_not_need_a_platform_receipt(logged_in: TestEnv) -> None:
    window = await start(logged_in)
    async with session_scope() as db:
        await db.execute(update(Message).where(
            Message.window_id == window, Message.role == "actor",
        ).values(text=CLAIM, delivery_confirmed_at=None, context_sources=[]))
    _, text = await render(logged_in, window, CHECK)
    assert RAW in text and CLAIM in text


async def test_recent_exchange_only_knows_delivered_current_attempt(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = logged_in
    window, message, turn = await reply(env, monkeypatch)

    async def visible(expected: bool) -> None:
        _, text = await render(env, window, CHECK)
        assert RAW in text
        assert (CLAIM in text) is expected

    await visible(False)
    async with session_scope() as db:
        (await db.get_one(Message, message)).delivery_confirmed_at = utcnow()
    await visible(True)
    async with session_scope() as db:
        (await db.get_one(Turn, turn)).attempt += 1
    await visible(False)
    async with session_scope() as db:
        row = await db.get_one(Message, message)
        row.attempt += 1
        row.delivery_confirmed_at = None
    await visible(False)
    async with session_scope() as db:
        (await db.get_one(Message, message)).delivery_confirmed_at = utcnow()
    await visible(True)
    async with session_scope() as db:
        (await db.get_one(Message, message)).recalled_at = utcnow()
    await visible(False)


async def test_pinning_and_reusing_a_reply_recheck_its_attempt(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    window, message, turn = await reply(logged_in, monkeypatch)

    async def pin():
        return await logged_in.client.post("/v1/memory/pin", json={"window_id": window, "message_id": message})

    assert (await pin()).status_code == 404
    async with session_scope() as db:
        (await db.get_one(Message, message)).delivery_confirmed_at = utcnow()
    accepted = await pin()
    assert accepted.status_code == 200
    live = select(MemoryRow.id).where(MemoryRow.id == accepted.json()["memory_id"], active_source(MemoryRow))
    async with session_scope() as db:
        assert await db.scalar(live)
        (await db.get_one(Turn, turn)).attempt += 1
    assert (await pin()).status_code == 404
    async with session_scope() as db:
        assert await db.scalar(live) is None
        (await db.get_one(Message, message)).attempt += 1
    async with session_scope() as db:
        assert await db.scalar(live)
        (await db.get_one(Message, message)).delivery_confirmed_at = None
    async with session_scope() as db:
        assert await db.scalar(live) is None
