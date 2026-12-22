"""两项独立检索在同一会话收到完成回执，只有承诺对应的那项通知。"""

import json
from unittest.mock import AsyncMock

from sqlalchemy import select

from ling import worker
from ling.domains.intent.service import IntentService
from ling.domains.knowledge.service import KnowledgeService
from ling.infra.db import dispose_engine, init_engine, session_scope
from ling.infra.models import ActivityRow, Message, OutboxEvent
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_independent_activity import _base
from tests.integration.test_independent_onebot import _qq
from tests.integration.test_onebot_loop import QQ_USER


async def test_two_completions_one_prior_promise_one_receiver(logged_in, monkeypatch):
    receiver, window = await _base(logged_in, monkeypatch)
    titles = ["检索橙色植物", "检索青色植物"]
    actor, person = logged_in.settings.actor_id, logged_in.subject_id
    async with session_scope() as db:
        ids = []
        for n, title in enumerate(titles):
            await KnowledgeService(db).add(
                topic=title,
                claim="本地索引实存样本。",
                visibility="public",
                source_url="https://example.org/plant",
            )
            item = await IntentService(db, actor_id=actor).propose(
                kind="act",
                goal=title,
                source_kind="event",
                source_ref=f"field-{n}",
                window_id=window,
                subject_id=person,
            )
            ids.append(item.intent_id)
    await worker.handle_intent_tick({})
    async with session_scope() as db:
        aids = [
            await db.scalar(select(ActivityRow.id).where(ActivityRow.intent_id == i)) for i in ids
        ]
    statement = "青色植物那项我查好会告诉你。"
    notice = "青色植物已经查完了。"
    after = False
    recognitions = 0

    async def model(config, *, messages, **_):
        nonlocal recognitions
        packet = str(messages[-1].content)
        try:
            observation = json.loads(packet)
        except ValueError:
            observation = {}
        if isinstance(observation, dict) and "已送达的发言" in observation:
            recognitions += 1
            chosen = [aids[1]] if observation["已送达的发言"] == statement else []
            answer = json.dumps({"activity_ids": chosen})
        elif isinstance(observation, dict) and "上一步真实结果" in observation:
            upstream = observation["上一步真实结果"]
            if upstream is None:
                answer = json.dumps(
                    {"action": "search", "query": observation["目的"]}, ensure_ascii=False
                )
            else:
                assert upstream["items"] and upstream["items"][0]["excerpt"] == "本地索引实存样本。"
                answer = '{"action":"finish"}'
        elif "输出 draft" in messages[0].content:
            assert after
            answer = "draft"
        elif packet.startswith("场景：") and "是否问句：" in packet:
            answer = '{"respond":true,"length":"normal","reason":"我愿意答应。"}'
        else:
            answer = notice if after else statement
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=answer)

    monkeypatch.setattr(logged_in.app.state.router, "stream", model)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", logged_in.app.state.router)
    monkeypatch.setattr(worker, "refresh_memory_router_if_stale", AsyncMock())
    reply = await _qq(logged_in, 623004, "青色植物那项麻烦查好告诉我。")
    assert reply["delivered"] is True
    async with session_scope() as db:
        m = await db.scalar(
            select(Message).where(Message.turn_id == reply["turn_id"], Message.role == "actor")
        )
        assert m.text == statement and m.delivery_confirmed_at
    await worker.drain_outbox(only_topic="activity.notice.recognize")
    async with session_scope() as db:
        job = await db.scalar(
            select(OutboxEvent).where(OutboxEvent.topic == "activity.notice.recognize")
        )
        if job:
            payload = job.payload
    if job:
        await worker.handle_activity_notice(payload)
        assert recognitions == 1

    before = len(receiver.sent)
    after = True
    for idx, aid in enumerate(aids):
        for revision in (0, 1, 1):
            await worker.handle_activity_intent_step({"activity_id": aid, "step": revision})
        async with session_scope() as db:
            row = await db.get(ActivityRow, aid)
            assert row.state == "completed" and row.completion_evidence
        await worker.handle_intent_tick({})
        await worker.handle_proactive_draft({})
        await worker.handle_proactive_dispatch({})
        assert len(receiver.sent) - before == idx, (idx, receiver.sent[before:])
        await dispose_engine()
        init_engine(logged_in.settings)
        await worker.handle_intent_tick({})
        await worker.handle_proactive_draft({})
        await worker.handle_proactive_dispatch({})
        assert len(receiver.sent) - before == idx
    sent = receiver.sent[-1]
    assert sent["action"] == "send_private_msg" and str(sent["body"]["user_id"]) == QQ_USER
    assert notice in str(sent["body"])
