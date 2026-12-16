"""平台角标在角色打开会话时整窗清零，逐条查看证据、待处理票据独立保留。"""

from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.domains.attention import DECISION_TEXT_LIMIT
from ling.domains.attention.service import GroupAttentionScheduler, PollResult
from ling.domains.conversation.service import ConversationService
from ling.infra.db import session_scope
from ling.infra.models import Message, Window, utcnow
from ling.kernel.attention_tickets_runtime import process_due_tickets
from ling.kernel.qq_browse import QQBrowse
from ling.ports.config import EffectiveConfig
from ling.ports.model import ModelError, ModelErrorKind
from tests.integration.conftest import TestEnv
from tests.integration.test_attention_polling import _Chooser
from tests.integration.test_attention_tickets import _say, _setup
from tests.integration.test_autonomy_choice import _Router
from tests.integration.test_onebot_loop import CFG, GROUP, _event_body, _post
from tests.integration.test_tools_turn_wiring import _draft, _publish

pytestmark = pytest.mark.w0_web


async def _counts(env: TestEnv) -> dict[str, int]:
    response = await env.client.get("/v1/sessions")
    assert response.status_code == 200, response.text
    return {s["session_id"]: s["unread_count"] for s in response.json()["sessions"]}


async def test_platform_badge_clears_on_entry_even_before_finishing_one_page(logged_in: TestEnv):
    await _setup(logged_in)
    for mid, text in [(801, "先说这句"), (802, "还有这句"), (804, "最后这句")]:
        event = _event_body(message_type="group", sub_type="normal", group_id=int(GROUP),
                            message_id=mid, message=text, raw_message=text)
        assert (await _post(logged_in, event)).json()["decision"] == "deferred_attention"
    await _post(logged_in, event)  # 平台重投不能多一条未读
    assert (await _say(logged_in, "单独问一下", 803))["decision"] == "deferred_attention"

    async with session_scope() as db:
        windows = {w.visibility: w for w in await db.scalars(select(Window).where(Window.channel == "onebot"))}
        group, private = windows["group_scope"], windows["subject_private"]
        first, second, last = (await db.scalars(select(Message.id).where(
            Message.window_id == group.id, Message.role == "user",
        ).order_by(Message.sequence))).all()
        group.last_read_sequence = 3  # 升级前，管理员已经点开过
        await ConversationService(db).add_message(group.id, role="actor", text="代发消息")

    path = f"/v1/sessions/{group.id}"
    counts = await _counts(logged_in)
    assert (counts[group.id], counts[private.id]) == (3, 1)
    assert (await logged_in.client.get(path + "/messages")).status_code == 200
    assert (await logged_in.client.get(path)).json()["unread_count"] == 3
    legacy = await logged_in.client.post(path + "/read", json={"sequence": 999})
    assert legacy.json() == {"session_id": group.id, "last_read_sequence": 0, "unread_count": 3}
    assert await _counts(logged_in) == counts

    reader = QQBrowse(group, CFG.self_id, logged_in.app.state.onebot_connector,
                      logged_in.app.state.router, EffectiveConfig(revision=1))
    reader.viewport.size = 2
    page = await reader.initial()
    assert "最后这句" in page[0].content and "先说这句" not in page[0].content
    counts = await _counts(logged_in)
    assert (counts[group.id], counts[private.id]) == (0, 1)
    assert (await logged_in.client.post(path + "/read", json={"sequence": 999})).json()["unread_count"] == 0
    await reader.finish()
    async with session_scope() as db:
        assert (await db.get(Window, group.id)).last_read_sequence == 3
        assert (await db.get(Message, first)).seen_at is None
        assert (await db.get(Message, second)).seen_at is not None
        assert (await db.get(Message, last)).seen_at is not None
    assert await _counts(logged_in) == counts


