"""真入站和票据循环时序。用受控模型区分旧稿、新稿及已确认的段。"""
import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.attention.tickets import claim_due
from ling.infra.db import session_scope
from ling.infra.models import AttentionTicketRow, Message, OutboxEvent, utcnow
from ling.kernel.attention_tickets_runtime import process_due_tickets
from ling.kernel.autonomy import CHOICE_PROMPT
from ling.kernel.bridge import WindowSendGate
from ling.kernel.self_recall import RECALL_PROMPT
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.conftest import TestEnv
from tests.integration.test_attention_tickets import _rows, _say, _sends, _setup


@pytest.mark.parametrize("when", ["generating", "after_receipt", "withdrawn"])
async def test_followup_during_private_reply(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, when: str,
) -> None:
    env = logged_in
    fake = await _setup(env)
    first, second = "周六去看展览吧", "改成周日，周六我有课"
    acknowledged, stale, fresh = "好啊", "周六见。", "那就周日见。"
    waiting, proceed = asyncio.Event(), asyncio.Event()
    after_receipt = when == "after_receipt"
    prompts: list[str] = []
    calls: list[tuple[str, str]] = []
    original = env.app.state.router.stream

    async def stream(config, *, profile, messages, **kwargs):
        if profile not in {"life.action", "dialogue.fast"}:
            async for chunk in original(config, profile=profile, messages=messages, **kwargs):
                yield chunk
            return
        system = messages[0].content or ""
        if system.startswith("有人直接找你"):
            assert profile == "life.action" and "直接提醒" in messages[-1].content
            answer = '{"action":"look","index":1}'
        elif system == RECALL_PROMPT:
            calls.append(("recall", profile))
            answer = '{"action":"continue"}'
        elif CHOICE_PROMPT in system:
            calls.append(("choice", profile))
            answer = json.dumps({"respond": True, "reason": "接着聊", "length": "brief"})
        else:
            calls.append(("reply", profile))
            prompt = str([m.content for m in messages])
            prompts.append(prompt)
            if len(prompts) == 1 and not after_receipt:
                waiting.set()
                await asyncio.wait_for(proceed.wait(), 20)
            answer = fresh if second in prompt else (acknowledged + "\n" if after_receipt else "") + stale
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=answer, finish_reason="stop")

    async def pace(self, *, first: bool, typing_seconds: float = 0) -> float:
        if not first and after_receipt:
            waiting.set()
            await asyncio.wait_for(proceed.wait(), 20)
        return 0.0

    monkeypatch.setattr(env.app.state.router, "stream", stream)
    monkeypatch.setattr(WindowSendGate, "pace", pace)

    async def flush():
        return await process_due_tickets(env.app, now=utcnow() + timedelta(seconds=5))

    assert (await _say(env, first, 77111))["accepted"]
    job = asyncio.create_task(flush())
    try:
        await asyncio.wait_for(waiting.wait(), 15)
        assert len(_sends(fake)) == int(after_receipt)
        added = await asyncio.wait_for(_say(env, second, 77112), 5)
        assert added["accepted"] and added["decision"] == "deferred_attention"
        assert (await _say(env, second, 77112)).get("duplicate") is True
        rows = await _rows([first, second])
        assert [row.text for row in rows] == [first, second]
        if when == "withdrawn":
            async with session_scope() as session:
                recalled = await session.get(Message, rows[-1].id)
                recalled.retracted_at, recalled.retracted_after_seen = utcnow(), False
        # 模拟另一 worker 到期认领，随后回滚，避免把误抢到的票据当成丢失。
        async with session_scope() as session:
            parallel = await claim_due(session, now=utcnow() + timedelta(seconds=10))
            await session.rollback()
    finally:
        proceed.set()
        await job

    await flush()
    assert await flush() == []
    # 决策异常会退回规则，故在模型调用之外核对实际职责。
    assert [(step, profile) for step, profile in calls if step != "recall"] == [
        ("choice", "life.action"), ("reply", "dialogue.fast"),
    ] * len(prompts)
    assert all(profile == "life.action" for step, profile in calls if step == "recall")
    sent = [str(call["body"]["message"]) for call in _sends(fake)]
    if when == "withdrawn":
        assert len(prompts) == 1 and len(sent) == 1 and stale in sent[0]
        assert second not in prompts[0]
        return
    assert len(prompts) == 2 and first in prompts[0] and second not in prompts[0]
    assert second in prompts[-1] and first in prompts[-1]
    assert len(sent) == 1 + int(after_receipt) and fresh in sent[-1]
    if after_receipt:
        assert acknowledged in sent[0] and acknowledged in prompts[-1]
    assert stale not in str(sent) and stale not in prompts[-1]
    assert parallel == []
    rows = await _rows([first, second])
    assert len(rows) == 2 and all(r.attention_state == "seen" and r.handled_as == "replied" for r in rows)
    async with session_scope() as session:
        replies = (await session.scalars(select(Message).where(
            Message.role == "actor", Message.window_id == rows[0].window_id, Message.text != "",
        ).order_by(Message.sequence))).all()
        assert [r.text for r in replies] == ([acknowledged] if after_receipt else []) + [fresh]
        assert all(r.delivery_confirmed_at for r in replies)
        extracts = (await session.scalars(select(OutboxEvent.payload).where(
            OutboxEvent.topic == "memory.extract",
        ))).all()
        assert len(extracts) == len(replies) and stale not in str(extracts)
        assert not await session.scalar(select(AttentionTicketRow.id).where(
            AttentionTicketRow.state.in_(["pending", "claimed"]),
        ))

    extracted: list[str] = []

    async def capture(*, actor_text: str, **kwargs):
        extracted.append(actor_text)
        return []

    monkeypatch.setattr(worker, "_extract_candidates", capture)
    for payload in extracts:
        await worker.handle_memory_extract(payload)
    assert sorted(extracted) == sorted(r.text for r in replies)
