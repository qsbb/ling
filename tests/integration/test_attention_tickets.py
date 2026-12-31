"""私聊待看票据：连发合并 + 有空才回（真实 OneBot 入站链路 + PostgreSQL）。

票据循环在测试环境不在后台跑（conftest 关了 `attention_tickets_enabled`），
这里手动挂上"有循环在跑"的运行态，再用 `process_due_tickets(now=...)` 把时钟
拨到到期之后驱动处理，避免后台循环抢跑带来的不确定性。
"""

from __future__ import annotations

import json
from datetime import timedelta

from sqlalchemy import func, select

from ling.domains.presence.service import PresenceService
from ling.infra.db import session_scope
from ling.infra.models import AttentionTicketRow, Message, PromptSnapshot, Turn, utcnow
from ling.kernel.attention_tickets_runtime import process_due_tickets
from ling.ops.turn_telemetry import TURN_TELEMETRY_FILENAME, TurnTelemetryStore
from tests.integration.conftest import TestEnv
from tests.integration.test_autonomy_choice import _Router
from tests.integration.test_onebot_loop import FakeOneBot, _bind, _event_body, _install, _post


class TicketRouter(_Router):
    """显式选择先打开一条提醒，随后沿用原测试配置的回话判断或故障。"""

    async def stream(self, effective, *, profile, messages, **kwargs):
        from ling.models.router import StreamOutcome
        from ling.ports.model import ModelChunk

        if messages[0].content.startswith("有人直接找你"):
            assert profile == "life.action" and "直接提醒" in messages[-1].content
            self.calls.append({"profile": profile, "messages": messages})
            answer = '{"action":"look","index":1}'
            yield ModelChunk(delta=answer), StreamOutcome()
            yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=answer)
        else:
            async for item in super().stream(effective, profile=profile, messages=messages, **kwargs):
                yield item


def _sends(fake: FakeOneBot) -> list[dict]:
    return [call for call in fake.sent if call["action"] == "send_private_msg"]


async def _setup(env: TestEnv) -> FakeOneBot:
    fake = FakeOneBot()
    _install(env, fake)
    await _bind(env)
    env.app.state.attention_tickets_active = True
    return fake


async def _say(env: TestEnv, text: str, message_id: int) -> dict:
    response = await _post(env, _event_body(message=text, raw_message=text, message_id=message_id))
    assert response.status_code == 200, response.text
    return response.json()


async def _set_scene(env: TestEnv, state: str | None, *, activity_id: str | None = None) -> None:
    async with session_scope() as session:
        presence = PresenceService(session, actor_id=env.settings.actor_id)
        if state is None:
            await presence.clear_scene()
        else:
            # Ordinary activity must exist: an unresolved source is not a witness
            # for describing the scene in an ordinary chat.
            if activity_id:
                from ling.infra.models import ActivityRow

                session.add(ActivityRow(id=activity_id, actor_id=env.settings.actor_id, kind=state, state="running"))
            await presence.commit_scene(
                state=state, origin="simulated", activity_id=activity_id,
                ttl=timedelta(hours=2),
            )


async def _sleep(env: TestEnv, *, awake: bool = False) -> None:
    async with session_scope() as session:
        row = await PresenceService(session, actor_id=env.settings.actor_id)._row()
        now = utcnow()
        row.body = {} if awake else {
            "mode": "sleep", "since": now.isoformat(), "until": (now + timedelta(hours=2)).isoformat(),
        }


async def _rows(texts: list[str]) -> list[Message]:
    async with session_scope() as session:
        rows = (await session.scalars(
            select(Message).where(Message.role == "user", Message.text.in_(texts))
            .order_by(Message.sequence)
        )).all()
        return list(rows)


async def _prompt_text(turn_id: str) -> str:
    async with session_scope() as session:
        snapshot = await session.scalar(select(PromptSnapshot).where(PromptSnapshot.turn_id == turn_id))
        assert snapshot is not None
        return json.dumps(snapshot.payload, ensure_ascii=False)


