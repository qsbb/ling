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


@pytest.mark.parametrize("advance", [False, True])
async def test_inbound_receipt_only_confirms_its_original_draft(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, advance: bool,
) -> None:
    from ling.kernel.bridge import InboundBridge
    from tests.integration.test_independent_activity import _Platform
    from tests.integration.test_independent_onebot import _install, _qq, _row
    from tests.integration.test_onebot_loop import _bind

    deliver = InboundBridge._deliver
    originals: list[str] = []

    async def late_receipt(self, **kwargs):
        delivery = await deliver(self, **kwargs)
        assert delivery.delivered
        db = self._session
        original = (await db.scalars(select(Message).where(
            Message.turn_id == kwargs["turn_id"], Message.role == "actor",
        ))).one()
        assert original.delivery_confirmed_at is None
        originals.append(original.id)
        turn = await db.get_one(Turn, original.turn_id)
        if advance:
            turn.attempt += 1
        db.add(Message(
            id="later_draft", text="展出的照片都取回来了。", window_id=turn.window_id,
            turn_id=turn.id, sequence=original.sequence + 1, role="actor", state=original.state,
            attempt=turn.attempt, origin=original.origin, context_sources=[],
        ))
        await db.flush()
        return delivery

    monkeypatch.setattr(InboundBridge, "_deliver", late_receipt)
    await _install(logged_in, _Platform())
    await _bind(logged_in)
    await _qq(logged_in, 682010, RAW)
    window = (await _row(RAW)).window_id
    assert len(originals) == 1
    async with session_scope() as db:
        draft = await db.get_one(Message, "later_draft")
        assert draft.window_id == window and draft.delivery_confirmed_at is None
        original = await db.get_one(Message, originals[0])
        assert (original.delivery_confirmed_at is None) is advance


async def test_delayed_receipt_does_not_accept_another_attempt_or_message(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ling.domains.conversation.service import ConversationService, ReplyReceiptTarget

    window, actor, turn_id = await reply(logged_in, monkeypatch)
    newer, extra = "寄给你的书已经到了。", "书店也打烊啦。"
    async with session_scope() as db:
        original = await db.get_one(Message, actor)
        turn = await db.get_one(Turn, turn_id)
        delayed = ReplyReceiptTarget(window, turn_id, turn.attempt, actor)
        turn.attempt += 1
        current = ReplyReceiptTarget(window, turn_id, turn.attempt, "current")
        for number, (key, body) in enumerate((("current", newer), ("extra", extra)), 1):
            db.add(Message(
                id=key, text=body, window_id=window, role="actor", turn_id=turn_id,
                sequence=original.sequence + number, attempt=turn.attempt, state=original.state,
                origin=original.origin, context_sources=[],
            ))
    async with session_scope() as db:
        service = ConversationService(db)
        await service.confirm_reply_delivery(delayed)
        await service.retain_confirmed_reply(delayed, confirmed="错了。")
        await service.retain_confirmed_reply(delayed, confirmed="")
        assert (await db.get_one(Message, "current")).text == newer
        assert (await db.get_one(Message, actor)).text == CLAIM
        assert not await db.scalar(select(Message.id).where(
            Message.turn_id == turn_id, Message.role == "actor", Message.delivery_confirmed_at.is_not(None),
        ))
    _, before = await render(logged_in, window, CHECK)
    assert RAW in before and CLAIM not in before and newer not in before and extra not in before
    async with session_scope() as db:
        service = ConversationService(db)
        await service.confirm_reply_delivery(current)
        await service.confirm_reply_delivery(current)
        assert (await db.get_one(Message, "current")).delivery_confirmed_at is not None
        for key in (actor, "extra"):
            assert (await db.get_one(Message, key)).delivery_confirmed_at is None
    _, after = await render(logged_in, window, CHECK)
    assert RAW in after and newer in after and CLAIM not in after and extra not in after