@pytest.mark.parametrize("withdrawn", [False, True])
async def test_group_poll_opens_at_original_and_clears_only_on_success(logged_in: TestEnv, withdrawn: bool):
    await _setup(logged_in)
    for mid, text in enumerate(("上一句", "轮询选中的原件", "首屏以后的消息"), start=811):
        event = _event_body(message_type="group", sub_type="normal", group_id=int(GROUP),
                            message_id=mid, message=text, raw_message=text)
        assert (await _post(logged_in, event)).json()["decision"] == "deferred_attention"

    async with session_scope() as db:
        group = (await db.scalars(select(Window).where(Window.channel == "onebot"))).one()
        first, target, last = (await db.scalars(select(Message).where(
            Message.window_id == group.id, Message.role == "user",
        ).order_by(Message.sequence))).all()
        if withdrawn:
            target.retracted_at = utcnow()
        router = logged_in.app.state.router
        config = EffectiveConfig(revision=1)
        reader = QQBrowse(group, CFG.self_id, logged_in.app.state.onebot_connector, router, config)
        reader.viewport.size = 2
        result = PollResult(window_id=group.id, decision="browse", target_message_id=target.id)
        await QQBrowse.for_group_batch(db, group, result, router, config, reader, None, settings=logged_in.settings)

    before = await _counts(logged_in)
    assert before[group.id] == (2 if withdrawn else 3)
    if withdrawn:
        with pytest.raises(ModelError):
            await reader.initial()
        assert not reader.viewport.seen_message_ids
        assert await _counts(logged_in) == before
        return
    page = await reader.initial()
    assert target.text in page[0].content and last.text not in page[0].content
    assert reader.viewport.seen_message_ids == {first.id, target.id}
    assert (await _counts(logged_in))[group.id] == 0
    async with session_scope() as db:
        assert await reader.claim_group_read(db, "poll-turn")
        assert reader.read_group_ids == (target.id,)
        assert (await db.get(Message, last.id)).seen_at is None
        assert (await db.get(Window, group.id)).actor_read_sequence == last.sequence


async def test_private_entry_clears_even_when_the_newest_text_has_no_platform_id(logged_in: TestEnv):
    await _setup(logged_in)
    await _say(logged_in, "这一条有平台编号", 891)
    async with session_scope() as db:
        window = (await db.scalars(select(Window).where(Window.channel == "onebot"))).one()
        missing = await ConversationService(db).add_message(
            window.id, role="user", text="旧记录缺编号", attention_state="missed", sender_subject_id=window.subject_id,
        )
    assert (await _counts(logged_in))[window.id] == 2
    reader = QQBrowse(window, CFG.self_id, logged_in.app.state.onebot_connector,
                      logged_in.app.state.router, EffectiveConfig(revision=1))
    page = await reader.navigate({"action": "current"})
    assert "这一条有平台编号" in page and "旧记录缺编号" not in page
    assert (await _counts(logged_in))[window.id] == 0
    await reader.finish()
    async with session_scope() as db:
        assert (await db.get(Message, missing.message_id)).seen_at is None


async def test_group_poll_opens_whole_window_but_not_later_arrivals(logged_in: TestEnv):
    async with session_scope() as db:
        conv = ConversationService(db)
        group = await conv.create_window(subject_id=logged_in.subject_id, channel="qqbot")
        group.visibility = "group_scope"
        for text in ("字" * DECISION_TEXT_LIMIT, "还没翻到的消息"):
            await conv.add_message(group.id, role="user", text=text, attention_state="unseen")
    assert (await _counts(logged_in))[group.id] == 2

    async def choose(batch_text, **kwargs):
        async with session_scope() as other:
            await ConversationService(other).add_message(
                group.id, role="user", text="打开之后才来的消息", attention_state="unseen",
            )
        return await _Chooser()(batch_text, **kwargs)

    async with session_scope() as db:
        result = await GroupAttentionScheduler(db, actor_id=group.actor_id).poll_window(group.id, chooser=choose)
        assert result.read_count == 1
    assert (await _counts(logged_in))[group.id] == 1
    async with session_scope() as db:
        conv = ConversationService(db)
        assert [m.sequence for m in await conv.unseen_messages(group.id, limit=5)] == [2, 3]
        await conv.record_platform_open(group.id, through_sequence=1)
    assert (await _counts(logged_in))[group.id] == 1
    async with session_scope() as db:
        conv = ConversationService(db)
        await conv.clear_messages(group.id)
        await conv.add_message(group.id, role="user", text="清空后新到", attention_state="unseen")
    assert (await _counts(logged_in))[group.id] == 1


async def test_private_qq_view_marks_only_displayed_messages_and_preserves_ticket(logged_in: TestEnv):
    await _setup(logged_in)
    await _say(logged_in, "手边有消息吗", 901)
    async with session_scope() as db:
        window = (await db.scalars(select(Window).where(Window.channel == "onebot"))).one()
    reader = QQBrowse(window, CFG.self_id, logged_in.app.state.onebot_connector,
                      logged_in.app.state.router, EffectiveConfig(revision=1))
    assert "手边有消息吗" in await reader.navigate({"action": "current"})
    assert (await _counts(logged_in))[window.id] == 0
    await _say(logged_in, "刚刚发的", 902)
    assert "刚刚发的" not in await reader.navigate({"action": "up"})
    assert (await _counts(logged_in))[window.id] == 1
    await reader.finish()
    assert (await _counts(logged_in))[window.id] == 1
    async with session_scope() as db:
        seen_at = await db.scalar(select(Message.seen_at).where(Message.text == "手边有消息吗"))
        assert seen_at is not None
    assert await process_due_tickets(logged_in.app, now=utcnow() + timedelta(seconds=5)) == ["done"]
    assert (await _counts(logged_in))[window.id] == 0
    async with session_scope() as db:
        rows = (await db.scalars(select(Message).where(
            Message.window_id == window.id, Message.role == "user",
        ))).all()
        assert [row.handled_as for row in rows] == ["replied", "replied"]
        assert next(row.seen_at for row in rows if row.text == "手边有消息吗") == seen_at


