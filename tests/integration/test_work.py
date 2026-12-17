"""Cross a real authenticated boundary, DB transactions and model stream, without paid services."""

import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import SelfExperienceRow, WorkEvent, WorkRow, utcnow
from ling.kernel.work.runtime import advance
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_tools_turn_wiring import endpoint as endpoint


class Model:
    def __init__(self, *script):
        self.script = list(script)
        self.inputs = []

    async def stream(self, config, *, messages, **kwargs):
        self.inputs.append(json.loads(messages[-1].content))
        reply = self.script.pop(0)
        if callable(reply):
            reply = await reply()
        yield ModelChunk(delta=json.dumps(reply, ensure_ascii=False)), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome()


async def post(env, body, *, path="", key="first", code=None):
    res = await env.client.post(
        "/v1/work" + path,
        json=body,
        headers={"Origin": "http://testserver", "Idempotency-Key": key},
    )
    assert res.status_code == (code or (200 if path else 202)), res.text
    return res.json()


async def get(env, wid, suffix="", code=200):
    r = await env.client.get("/v1/work/" + wid + suffix)
    assert r.status_code == code, r.text
    return r.json()


async def command(env, wid, action, **fields):
    state = await get(env, wid)
    return await post(
        env,
        dict(action=action, expected=state["version"], **fields),
        path=f"/{wid}/commands",
        key=action + str(state["version"]),
    )


async def test_resume_uses_actual_draft_and_separate_experiences(logged_in):
    env = logged_in
    body = {"objective": "夜班电车", "requirements": "写作并核对车站名"}
    wid = (await post(env, body))["id"]
    assert (await post(env, body))["id"] == wid
    await post(env, dict(objective="换参数"), code=409)
    first = Model(dict(action="write", text="旧站夜雨", note="核对站名"))
    assert await advance(env.settings, first)
    status = await get(env, wid)
    ref = status["latest"]
    assert (await get(env, wid, f"/artifacts/{ref}"))["body"] == "旧站夜雨"
    tomorrow = utcnow() + timedelta(days=1)
    await command(env, wid, "reschedule", due=tomorrow.isoformat())
    next_model = Model(
        dict(action="check", ref=ref, text="旧站"),
        dict(action="submit", ref=ref, note="站名已核对"),
    )
    assert not await advance(env.settings, next_model)
    for _ in range(2):
        assert await advance(env.settings, next_model, clock=lambda: tomorrow)
    assert next_model.inputs[0]["已读回的最新稿"]["body"] == "旧站夜雨"
    assert next_model.inputs[1]["上一步观察"]["match"] is True
    detail = await get(env, wid)
    assert detail["state"] == "completed" and detail["delivery"]["state"] == "none"
    events = await get(env, wid, "/events")
    ids = [e["activity"] for e in events if e["activity"]]
    assert len(ids) == len(set(ids)) == 2
    async with session_scope() as db:
        assert (
            len(
                (
                    await db.scalars(
                        select(SelfExperienceRow).where(
                            SelfExperienceRow.dedupe_key.in_(["activity:" + i for i in ids])
                        )
                    )
                ).all()
            )
            == 2
        )


async def test_claim_exclusive_late_observation_and_forget(logged_in):
    env = logged_in
    wid = (await post(env, dict(objective="保留经历")))["id"]
    started = asyncio.Event()
    unlock = asyncio.Event()

    async def late():
        started.set()
        await unlock.wait()
        return dict(action="write", text="迟到")

    m = Model(dict(action="write", text="如约"), late)
    await advance(env.settings, m)
    task = asyncio.create_task(advance(env.settings, m))
    await asyncio.wait_for(started.wait(), 5)
    try:
        assert not await advance(env.settings, m)
        state = await post(
            env, dict(action="cancel", expected=0), key="stop", path=f"/{wid}/commands"
        )
    finally:
        unlock.set()
        await task
    assert (await get(env, wid))["state"] == "cancelled"
    assert [e["kind"] for e in await get(env, wid, "/events")].count("artifact") == 1
    ref = state["latest"]
    assert (await get(env, wid, f"/artifacts/{ref}"))["body"] == "如约"
    await command(env, wid, "forget")
    await get(env, wid, f"/artifacts/{ref}", 404)
    async with session_scope() as db:
        assert (await db.get(WorkRow, wid)).objective == ""
        assert not await db.scalar(select(WorkEvent).where(WorkEvent.work_id == wid))


async def test_no_progress_and_promised_work_cannot_silently_vanish(logged_in):
    env = logged_in
    wid = (await post(env, dict(objective="交稿")))["id"]
    m = Model(*[dict(action="write", text="没变")] * 3, dict(action="stop", note="还缺资料"))
    for _ in range(3):
        await advance(env.settings, m)
    assert (await get(env, wid))["state"] == "review"
    assert not await advance(env.settings, m)
    await command(env, wid, "resume")
    await advance(env.settings, m)
    assert (await get(env, wid))["state"] == "negotiation"


