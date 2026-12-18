"""The recent group overlay uses real OneBot reply receipts and their exact scope."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import DeliveryReceiptRow, Message, Operation, Turn, Window, utcnow
from ling.kernel.group_recent_speech import quoted_group_speech, recent_group_speech
from tests.integration.test_group_feedback import SAY, setup
from tests.integration.test_group_participation_acceptance import GROUP, _reply
from tests.integration.test_group_participation_acceptance import room as room

pytestmark = pytest.mark.w0_web


async def _latest(db):
    message = await db.scalar(select(Message).where(Message.role == "actor").order_by(Message.sequence.desc()).limit(1))
    window = await db.get_one(Window, message.window_id)
    return message, window


async def test_group_recent_speech_comes_from_real_onebot_http_delivery(room):
    await setup(room)
    async with session_scope() as db:
        produced, window = await _latest(db)
        anchor = utcnow() + timedelta(seconds=1)
        result, = await recent_group_speech(db, window, anchor_sequence=produced.sequence + 1, anchor_at=anchor)
        assert result.message.message_id == produced.id and result.message.text == SAY
        assert result.platform_ids == ("9001",) and result.confirmed_at < anchor
        match = await quoted_group_speech(
            db, window, platform_id="09001", anchor_sequence=produced.sequence + 1, anchor_at=anchor,
        )
        assert match == result
        assert not await recent_group_speech(
            db, window, anchor_sequence=produced.sequence, anchor_at=anchor,
        )
    assert len(room.peer.attempts) == 1


@pytest.mark.parametrize("cut", ["forget", "recall", "attempt", "unbound_operation", "changed_account", "receipt_late"])
async def test_confirmed_group_speech_requires_same_live_binding_attempt_and_prior_receipt(room, cut):
    await setup(room)
    async with session_scope() as db:
        produced, window = await _latest(db)
        anchor = utcnow() + timedelta(seconds=1)
        kwargs = {"anchor_sequence": produced.sequence + 1, "anchor_at": anchor}
        assert await recent_group_speech(db, window, **kwargs)
        if cut == "forget":
            produced.memory_hidden_at = utcnow()
        elif cut == "recall":
            produced.recalled_at = utcnow()
        elif cut == "attempt":
            turn = await db.get_one(Turn, produced.turn_id)
            turn.attempt += 1
        elif cut == "unbound_operation":
            operation = await db.scalar(select(Operation).where(Operation.kind == "delivery"))
            operation.payload = {k: v for k, v in operation.payload.items() if k != "onebot_account"}
        elif cut == "changed_account":
            window.platform_account_ref = "9990009"
        else:
            receipt = await db.scalar(select(DeliveryReceiptRow).where(DeliveryReceiptRow.state == "delivered"))
            receipt.observed_at = anchor + timedelta(seconds=1)
        await db.flush()
        assert not await recent_group_speech(db, window, **kwargs)
        assert await quoted_group_speech(db, window, platform_id="9001", **kwargs) is None


async def test_partial_real_send_is_retained_but_failed_tail_never_enters_context(room):
    await room.configure(debug=True)
    room.peer.reject = 2
    room.answer = _reply("只说出这一句。<<<SPLIT/>>>尾句被拒绝。")
    response = await room.offer(90020, "请分两句说。")
    assert response["parts_sent"] == 1 and response["parts_total"] == 2
    async with session_scope() as db:
        produced, window = await _latest(db)
        result, = await recent_group_speech(
            db, window, anchor_sequence=produced.sequence + 1, anchor_at=utcnow() + timedelta(seconds=1),
        )
        assert result.message.text == "只说出这一句。" and result.platform_ids == ("9001",)


async def test_native_id_is_not_accepted_when_reused_in_this_same_active_group(room):
    await setup(room)
    room.answer = _reply("这是后来真的发过的一句。")
    second = await room.offer(90121, "还想补充什么？")
    assert second["delivered"]
    async with session_scope() as db:
        produced, window = await _latest(db)
        later = await db.scalar(select(DeliveryReceiptRow).where(DeliveryReceiptRow.platform_message_id == "9002"))
        later.platform_message_id = "09001"
        await db.flush()
        kwargs = {"anchor_sequence": produced.sequence + 1, "anchor_at": utcnow() + timedelta(seconds=1)}
        fresh, = await recent_group_speech(db, window, **kwargs)
        assert fresh.message.text == "这是后来真的发过的一句。" and not fresh.platform_ids
        assert await quoted_group_speech(db, window, platform_id="9001", **kwargs) is None



async def test_native_quote_uses_the_exact_confirmed_part_not_adjacent_bubbles(room):
    await room.configure(debug=True)
    room.answer = _reply("前一条。<<<SPLIT/>>>被引用的后一条。")
    response = await room.offer(90701, "请分两句说。")
    assert response["parts_sent"] == 2
    async with session_scope() as db:
        produced, window = await _latest(db)
        kwargs = {"anchor_sequence": produced.sequence + 1, "anchor_at": utcnow() + timedelta(seconds=1)}
        result = await quoted_group_speech(db, window, platform_id="9002", **kwargs)
        assert result is not None and result.message.text == "被引用的后一条。"
        assert result.platform_ids == ("9002",)
        whole, = await recent_group_speech(db, window, **kwargs)
        assert whole.message.text == "前一条。\n被引用的后一条。" and whole.platform_ids == ("9001", "9002")


async def test_older_exact_quote_is_not_lost_just_because_recent_preview_has_ended(room):
    await setup(room)
    async with session_scope() as db:
        produced, window = await _latest(db)
        ended = utcnow() - timedelta(hours=3)
        produced.delivery_confirmed_at = ended
        row = await db.scalar(select(DeliveryReceiptRow).where(DeliveryReceiptRow.platform_message_id == "9001"))
        row.observed_at = ended
        await db.flush()
        scope = {"anchor_sequence": produced.sequence + 1, "anchor_at": utcnow()}
        assert await recent_group_speech(db, window, **scope) == ()
        exact = await quoted_group_speech(db, window, platform_id="9001", **scope)
        assert exact is not None and exact.message.text == SAY


async def test_onebot_native_receipt_does_not_cross_group_windows(room):
    await setup(room)
    room.answer = _reply("另一群里真实确认的话。")
    response = await room.offer(90705, "另一群看什么？", group=str(int(GROUP) + 1))
    assert response["delivered"]
    async with session_scope() as db:
        produced = await db.scalar(select(Message).where(Message.role == "actor", Message.turn_id == response["turn_id"]))
        assert produced is not None and produced.text == "另一群里真实确认的话。"
        window = await db.get_one(Window, produced.window_id)
        kwargs = {"anchor_sequence": produced.sequence + 1, "anchor_at": utcnow() + timedelta(seconds=1)}
        assert await quoted_group_speech(db, window, platform_id="9001", **kwargs) is None
        match = await quoted_group_speech(db, window, platform_id="9002", **kwargs)
        assert match is not None and match.message.text == produced.text


async def test_platform_rejected_entire_group_message_stays_absent(room):
    await room.configure(debug=True)
    room.peer.reject = 1
    room.answer = _reply("这句仅生成了但平台没收。")
    response = await room.offer(90720, "发一句测试吗？")
    assert response["parts_sent"] == 0 and not response["delivered"]
    async with session_scope() as db:
        produced, window = await _latest(db)
        assert not await recent_group_speech(
            db, window, anchor_sequence=produced.sequence + 1, anchor_at=utcnow() + timedelta(seconds=1),
        )