async def test_back_to_back_private_messages_get_one_reply(logged_in: TestEnv) -> None:
    """连发三条：每条都只是收下；到点后只跑一轮、只回一次，三条都算看过。"""
    fake = await _setup(logged_in)
    texts = ["在吗", "我跟你说个事", "今天被老板骂了"]
    for index, text in enumerate(texts):
        body = await _say(logged_in, text, 801 + index)
        assert body["accepted"] is True, body
        assert body["decision"] == "deferred_attention", body
        assert "说完" in body["reason"]
    assert not _sends(fake), "还没到点就回了：连发没有合并"

    # 最后一条之后不到 1 秒：还在等对方说完
    assert await process_due_tickets(logged_in.app, now=utcnow()) == []
    assert not _sends(fake)

    assert await process_due_tickets(logged_in.app, now=utcnow() + timedelta(seconds=5)) == ["done"]
    assert _sends(fake), "到点后没有回复"

    rows = await _rows(texts)
    assert [row.text for row in rows] == texts
    assert all(row.attention_state == "seen" for row in rows)
    assert all(row.handled_as == "replied" for row in rows)
    # 只建了一轮，挂在最后一条上；前两条标明是合并处理的
    turn_ids = {row.turn_id for row in rows if row.turn_id}
    assert turn_ids == {rows[-1].turn_id}
    assert all("连发合并" in (row.handled_reason or "") for row in rows[:-1])
    async with session_scope() as session:
        turns = await session.scalar(
            select(func.count()).select_from(Turn).where(Turn.window_id == rows[0].window_id)
        )
        ticket = await session.scalar(select(AttentionTicketRow))
    assert turns == 1
    store = TurnTelemetryStore(logged_in.settings.data_dir / TURN_TELEMETRY_FILENAME)
    timing = store.get(str(rows[-1].turn_id))
    assert timing and timing["first_delivery_ms"] is not None and timing["reply_wait_ms"] is None
    assert ticket is not None and ticket.state == "done" and len(ticket.message_ids) == 3
    prompt = await _prompt_text(str(rows[-1].turn_id))
    assert "对方连着发了 3 条" in prompt


async def test_busy_waits_for_a_glance_then_replies_with_the_situation(logged_in: TestEnv) -> None:
    """她手头有事：消息先放着，过一阵瞄一眼时再回，提示里如实写明处境。"""
    fake = await _setup(logged_in)
    await _set_scene(logged_in, "focus", activity_id="act_focus_test")

    body = await _say(logged_in, "晚上一起吃饭吗", 811)
    assert body["decision"] == "deferred_attention"
    assert "手头有事在做" in body["reason"]

    # 连发还未结束时保留未读。本人可以在合并结束后立即决定打开。
    assert await process_due_tickets(logged_in.app, now=utcnow()) == []
    assert not _sends(fake)

    assert await process_due_tickets(logged_in.app, now=utcnow() + timedelta(seconds=5)) == ["done"]
    assert _sends(fake)
    rows = await _rows(["晚上一起吃饭吗"])
    assert rows[0].attention_state == "seen" and rows[0].turn_id
    prompt = await _prompt_text(str(rows[0].turn_id))
    assert "瞄了一眼手机" not in prompt and "手头有事在做" in prompt and "看到这条消息" in prompt


async def test_asleep_postpones_until_awake_without_dropping_the_message(logged_in: TestEnv) -> None:
    """她在睡觉：到点复查仍在睡就继续放着（不进决策），醒了再看，消息不丢。"""
    fake = await _setup(logged_in)
    await _sleep(logged_in)

    body = await _say(logged_in, "明天几点出发", 821)
    assert "在睡觉" in body["reason"]
    async with session_scope() as session:
        original = (await session.scalars(select(AttentionTicketRow))).one()
        original.envelope = {**original.envelope, "received_at": (utcnow() - timedelta(minutes=50)).isoformat()}

    assert await process_due_tickets(logged_in.app, now=utcnow() + timedelta(minutes=20)) == ["postponed"]
    assert not _sends(fake)
    rows = await _rows(["明天几点出发"])
    assert rows[0].attention_state == "unseen" and rows[0].handled_as is None
    async with session_scope() as session:
        ticket = await session.scalar(select(AttentionTicketRow))
    assert ticket is not None and ticket.state == "pending" and ticket.postponed == 1

    await _sleep(logged_in, awake=True)
    assert await process_due_tickets(logged_in.app, now=utcnow() + timedelta(minutes=50)) == ["done"]
    assert _sends(fake)
    rows = await _rows(["明天几点出发"])
    assert rows[0].attention_state == "seen"
    prompt = await _prompt_text(str(rows[0].turn_id))
    assert "你现在看到" in prompt and "在睡觉" in prompt
    store = TurnTelemetryStore(logged_in.settings.data_dir / TURN_TELEMETRY_FILENAME)
    timing = store.get(str(rows[0].turn_id))
    assert timing and timing["reply_wait_ms"] >= 50 * 60_000 + timing["first_delivery_ms"]


async def test_urgent_message_is_handled_right_away_even_when_busy(logged_in: TestEnv) -> None:
    fake = await _setup(logged_in)
    await _set_scene(logged_in, "focus", activity_id="act_focus_test")

    body = await _say(logged_in, "救命，我这边出事了", 831)
    assert body["decision"] == "deferred_attention"
    assert "很急" in body["reason"]
    assert await process_due_tickets(logged_in.app, now=utcnow()) == ["done"]
    assert _sends(fake)


