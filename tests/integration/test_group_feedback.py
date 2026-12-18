import asyncio
import json
import time

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import DeliveryReceiptRow, Message, Operation, PromptSnapshot, utcnow
from tests.integration.test_group_participation_acceptance import (
    GROUP,
    OTHER_SENDER,
    PASS,
    QQ_USER,
    _draft,
    _event_body,
    _post,
    _publish,
    _reply,
)
from tests.integration.test_group_participation_acceptance import (
    room as room,
)
from tests.integration.test_group_participation_replay import (
    assert_participation_scenario,
    observe,
    set_scenarios,
)

pytestmark = pytest.mark.w0_web
SAY = "我想织朵紫藤花，配灰线怎么样？"


async def setup(room, mode="active"):
    await set_scenarios(room)
    await _publish(
        room.env,
        await _draft(
            room.env,
            {
                "memory": {"gist_mode": mode, "shared_events": "enabled"},
                "dialogue": {
                    "direct_inbound_debug": False,
                    "group_attention_deferred": False,
                    "group_reply_delivery_enabled": True,
                    "group_mention_requires_reply": False,
                    "rest_may_skip": False,
                },
            },
        ),
    )
    from ling.settings.service import published_memory_policy

    async with session_scope() as db:
        current = await published_memory_policy(db)
        assert current.gist_mode == mode and current.shared_events == "enabled"
    room.answer = _reply(SAY)
    res = await room.offer(80101, "店里新到了一架子毛线。")
    assert res["delivered"] and [t for _, t in room.peer.attempts] == [SAY]
    room.answer = PASS


async def post(room, mid, body, sender, **options):
    n = len(room.choices)
    req = _event_body(
        message_id=mid,
        message_type="group",
        sub_type="normal",
        group_id=int(GROUP),
        message=body,
        raw_message=body,
        user_id=int(sender),
        sender={"nickname": "阿甲" if sender == QQ_USER else "阿乙", "user_id": int(sender)},
        **options,
    )
    r = await _post(room.env, req)
    assert r.status_code == 200 and r.json()["accepted"]
    assert len(room.choices) == n + 1
    return room.choices[n]


@pytest.mark.parametrize("quote", [False, True])
@pytest.mark.parametrize("mode", ["off", "active"])
async def test_history(room, quote, mode):
    await setup(room, mode)
    await post(room, 80102, "蓝色和黄色摆在一起了。", OTHER_SENDER)
    await post(room, 80103, "在窗台吗？", QQ_USER)
    prefix = ("[CQ:reply,id=80102]" if quote else "") + f"[CQ:at,qq={OTHER_SENDER}]"
    prompt = await post(room, 80104, prefix + "要不你拿蓝的，我拿黄的。", QQ_USER)
    assert_participation_scenario(prompt, addressed=False)
    assert "要不你拿蓝的" in prompt and "蓝色和黄色摆在一起了" in prompt
    async with session_scope() as db:
        s = await db.scalar(select(PromptSnapshot).order_by(PromptSnapshot.created_at.desc()))
        data = s.payload["context"]
        assert data["group_address"] == "at_other"
        assert (
            len(
                list(
                    await db.scalars(
                        select(DeliveryReceiptRow).where(DeliveryReceiptRow.state == "delivered")
                    )
                )
            )
            == 1
        )
    assert len(room.peer.attempts) == 1 and observe(prompt)["option"]
    assert observe(prompt)["totals"] == [("1", "1")]
    assert prompt.count(SAY) == 1
    viewport = next(item["content"] for item in json.loads(prompt) if 'kind="qq_viewport"' in item["content"])
    screen = json.loads(viewport.split('untrusted="true">', 1)[1].split("</external_data>", 1)[0])
    spoken = [row for row in screen["messages"] if row["role"] == "assistant"]
    assert len(spoken) == 1 and spoken[0]["message_id"] == "9001" and spoken[0]["text"] == SAY
    assert "已经确认说出的片段" not in prompt  # No second fallback copy of the same speech.
    if quote:
        assert "其中 1 条引用了可见的群友消息。" in prompt