async def test_private_silence_clears_burst_but_only_records_visible_text(logged_in: TestEnv, monkeypatch):
    await _setup(logged_in)
    await _publish(logged_in, await _draft(logged_in, {"dialogue": {"private_may_stay_silent": True}}))
    router = _Router(reply='{"respond":false,"reason":"group_budget_exceeded","length":"brief"}')
    monkeypatch.setattr(logged_in.app.state, "router", router)
    texts = ["第一句", "字" * DECISION_TEXT_LIMIT, "后面还有一句", "最后一句"]
    for i, text in enumerate(texts):
        assert (await _say(logged_in, text, 940 + i))["decision"] == "deferred_attention"
    assert await process_due_tickets(logged_in.app, now=utcnow() + timedelta(seconds=5)) == ["done"]
    (prompt,) = [c["messages"][-1].content for c in router.calls if c["profile"] == "life.action"]
    assert texts[0] in prompt and "字字" in prompt
    assert texts[2] not in prompt and texts[3] not in prompt
    async with session_scope() as db:
        rows = (await db.scalars(select(Message).where(Message.role == "user").order_by(Message.sequence))).all()
        assert [r.seen_at is not None for r in rows] == [True, True, False, False]
        assert (await _counts(logged_in))[rows[0].window_id] == 0


async def test_unavailable_private_generation_cannot_read_a_pending_ticket(logged_in: TestEnv, monkeypatch):
    await _setup(logged_in)
    router = _Router(error=ModelError(ModelErrorKind.unavailable, "模型不可用"))
    monkeypatch.setattr(logged_in.app.state, "router", router)
    for mid, text in [(941, "有空吗"), (942, "约个时间吧")]:
        assert (await _say(logged_in, text, mid))["decision"] == "deferred_attention"
    assert await process_due_tickets(logged_in.app, now=utcnow() + timedelta(seconds=5)) == ["done"]
    assert router.calls
    async with session_scope() as db:
        rows = (await db.scalars(select(Message).where(Message.role == "user"))).all()
        assert len(rows) == 2 and all(r.seen_at is None for r in rows)
        assert (await _counts(logged_in))[rows[0].window_id] == 2


async def test_only_unread_inbound_counts_and_missing_a_message_does_not_read_it(logged_in: TestEnv):
    async with session_scope() as db:
        conv = ConversationService(db)
        platform = await conv.create_window(subject_id=logged_in.subject_id, channel="qqbot")
        web = await conv.create_window(subject_id=logged_in.subject_id)
        await conv.add_message(web.id, role="actor", text="网页回复")
        missed = await conv.add_message(platform.id, role="user", text="没赶上", attention_state="unseen")
        await conv.mark_missed(platform.id, message_ids=[missed.message_id])
        await conv.add_message(platform.id, role="user", text="历史记录")
        await conv.add_message(platform.id, role="user", text="看完再回", attention_state="seen",
                               handled_as="deferred")
        await conv.add_message(platform.id, role="system", text="系统提示", attention_state="unseen")
        for field in ("retracted_at", "memory_hidden_at", "recovery_record_only"):
            item = await conv.add_message(platform.id, role="user", text=field, attention_state="unseen")
            setattr(await db.get(Message, item.message_id), field, True if field == "recovery_record_only" else utcnow())

    counts = await _counts(logged_in)
    assert (counts[platform.id], counts[web.id]) == (1, 1)
    read = await logged_in.client.post(f"/v1/sessions/{web.id}/read", json={"sequence": 999})
    assert read.json() == {"session_id": web.id, "last_read_sequence": 1, "unread_count": 0}
    counts = await _counts(logged_in)
    assert (counts[platform.id], counts[web.id]) == (1, 0)
    async with session_scope() as db:
        assert await ConversationService(db).mark_seen(platform.id, message_ids=[missed.message_id]) == 1
    assert (await _counts(logged_in))[platform.id] == 0