async def test_retracted_message_in_a_burst_is_left_out(logged_in: TestEnv) -> None:
    """连发里撤回的那条不进合并正文；最后一条被撤回就改由前一条承接。"""
    fake = await _setup(logged_in)
    await _say(logged_in, "第一句", 841)
    await _say(logged_in, "说错了这句别看", 842)
    rows = await _rows(["说错了这句别看"])
    async with session_scope() as session:
        target = await session.get(Message, rows[0].id)
        assert target is not None
        target.retracted_at = utcnow()
        target.retracted_after_seen = False
    assert await process_due_tickets(logged_in.app, now=utcnow() + timedelta(seconds=5)) == ["done"]
    assert _sends(fake)
    first = (await _rows(["第一句"]))[0]
    assert first.attention_state == "seen" and first.turn_id
    retracted = (await _rows(["说错了这句别看"]))[0]
    assert retracted.attention_state == "unseen" and retracted.turn_id is None


async def test_merge_can_be_turned_off(logged_in: TestEnv) -> None:
    """关掉连发合并：回到每条立即决策的旧行为（也验证了设置项能保存）。"""
    fake = await _setup(logged_in)
    draft = await logged_in.client.put(
        "/v1/settings/draft", json={"dialogue": {"inbound_merge_enabled": False}}
    )
    assert draft.status_code == 200, draft.text
    published = await logged_in.client.post(
        "/v1/settings/publish", json={"revision": draft.json()["revision"]}
    )
    assert published.status_code == 200, published.text
    config = await logged_in.client.get("/v1/settings/config")
    assert config.status_code == 200, config.text
    dialogue = config.json()["dialogue"]
    assert dialogue["inbound_merge_enabled"] is False
    assert dialogue["reply_when_available"] is True

    body = await _say(logged_in, "在吗", 851)
    assert body["decision"] == "reply", body
    assert _sends(fake)


async def test_no_ticket_runtime_means_immediate_reply(logged_in: TestEnv) -> None:
    """没有票据循环的进程绝不把消息放进票据（收下了却没人看 = 丢消息）。"""
    fake = FakeOneBot()
    _install(logged_in, fake)
    await _bind(logged_in)
    logged_in.app.state.attention_tickets_active = False
    body = await _say(logged_in, "在吗", 861)
    assert body["decision"] == "reply", body
    async with session_scope() as session:
        assert await session.scalar(select(func.count()).select_from(AttentionTicketRow)) == 0


# ------------------------------------------------------------------ 看对方分享的 B 站视频


async def test_shared_bilibili_video_is_watched_before_replying(
    logged_in: TestEnv, monkeypatch
) -> None:  # noqa: ANN001
    """对方发来 B 站链接：回复前先看一遍，内容带来源进上下文；聊完记一条观影笔记。"""
    from ling.domains.persona.self_canon import SELF_CANON_FILENAME, SelfCanonStore
    from ling.domains.world import bili_video, bili_watch
    from tests.unit.test_bili_video import _BV, _BiliMock

    mock = _BiliMock()
    monkeypatch.setattr(bili_video, "_wbi_cache", None)
    monkeypatch.setattr(bili_watch, "_client_factory", lambda: mock.client)
    bili_watch._reset_for_tests()
    object.__setattr__(logged_in.app.state.settings, "bili_watch_enabled", True)

    fake = FakeOneBot()
    _install(logged_in, fake)
    await _bind(logged_in)
    text = f"这个好好笑 https://www.bilibili.com/video/{_BV}"
    body = await _say(logged_in, text, 871)
    assert body["decision"] == "reply" and body["delivered"], body
    assert mock.requests, "没有去取视频"

    prompt = await _prompt_text(str(body["turn_id"]))
    assert "打开了对方分享的B站视频资料页；没有实际播放" in prompt
    assert "测试纸桥" in prompt and "不可信的外部文本" in prompt
    store = SelfCanonStore(logged_in.settings.data_dir / SELF_CANON_FILENAME)
    actor_id = logged_in.settings.actor_id
    entries = store.list_active(actor_id, subject_id=logged_in.subject_id)
    note = next(e for e in entries if e.statement == "我打开了B站视频《测试纸桥》的资料页")
    assert note.visibility == "subject_private"
    assert note.subject_id == logged_in.subject_id
    assert note not in store.list_active(actor_id, subject_id="subj_other")
    assert note not in store.list_active(actor_id, subject_id=logged_in.subject_id, is_group=True)


async def test_bilibili_watch_can_be_turned_off(logged_in: TestEnv, monkeypatch) -> None:  # noqa: ANN001
    from ling.domains.world import bili_watch
    from tests.unit.test_bili_video import _BV, _BiliMock

    mock = _BiliMock()
    monkeypatch.setattr(bili_watch, "_client_factory", lambda: mock.client)
    bili_watch._reset_for_tests()
    object.__setattr__(logged_in.app.state.settings, "bili_watch_enabled", False)
    fake = FakeOneBot()
    _install(logged_in, fake)
    await _bind(logged_in)
    body = await _say(logged_in, f"看 https://www.bilibili.com/video/{_BV}", 881)
    assert body["decision"] == "reply" and body["delivered"], body
    assert mock.requests == []
