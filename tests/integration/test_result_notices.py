"""The actual original conversation, outgoing promise, final edition and recipient must all agree."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.persona.service import PersonaService
from ling.domains.proactive.binding import target_fingerprint
from ling.domains.result_notices import TOPIC, work_contact
from ling.infra.db import session_scope
from ling.infra.models import Message, OutboxEvent, Window, WorkAttempt, WorkEvent, WorkRow
from ling.kernel.work import delivery
from tests.integration import test_tools_turn_wiring as wiring
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.integration.test_work import Model, advance, command, get
from tests.integration.test_work_chat_terms import call, open_window
from tests.integration.test_work_terms import messages, submit

pytestmark = pytest.mark.w0_web
FINAL = "紫藤花下摆着两盒水彩笔。"
PROMISE = "我会在写完后告诉你，定稿也会一起发来。"


@pytest.mark.parametrize(
    "case", ["paired", "late", "withdrawn", "revoked", "ambiguous", "wrong_target", "asleep"]
)
async def test_one_delivery_can_prove_two_obligations(logged_in, endpoint, monkeypatch, case):
    env = logged_in
    await wiring._bind_model(env, enabled=True, kind="local")
    win = await open_window(env)
    endpoint.tool_name = "work_manage"
    promise = "我想一想。" if case == "ambiguous" else PROMISE
    endpoint.script = [call(0, "start", delivery="deliver"), ({"content": promise}, "stop")]
    result = await env.client.post(
        f"/v1/sessions/{win}/turns",
        json={"client_turn_id": "witness", "text": "写一段画室见闻，写完告诉我并发来"},
    )
    assert wiring._reply_text(await wiring.read_sse(result)) == promise
    async with session_scope() as db:
        w = (await db.scalars(select(WorkRow))).one()
        wid = w.id
        data = (
            await db.scalars(select(OutboxEvent.payload).where(OutboxEvent.topic == TOPIC))
        ).one()
    recognizer = Model(dict(promised=case != "ambiguous"))
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", recognizer)
    if case == "paired":
        # An invalid promise decision must stay retryable, not silently resolve to "no".
        with monkeypatch.context() as scoped:
            scoped.setattr(worker, "_MEMORY_ROUTER", Model(dict(promised="false")))
            with pytest.raises(RuntimeError, match="委托承诺识别"):
                await worker.handle_work_notice(data)
    if case == "wrong_target":
        data = {**data, "target": "not-the-same-window"}
    if case != "late":
        with monkeypatch.context() as scoped:
            read = AsyncMock(return_value=None)
            scoped.setattr(PersonaService, "get_or_none", read)
            await worker.handle_work_notice(data)
            read.assert_not_awaited()
    if case == "withdrawn":
        async with session_scope() as db:
            msg = await db.get(Message, data["message"])
            msg.recalled_at = msg.created_at
    assert not await delivery.dispatch(env.settings)
    await command(env, wid, "allow_delivery", text="deliver")
    assert await advance(env.settings, Model(dict(action="write", text=FINAL)))
    await submit(env, wid)
    if case == "revoked":
        await command(env, wid, "revoke_delivery")
    if case == "asleep":
        from ling.domains.proactive.service import ProactivityService
        from tests.integration.test_body_coordination import DONE, bedtime, start

        await start(env, monkeypatch)
        payload = await bedtime(env)
        sim = Model(dict(action="body", kind="sleep", movement="闭眼", minutes=60), DONE)
        monkeypatch.setattr(worker, "_MEMORY_ROUTER", sim)
        await worker.handle_bedtime(payload)
        async with session_scope() as db:
            w = await db.get(WorkRow, wid)
            gate = await ProactivityService(db, actor_id=w.actor_id).gate(
                subject_id=w.subject_id,
                channel_can_proactive=True,
            )
            assert not gate.allowed and "当前在休息，稍后重新考虑" in gate.reasons
    await delivery.dispatch(env.settings)
    if case == "late":
        await worker.handle_work_notice(data)
    if case == "paired":
        await worker.handle_work_notice(data)
        assert len(recognizer.inputs) == 1
        [facts] = recognizer.inputs
        assert set(facts) == {"已传达的原话", "这项委托"}
        assert facts["已传达的原话"] == PROMISE and facts["这项委托"]
    assert not await delivery.dispatch(env.settings)
    replies = await messages(win)
    assert replies.count(FINAL) == (0 if case == "revoked" else 1)
    async with session_scope() as db:
        w = await db.get(WorkRow, wid)
        events = (await db.scalars(select(WorkEvent).where(WorkEvent.work_id == wid))).all()
        fulfilled = [e for e in events if e.kind == "notice_fulfilled"]
        assert len(fulfilled) == (1 if case in {"paired", "late", "asleep"} else 0)
        if fulfilled:
            a = await db.get(WorkAttempt, w.delivery["attempt"])
            assert a.receipt["message"] == fulfilled[0].data["message"]
            assert a.id == fulfilled[0].data["attempt"]
            assert w.progress["verified"] == fulfilled[0].data["ref"]
            ev = await db.get(WorkEvent, (wid, w.progress["verified"]))
            opportunity = SimpleNamespace(
                source_event_id=f"activity:{ev.activity_id}",
                actor_id=w.actor_id,
                target_window_id=win,
                subject_id=w.subject_id,
                draft_text=FINAL,
                source_target_fingerprint=target_fingerprint(await db.get(Window, win)),
            )
            assert "已按原约定送达" in await work_contact(db, opportunity)
            for key in (
                "draft_text",
                "subject_id",
                "target_window_id",
                "source_target_fingerprint",
            ):
                changed = SimpleNamespace(**{**vars(opportunity), key: "different"})
                assert "已按原约定送达" not in await work_contact(db, changed)
    assert ((await get(env, wid))["delivery"]["state"] == "delivered") == (case != "revoked")