@pytest.mark.parametrize("platform", [False, True])
async def test_private_tool_hands_off_once(logged_in, endpoint, platform):
    from tests.integration import test_tools_turn_wiring as wiring

    env = logged_in
    await wiring._bind_model(env, enabled=True, kind="local")
    endpoint.tool_name = "work_manage"
    endpoint.arguments = {"action": "start"}
    text = "替我慢慢写一份车站故事"
    if platform:
        connector = wiring.FakeOneBot()
        wiring._install(env, connector)
        await wiring._bind(env)
        response = await wiring._post(env, wiring._event_body(message=text, raw_message=text))
        assert response.status_code == 200
    else:
        await wiring._web_turn(env, text=text)
    assert any(x["function"]["name"] == "work_manage" for x in endpoint.requests[0]["tools"])
    async with session_scope() as db:
        w = (await db.scalars(select(WorkRow))).one()
        assert w.objective == text and w.source["kind"] == "chat"
    assert await advance(env.settings, Model(dict(action="write", text="第一站")))
    async with session_scope() as db:
        assert (await db.get(WorkRow, w.id)).progress["latest"]


async def test_life_initiative_or_rest(logged_in, monkeypatch):
    from ling.kernel.independent_activity import consider
    from tests.integration.test_solitude import _start

    env = logged_in
    now = utcnow()
    first = await _start(env, now)
    await consider(env.settings, Model(dict(action="rest")), now=now, **first)
    assert (await env.client.get("/v1/work")).json() == []
    later = now + timedelta(days=1)
    second = await _start(env, later)
    await consider(env.settings, Model(dict(action="work", goal="夜班电车")), now=later, **second)
    (item,) = (await env.client.get("/v1/work")).json()
    assert item["source"] == "life"
    model = Model(dict(action="write", text="列车入站"), dict(action="stop"))
    for _ in range(2):
        assert await advance(env.settings, model, clock=lambda: later)
    assert (await get(env, item["id"]))["state"] == "cancelled"


@pytest.mark.parametrize("mode", ["none", "notify", "deliver"])
async def test_receipt_gate(logged_in, mode):
    from ling.infra.models import Message
    from ling.kernel.work.delivery import dispatch

    env = logged_in
    win = (await env.client.post("/v1/sessions", json={"title": "原会话"})).json()["session_id"]
    wid = (await post(env, {"objective": "雨中", "delivery": mode, "window_id": win}))["id"]
    m = Model(dict(action="write", text="原稿"))
    await advance(env.settings, m)
    ref = (await get(env, wid))["latest"]
    await advance(env.settings, Model(dict(action="submit", ref=ref, note="读回完成")))
    assert (await get(env, wid))["state"] == ("delivering" if mode == "deliver" else "completed")
    assert await dispatch(env.settings) == (mode != "none")
    assert not await dispatch(env.settings)
    after = await get(env, wid)
    assert after["state"] == "completed" and after["delivery"]["state"] == (
        "none" if mode == "none" else "delivered"
    )
    async with session_scope() as db:
        texts = list(
            await db.scalars(
                select(Message.text).where(Message.window_id == win, Message.role == "actor")
            )
        )
    assert texts == {"none": [], "notify": ["已完成「雨中」"], "deliver": ["原稿"]}[mode]


async def test_unknown_effect_is_inspected_not_resent(logged_in):
    from ling.infra.models import WorkAttempt
    from ling.kernel.work.delivery import dispatch

    env = logged_in
    win = (await env.client.post("/v1/sessions", json={"title": "原会话"})).json()["session_id"]
    wid = (await post(env, {"objective": "雨中", "delivery": "deliver", "window_id": win}))["id"]
    await advance(env.settings, Model(dict(action="write", text="原稿")))
    await advance(
        env.settings, Model(dict(action="submit", ref=(await get(env, wid))["latest"], note="核对"))
    )
    async with session_scope() as db:
        w = await db.get(WorkRow, wid)
        a = await db.get(WorkAttempt, w.delivery["attempt"])
        w.delivery = {**w.delivery, "state": "sending"}
        a.state = "active"
    assert await dispatch(env.settings)
    assert not await dispatch(env.settings)
    state = await get(env, wid)
    assert state["state"] == "receipt" and state["delivery"]["state"] == "unknown"
    await command(env, wid, "reconcile")
    assert await dispatch(env.settings)
    assert (await get(env, wid))["delivery"]["state"] == "unknown"


async def test_platform_receipt(logged_in, endpoint, monkeypatch):
    from ling.domains.consent.service import ConsentService
    from ling.kernel.work import delivery
    from tests.integration import test_tools_turn_wiring as wiring

    env = logged_in
    await wiring._bind_model(env, enabled=True, kind="local")
    peer = wiring.FakeOneBot()
    connector = wiring._install(env, peer)
    await wiring._bind(env)
    await wiring._post(env, wiring._event_body())
    async with session_scope() as db:
        from ling.infra.models import Window

        win = await db.scalar(select(Window.id).where(Window.channel == "onebot"))
        await ConsentService(db).grant(subject_id=env.subject_id, scope="proactive_contact")

    async def connect(*args, **kwargs):
        return connector

    monkeypatch.setattr(delivery, "load_window_connector", connect)
    wid = (await post(env, {"objective": "雨中", "delivery": "deliver", "window_id": win}))["id"]
    await advance(env.settings, Model(dict(action="write", text="末班车")))
    await advance(
        env.settings, Model(dict(action="submit", ref=(await get(env, wid))["latest"], note="核对"))
    )
    baseline = len(peer.sent)
    assert await delivery.dispatch(env.settings)
    assert not await delivery.dispatch(env.settings)
    state = await get(env, wid)
    assert len(peer.sent) == baseline + 1 and "末班车" in str(peer.sent[-1])
    assert state["delivery"]["operation"] and state["delivery"]["state"] in {"sent", "delivered"}
    assert (state["state"] == "completed") == (state["delivery"]["state"] == "delivered")
