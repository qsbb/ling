"""Replay idle and continuous private conversations through the OneBot entry."""

import re
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import Message, Window
from ling.kernel.bridge import WindowSendGate
from tests.integration.conftest import TestEnv
from tests.integration.test_onebot_loop import (
    FakeOneBot,
    _bind,
    _event_body,
    _install,
    _post,
    _prompt_for,
    _simulate_send_intervals,
)

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("opener", ["今天出门要带伞吗", "？"])
async def test_private_idle_gap_preserves_the_window_but_starts_from_current_topic(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, opener: str,
) -> None:
    async def no_delay(self, *, first, typing_seconds=0):
        return None

    monkeypatch.setattr(WindowSendGate, "pace", no_delay)
    _install(logged_in, FakeOneBot())
    await _bind(logged_in)

    async def prompt(message_id: int, text: str) -> dict:
        return await _prompt_for((await _post(
            logged_in, _event_body(message_id=message_id, message=text),
        )).json())

    yesterday = "昨天的紫铜天线维修计划"
    await prompt(840, yesterday)
    async with session_scope() as session:
        window_id = await session.scalar(select(Window.id).where(Window.channel == "onebot"))
        assert window_id
        for message in (await session.scalars(
            select(Message).where(Message.window_id == window_id),
        )).all():
            message.created_at -= timedelta(days=1)

    fresh = await prompt(841, opener)
    assert fresh["context"]["history_messages"] == 0
    assert fresh["context"]["history_boundary"] == "idle_gap"
    assert all(yesterday not in item["content"] for item in fresh["messages"])
    followup = await prompt(842, "？")
    history = [item["content"] for item in followup["messages"] if item["lane"] == "history"]
    assert len(history) == 2 and opener in history[0]
    assert all(yesterday not in item for item in history)

    referenced = await prompt(843, "[CQ:reply,id=840] 这个呢？")
    quote, = [item for item in referenced["messages"] if item["lane"] == "quote"]
    assert yesterday in quote["content"]
    explicit = await prompt(844, "接着说昨天那个天线计划")
    assert any(
        yesterday in item["content"] for item in explicit["messages"] if item["lane"] == "history"
    )
    async with session_scope() as session:
        assert list(await session.scalars(select(Window.id).where(Window.channel == "onebot"))) == [window_id]
        assert await session.scalar(select(Message.id).where(Message.window_id == window_id, Message.text == yesterday))


async def test_recent_history_cuts_at_gap_inside_a_continuing_conversation(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_delay(self, *, first, typing_seconds=0):
        return None

    monkeypatch.setattr(WindowSendGate, "pace", no_delay)
    _install(logged_in, FakeOneBot())
    await _bind(logged_in)

    older_topic = "早餐的栗子吐司"
    earlier_current = "现在在聊天台上适合看的星星"
    later_current = "刚才说晚点去天台"
    for number, line in enumerate((older_topic, earlier_current, later_current), start=850):
        await _prompt_for((await _post(
            logged_in, _event_body(message_id=number, message=line),
        )).json())
    async with session_scope() as session:
        now = datetime.now(UTC)
        for line, minutes_ago in ((older_topic, 400), (earlier_current, 160), (later_current, 80)):
            turn_id = await session.scalar(select(Message.turn_id).where(Message.text == line))
            assert turn_id
            for message in (await session.scalars(select(Message).where(Message.turn_id == turn_id))).all():
                message.created_at = now - timedelta(minutes=minutes_ago)

    current = await _prompt_for((await _post(
        logged_in, _event_body(message_id=853, message="那里可以看到哪颗星？"),
    )).json())
    history = [item["content"] for item in current["messages"] if item["lane"] == "history"]
    assert current["context"]["history_boundary"] == "idle_gap"
    assert any(earlier_current in line for line in history)
    assert any(later_current in line for line in history)
    assert all(older_topic not in line for line in history)


@pytest.mark.parametrize(("query", "confirmed", "wanted"), [
    ("风铃前奏这个想法之前在哪里聊过、具体说过什么？要是记不清就照实说。", True, True),
    ("上回在哪儿提过这首曲子？", True, True),
    ("我们之前聊过什么？", False, False),
    ("请把“我们之前聊过什么？”译成英文。", True, False),
    ("不用回查之前我们聊过的事。", True, False),
    ("今天去哪里聊音乐？", True, False),
])
async def test_past_speech_only_uses_available_history_after_a_gap(logged_in, monkeypatch, query, confirmed, wanted):
    _simulate_send_intervals(monkeypatch)
    _install(logged_in, FakeOneBot())
    await _bind(logged_in)

    async def send(number, text):
        return await _prompt_for((await _post(
            logged_in, _event_body(message_id=number, message=text, raw_message=text),
        )).json())

    marker = "我想录屋檐下的风铃，写一小段三拍子的前奏。"
    await send(860, "你打算录点什么？")
    async with session_scope() as db:
        window = await db.scalar(select(Window.id).where(Window.channel == "onebot"))
        previous = (await db.scalars(select(Message).where(Message.window_id == window))).all()
        [reply] = [row for row in previous if row.role == "actor"]
        assert reply.delivery_confirmed_at
        reply.text = marker
        if not confirmed:
            reply.delivery_confirmed_at = None
        for row in previous:
            row.created_at -= timedelta(days=2)
    result = await send(861, query)
    speakers = [m["role"] for m in result["messages"] if marker in m["content"]]
    assert speakers == (["assistant"] if wanted else [])
    if wanted:
        assert result["context"]["history_scope"] == "earlier"
        [line] = [m["content"] for m in result["messages"] if marker in m["content"]]
        assert re.search(r"本次私聊中你发过的话，记录于 \d{4}-\d{2}-\d{2} 周[一二三四五六日] \d\d:\d\d", line)
        if "具体说过什么" in query:
            # The archival search starts from the other speaker. Its miss does
            # not invalidate this independently confirmed message.
            assert result["context"]["experience_recall"] == "no_match"
            assert any("按对方的陈述检索" in m["content"] and "直接可见的发言" in m["content"]
                       for m in result["messages"])
        assert any(m["lane"] == "history" and m["role"] == "user" and "你打算录点什么" in m["content"]
                   for m in result["messages"])