@pytest.mark.parametrize("late", [False, True])
async def test_order(room, late):
    earlier = int(time.time()) - 25
    await setup(room)
    if not late:
        await asyncio.sleep(1.05)
    stamp = earlier if late else int(time.time())
    prompt = await post(room, 80202, "蓝色的快卖光了。", OTHER_SENDER, time=stamp)
    async with session_scope() as db:
        last = await db.scalar(select(Message).where(Message.role == "actor"))
        inp = await db.scalar(
            select(Message).where(Message.role == "user").order_by(Message.sequence.desc())
        )
        assert int(inp.platform_event_at.timestamp()) == stamp
        assert (stamp < last.delivery_confirmed_at.timestamp()) == late
        assert inp.created_at > last.delivery_confirmed_at

    if late:
        assert "晚到的旧消息" in prompt and "上次确认发言后，当前可见 1 条新群消息" not in prompt
    else:
        assert "平台时间在确认之后的有 1 条" in prompt
    assert SAY in prompt and len(room.peer.attempts) == 1


@pytest.mark.parametrize(
    "change",
    [
        "hidden", "recalled", "unconfirmed", "different_account", "stale_attempt",
        "source_retracted", "missing_account", "missing_receipt", "changed_text",
    ],
)
async def test_fragment_needs_current_delivered_source(room, change):
    from ling.infra.models import Window
    from ling.kernel.group_participation import apply_choice, open_group

    await setup(room)
    async with session_scope() as db:
        last = await db.scalar(select(Message).where(Message.role == "actor"))
        source = await db.scalar(select(Message).where(Message.role == "user"))
        win = await db.get(Window, last.window_id)
        view = await open_group(db, win, visible_ids=(source.id,))
        assert SAY in view.prompt()
        if change == "source_retracted":
            source.retracted_at = source.created_at
        elif change == "missing_account":
            op = await db.scalar(select(Operation).where(Operation.kind == "delivery"))
            assert op.payload["onebot_account"]
            op.payload = {key: value for key, value in op.payload.items() if key != "onebot_account"}
        elif change == "missing_receipt":
            receipt = await db.scalar(select(DeliveryReceiptRow).where(DeliveryReceiptRow.state == "delivered"))
            await db.delete(receipt)
        elif change == "changed_text":
            last.text += "这句从未发送。"
        elif change == "hidden":
            last.memory_hidden_at = last.created_at
        elif change == "recalled":
            last.recalled_at = last.created_at
        elif change == "unconfirmed":
            last.delivery_confirmed_at = None
        elif change == "different_account":
            win.platform_account_ref = "alternative-account"
        else:
            last.attempt += 1
        await db.flush()
        assert SAY not in (await open_group(db, win, visible_ids=(source.id,))).prompt()
        assert not await apply_choice(
            db, win, view, action="speak", intention=None, sources=(source.id,)
        )


async def test_latest_speech_rechecks_earlier_speech_as_a_dependency(room):
    from ling.infra.models import Window
    from ling.kernel.group_feedback import still_visible
    from ling.kernel.group_participation import open_group

    await setup(room)
    result, prompt = await room.choose(80401, "配米色线呢？", _reply("米色也不错。"))
    assert result["delivered"] and SAY in prompt
    async with session_scope() as db:
        earlier, latest = await db.scalars(
            select(Message).where(Message.role == "actor").order_by(Message.sequence)
        )
        assert f"message:{earlier.id}" in latest.context_sources
        source = await db.scalar(
            select(Message).where(Message.role == "user").order_by(Message.sequence.desc())
        )
        win = await db.get(Window, latest.window_id)
        view = await open_group(db, win, visible_ids=(source.id,), displayed_speech_ids=(latest.id,))
        assert {earlier.id, latest.id} <= set(view.feedback.originals)
        assert not view.feedback.text
        assert await still_visible(db, win, view.feedback, view.snapshot.binding)

        earlier.recalled_at = utcnow()
        await db.flush()
        assert not await still_visible(db, win, view.feedback, view.snapshot.binding)


