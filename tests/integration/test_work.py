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
        self.rules = []

    async def stream(self, config, *, messages, **kwargs):
        self.inputs.append(json.loads(messages[-1].content))
        self.rules.append(messages[0].content)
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


async def test_slow_draft_keeps_the_claim_until_the_model_can_finish(logged_in):
    env = logged_in
    wid = (await post(env, dict(objective="听雨")))["id"]
    now = utcnow()

    async def slow():
        nonlocal now
        now += timedelta(seconds=100)
        assert not await advance(env.settings, Model(), clock=lambda: now)
        return dict(action="write", text="雨停了")

    assert await advance(env.settings, Model(slow), clock=lambda: now)
    state = await get(env, wid)
    assert (await get(env, wid, f"/artifacts/{state['latest']}"))["body"] == "雨停了"
    assert [e["kind"] for e in await get(env, wid, "/events")].count("artifact") == 1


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


async def test_graph_requires_verified_outputs_and_retains_independent_branches(logged_in):
    env = logged_in
    wid = (await post(env, dict(objective="汇总来源")))["id"]
    nodes = [
        {"name": "a", "task": "核对"},
        {"name": "b", "task": "备选", "required": False},
        {"name": "c", "task": "成稿", "any_of": ["a", "b"], "optional": ["b"]},
    ]
    model = Model(dict(action="plan", steps=nodes), dict(action="write", step="c", text="跳过证据"))
    for _ in range(2):
        assert await advance(env.settings, model)
    state = await get(env, wid)
    assert not state["latest"]
    await command(env, wid, "resume")
    model = Model(
        dict(action="write", step="a", text="核对单"),
        dict(action="plan", steps=[nodes[0], {**nodes[1], "task": "重查"}, nodes[2]]),
        dict(action="write", step="c", text="正文"),
    )
    for _ in range(3):
        assert await advance(env.settings, model)
    assert set(model.inputs[-1]["已核验步骤"]) == {"a"}
    state = await get(env, wid)
    assert (await get(env, wid, "/artifacts/" + str(state["latest"])))["body"] == "正文"
    bad = Model(dict(action="plan", steps=[{"name": "a", "task": "循环", "requires": ["a"]}]))
    await advance(env.settings, bad)
    assert (await get(env, wid))["plan"][2]["name"] == "c"


async def test_knowledge_revision_and_conditional_wake(logged_in):
    from ling.domains.goals.service import GoalsService
    from ling.infra.models import GoalRow, KnowledgeItem
    from tests.integration.test_tools_turn_wiring import _add_knowledge

    env = logged_in
    key = await _add_knowledge("蓝色站牌")
    async with session_scope() as db:
        g = await GoalsService(db, actor_id=env.settings.actor_id).create_goal(title="练习写作")
    wid = (await post(env, dict(objective="站牌", goal_id=g.goal_id)))["id"]
    m = Model(
        dict(action="search", text="orchidcatalog"),
        dict(action="write", text="旧资料"),
        dict(action="wait", condition="goal_changed"),
    )
    for _ in range(3):
        assert await advance(env.settings, m)
    assert "蓝色站牌" in str(m.inputs[1]["上一步观察"])
    assert not await advance(env.settings, m)
    ref = (await get(env, wid))["latest"]
    async with session_scope() as db:
        (await db.get(KnowledgeItem, key)).claim = "红色站牌"
        (await db.get(GoalRow, g.goal_id)).note = "改成诗"
    await get(env, wid, "/artifacts/" + str(ref), 404)
    another = Model(dict(action="search", text="orchidcatalog"), dict(action="ask", text="继续吗"))
    for _ in range(2):
        assert await advance(env.settings, another)
    assert "改成诗" in str(another.inputs[0]) and "旧资料" not in str(another.inputs)
    assert "红色站牌" in str(another.inputs[1]) and "蓝色站牌" not in str(another.inputs)
    item = await get(env, wid)
    await post(
        env,
        dict(action="answer", text="可以", target="other", expected=item["version"]),
        path=f"/{wid}/commands",
        code=409,
    )
    await command(env, wid, "answer", target=item["question_id"], text="可以")
    assert (await get(env, wid))["state"] == "ready"


async def test_recurrence_reconsiders_once_and_expires(logged_in):
    env = logged_in
    now = utcnow()
    wid = (
        await post(
            env,
            dict(
                objective="周刊",
                due=now.isoformat(),
                interval_days=7,
                deadline=(now + timedelta(days=10)).isoformat(),
            ),
        )
    )["id"]
    await advance(env.settings, Model(dict(action="write", text="本周")))
    await advance(
        env.settings, Model(dict(action="submit", ref=(await get(env, wid))["latest"], note="核对"))
    )
    assert not await advance(env.settings, Model())
    assert (await get(env, wid))["revision"] == 2
    assert not await advance(env.settings, Model(), clock=lambda: now + timedelta(days=11))
    assert (await get(env, wid))["state"] == "expired"


async def configure(env, **options):
    r = await env.client.get("/v1/agent-runners")
    rev = r.json()["revision"]
    updated = await env.client.put(
        "/v1/agent-runners",
        params={"expected": rev},
        headers={"origin": "http://testserver"},
        json=options,
    )
    assert updated.status_code == 200, updated.text


