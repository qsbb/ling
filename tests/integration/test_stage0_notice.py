"""从已发回复与记事本回读，到原会话收到一条通知。"""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.intent.service import IntentService
from ling.domains.persona.service import PersonaService
from ling.infra.db import dispose_engine, init_engine, session_scope
from ling.infra.models import ActivityRow, Message, Window
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_desktop_tasks import NOTE, PATH, _claim, _report
from tests.integration.test_desktop_tasks import linked as linked
from tests.integration.test_independent_activity import _base
from tests.integration.test_independent_onebot import _qq
from tests.integration.test_onebot_loop import QQ_USER

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize(
    "case",
    [
        "promised",
        "no_promise",
        "late_recognition",
        "other_activity",
        "unconfirmed",
        "failed",
        "recalled",
        "rerouted",
        "unoffered",
    ],
)
async def test_completion_notifies_only_a_confirmed_promise(linked, logged_in, monkeypatch, case):
    transport, window = await _base(logged_in, monkeypatch)
    owner, companion = linked
    # 准备会话时的分段回复可能跨过桌面心跳期限。授权前让在线设备正常轮询一次。
    assert await _claim(companion) is None
    now = datetime.now(UTC)
    assert (
        await owner.put(
            f"{PATH}/autonomy",
            json={
                "request_id": str(uuid4()),
                "start_at": (now - timedelta(seconds=1)).isoformat(),
                "end_at": (now + timedelta(minutes=3)).isoformat(),
                "text": NOTE,
            },
        )
    ).status_code == 200
    async with session_scope() as s:
        svc = IntentService(s, actor_id=logged_in.settings.actor_id)
        intents = []
        for key, goal in (
            ("writing", "整理铅笔草稿"),
            ("reading", "查颜料"),
            ("private", "私人诊疗记录"),
        ):
            intent = await svc.propose(
                kind="act",
                goal=goal,
                source_kind="event",
                source_ref=key,
                visibility="actor_private" if key == "private" else "subject_private",
                window_id=None if key == "private" else window,
                subject_id=None if key == "private" else logged_in.subject_id,
            )
            intents.append(intent.intent_id)
    await worker.handle_intent_tick({})
    async with session_scope() as s:
        aids = [
            await s.scalar(select(ActivityRow.id).where(ActivityRow.intent_id == i))
            for i in intents
        ]
    statement = (
        "写完铅笔草稿就告诉你。"
        if case not in {"no_promise", "other_activity"}
        else ("查完颜料后告诉你。" if case == "other_activity" else "这支铅笔我也喜欢。")
    )
    receipt_text = "铅笔草稿写好了。"
    picks = []

    async def model(config, *, profile, messages, **opts):
        packet = str(messages[-1].content)
        try:
            inputs = json.loads(packet)
        except ValueError:
            inputs = {}
        if isinstance(inputs, dict) and "已送达的发言" in inputs:
            picks.append(inputs)
            assert set(inputs) == {"已送达的发言", "活动"}
            assert inputs["已送达的发言"] == statement
            assert {r["id"] for r in inputs["活动"]} == set(aids[:2])
            assert "私人诊疗记录" not in str(inputs)
            reply = json.dumps(
                {
                    "activity_ids": []
                    if case == "no_promise"
                    else [aids[2 if case == "unoffered" else int(case == "other_activity")]]
                }
            )
        elif isinstance(inputs, dict) and "上一步真实结果" in inputs:
            reply = '{"action":"write"}'
        elif "输出 draft" in messages[0].content:
            assert completed
            reply = "draft"
        elif packet.startswith("场景：") and "是否问句：" in packet:
            reply = '{"respond":true,"length":"normal","reason":"想接话"}'
        else:
            reply = receipt_text if completed else statement
        yield ModelChunk(delta=reply), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=reply)

    completed = False
    monkeypatch.setattr(logged_in.app.state.router, "stream", model)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", logged_in.app.state.router)
    monkeypatch.setattr(worker, "refresh_memory_router_if_stale", AsyncMock())
    await worker.handle_activity_intent_step({"activity_id": aids[0], "step": 0})
    if case in {"unconfirmed", "failed"}:
        transport.result = "timeout" if case == "unconfirmed" else "failure"
    reply = await _qq(logged_in, 613004, "你写完告诉我好吗？")
    assert reply["delivered"] is (case not in {"unconfirmed", "failed"}), reply
    transport.result = "success"
    if reply["delivered"]:
        async with session_scope() as s:
            m = await s.scalar(
                select(Message).where(Message.turn_id == reply["turn_id"], Message.role == "actor")
            )
            assert m.text == statement and m.delivery_confirmed_at is not None
    if case != "late_recognition":
        with monkeypatch.context() as scoped:
            read = AsyncMock(return_value=None)
            scoped.setattr(PersonaService, "get_or_none", read)
            await worker.drain_outbox(only_topic="activity.notice.recognize")
            read.assert_not_awaited()
    before = len(transport.sent)

    async def speech():
        await worker.handle_intent_tick({})
        await worker.handle_proactive_draft({})
        await worker.handle_proactive_dispatch({})

    await speech()
    assert len(transport.sent) == before
    task = await _claim(companion)
    assert task
    for step in ("opened", "written"):
        assert await _report(companion, task, step)
    assert await _report(companion, task, "verified", readback=NOTE)
    completed = True
    assert not await _report(companion, task, "verified", readback=NOTE)
    await worker.drain_outbox(only_topic="activity.notice.recognize")
    if case in {"recalled", "rerouted"}:
        await worker.handle_intent_tick({})
        await worker.handle_proactive_draft({})
        async with session_scope() as s:
            if case == "recalled":
                source = await s.get(Message, m.id)
                source.recalled_at = datetime.now(UTC)
            else:
                target = await s.get(Window, window)
                target.connector_window_ref = (
                    target.connector_window_ref.rsplit(":", 1)[0] + ":998877"
                )
    await speech()
    await dispose_engine()
    init_engine(logged_in.settings)
    await speech()
    expected = int(case in {"promised", "late_recognition"})
    sent = transport.sent[before:]
    assert len(sent) == expected, (case, sent)
    if sent:
        assert (
            sent[0]["action"] == "send_private_msg" and str(sent[0]["body"]["user_id"]) == QQ_USER
        )
        assert receipt_text in str(sent[0]["body"])
    assert len(picks) == int(case not in {"unconfirmed", "failed"})