async def test_inflight_recall_cannot_send_or_leave_a_note(room):
    await setup(room)
    await post(room, 80511, "蓝色和黄色摆在一起了。", OTHER_SENDER)
    room.release.clear()
    room.started.clear()
    room.answer = _reply("跟着过时的建议继续")
    task = asyncio.create_task(room.offer(80512, "[CQ:reply,id=80511]要不你拿蓝的，我拿黄的。"))
    try:
        await asyncio.wait_for(room.started.wait(), 5)
        assert SAY in room.choices[-1]
        async with session_scope() as db:
            last = await db.scalar(select(Message).where(Message.role == "actor"))
            last.recalled_at = last.created_at
    finally:
        room.release.set()
        await task
    assert len(room.peer.attempts) == 1


@pytest.mark.parametrize("asleep", [False, True])
async def test_ordinary_group_entry_honors_a_real_nap(room, monkeypatch, asleep):
    from tests.integration.test_body_coordination import DONE, record, start

    await setup(room)
    await _publish(
        room.env,
        await _draft(
            room.env,
            {
                "dialogue": {
                    "rest_may_skip": True,
                    "group_attention_deferred": False,
                    "direct_inbound_debug": False,
                    "group_mention_requires_reply": False,
                    "group_reply_delivery_enabled": True,
                }
            },
        ),
    )
    aid = await start(room.env, monkeypatch)
    if asleep:
        await record(
            room.env,
            aid,
            "nap",
            dict(action="body", kind="sleep", movement="小睡", minutes=30),
            DONE,
            utcnow(),
        )
    calls = len(room.choices)
    room.answer = _reply("还有一根蓝线。")
    outcome = await room.offer(80601, "这次配天蓝色。")
    assert len(room.choices) - calls == int(not asleep)
    assert len(room.peer.attempts) == (1 if asleep else 2)
    if asleep:
        assert outcome["decision"] == "deferred_attention"
        async with session_scope() as db:
            msg = await db.scalar(
                select(Message).where(Message.role == "user").order_by(Message.sequence.desc())
            )
            assert msg.attention_state == "unseen"


@pytest.mark.parametrize("loss", ["none", "retracted_at", "memory_hidden_at", "legacy"])
async def test_original_changes_affect_ordinary_and_nearby_history(room, loss):
    await setup(room)
    async with session_scope() as db:
        source = await db.scalar(select(Message).where(Message.role == "user"))
        response = await db.scalar(select(Message).where(Message.role == "actor"))
        assert "message:" + source.id in response.context_sources
        if loss == "legacy":
            response.context_sources = None
            response.group_feedback_binding = None
            source.memory_hidden_at = utcnow()
        elif loss != "none":
            setattr(source, loss, utcnow())
    recent = await post(room, 80902, "蓝色能用吗？", OTHER_SENDER)
    nearby = await post(room, 80903, "[CQ:reply,id=80902]也想知道怎么挑颜色。", QQ_USER)
    assert recent.count(SAY) == nearby.count(SAY) == (1 if loss == "none" else 0)


async def test_overlapping_platform_second_is_neither_late_nor_certainly_after(room):
    from datetime import timedelta

    await setup(room)
    async with session_scope() as db:
        response = await db.scalar(select(Message).where(Message.role == "actor"))
        response.created_at = response.delivery_confirmed_at - timedelta(seconds=10)
        overlapping = int(response.delivery_confirmed_at.timestamp()) - 4
    prompt = await post(room, 80203, "可能正好撞在一起了。", OTHER_SENDER, time=overlapping)
    assert "先后不确定" in prompt
    assert "平台时间在确认之后的有" not in prompt and "晚到的旧消息" not in prompt