async def test_internal_siblings_and_review(logged_in):
    from ling.kernel.work import children

    env = logged_in
    await configure(env, internal=True)
    wid = (await post(env, dict(objective="不能发给助手的全局目标", material="未授权原稿")))["id"]
    await advance(env.settings, Model(dict(action="write", text="许可摘录")))
    ref = (await get(env, wid))["latest"]
    parent = Model(
        dict(action="delegate", runner="internal", text="核对", ref=ref),
        dict(action="delegate", runner="internal", text="盲审"),
        dict(action="wait", condition="children"),
    )
    for _ in range(3):
        await advance(env.settings, parent)
    assert (await get(env, wid))["state"] == "children"
    assert "delegate" in parent.inputs[0]["动作"] and "delegate" in parent.rules[0]
    assert "dismiss" not in parent.rules[0] and "dismiss" in parent.rules[1]
    entered = asyncio.Event()
    both = asyncio.Event()

    async def barrier():
        if entered.is_set():
            both.set()
        entered.set()
        await asyncio.wait_for(both.wait(), 4)
        return {"action": "read"}

    agent = Model(barrier, barrier)
    await asyncio.gather(
        children.advance(env.settings, agent), children.advance(env.settings, agent)
    )
    assert len(agent.inputs) == 2
    agent.script.extend(
        [{"action": "ask", "text": "需要标题吗"}, {"action": "send", "text": "越权"}]
    )
    for _ in range(2):
        await children.advance(env.settings, agent)
    assert "未授权原稿" not in str(agent.inputs) and "全局目标" not in str(agent.inputs)
    assert [x["observation"] for x in agent.inputs[2:]] == ["许可摘录", ""]
    detail = await get(env, wid)
    first, second = [a for a in detail["attempts"] if a["runner"] == "internal"]
    assert first["state"] == "question" and second["state"] == "failed"
    aid = first["id"]
    await advance(env.settings, Model(dict(action="reply", target=aid, text="不要标题")))
    answer = Model({"action": "return", "text": "摘录已核对"})
    await children.advance(env.settings, answer)
    assert answer.inputs[-1]["answer"] == "不要标题"
    verify = Model(dict(action="review", target=aid, accept=True, note="与保存稿逐字核对"))
    await advance(env.settings, verify)
    assert "摘录已核对" in str(verify.inputs[0]["委派"])
    assert (await get(env, wid))["state"] == "ready"
    assert any(
        x["id"] == aid and x["state"] == "accepted" for x in (await get(env, wid))["attempts"]
    )


async def test_single_shared_budget_and_agent_off(logged_in):
    from ling.kernel.work import children

    env = logged_in
    await configure(env, internal=True, budget=3)
    wid = (await post(env, dict(objective="分工")))["id"]
    for text in ("校对", "检查"):
        await advance(env.settings, Model(dict(action="delegate", runner="internal", text=text)))
    m = Model({"action": "return", "text": "报告"})
    await asyncio.gather(children.advance(env.settings, m), children.advance(env.settings, m))
    await children.advance(env.settings, m)
    state = await get(env, wid)
    assert state["spent"] == 3 and len(m.inputs) == 1
    assert sorted(a["state"] for a in state["attempts"] if a["runner"] == "internal") == [
        "budget",
        "returned",
    ]
    await configure(env, internal=False)
    await command(env, wid, "extend")
    off = Model(dict(action="delegate", runner="internal", text="不可用"))
    await advance(env.settings, off)
    assert "delegate" not in off.inputs[0]["动作"]
    assert "delegate" not in off.rules[0] and "write" in off.rules[0]
    assert not await children.advance(env.settings, off)


@pytest.mark.parametrize("withdraw", [True, False])
async def test_bound_external_ticket(logged_in, monkeypatch, withdraw):
    from ling.kernel.work import children
    from tests.unit.test_agent_runners import install

    install(monkeypatch, "codex", "completed")
    env = logged_in
    await configure(env, runners=["codex"])
    wid = (await post(env, dict(objective="sample", material="未授权原文")))["id"]
    await advance(env.settings, Model(dict(action="write", text="摘录")))
    ref = (await get(env, wid))["latest"]
    await advance(
        env.settings, Model(dict(action="delegate", runner="codex", ref=ref, text="sample"))
    )
    item = await get(env, wid)
    child = next(a for a in item["attempts"] if a["runner"] == "codex")
    assert child["proposal"]["input"] == "摘录" and "未授权原文" not in str(child)
    assert not await children.advance(env.settings, Model())
    await command(env, wid, "approve", target=child["id"])
    if withdraw:
        await command(env, wid, "withdraw")
    assert await children.advance(env.settings, Model()) is not withdraw
    latest = await get(env, wid)
    outcome = next(a for a in latest["attempts"] if a["runner"] == "codex")
    assert outcome["state"] == ("cancelled" if withdraw else "returned")
    assert latest["state"] == "ready"
    if not withdraw:
        assert outcome["receipt"]["report"] == "report"
        assert outcome["receipt"]["native"] == "completed"
        await command(env, wid, "withdraw")
    m = Model(dict(action="write", text="独立完成"))
    await advance(env.settings, m)
    assert "report" not in str(m.inputs) and "codex" not in m.inputs[0]["可用助手"]
