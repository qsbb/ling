"""Private conversation, console access and permission for side effects are independent."""

import json
from dataclasses import replace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.infra.models import User, WorkAttempt, WorkRow
from ling.kernel.work import calls, children, delivery
from tests.integration import test_tools_turn_wiring as wiring
from tests.integration.conftest import WEB_ORIGIN
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.integration.test_work import Model, advance, command, configure, get
from tests.integration.test_work_bound_approval import offer
from tests.integration.test_work_chat_terms import call, open_window, spec, turn
from tests.integration.test_work_http import peer as peer
from tests.integration.test_work_http import propose
from tests.integration.test_work_terms import messages
from tests.unit.test_agent_runners import install


@pytest.fixture
async def member(logged_in):
    owner = logged_in
    async with session_scope() as db:
        person = await IdentityService(db).create_user(
            username="visitor", password="visitor-password", display_name="杜女士"
        )
    async with AsyncClient(
        transport=ASGITransport(app=owner.app), base_url=WEB_ORIGIN, headers={"Origin": WEB_ORIGIN}
    ) as client:
        auth = await client.post(
            "/v1/auth/login", json={"username": "visitor", "password": "visitor-password"}
        )
        assert auth.status_code == 200
        who = (await client.get("/v1/auth/me")).json()["user"]
        assert (
            who["role"] == "member" and who["subject_id"] == person.subject_id != owner.subject_id
        )
        yield replace(owner, client=client, subject_id=who["subject_id"])


async def alter(owner, condition):
    async def set_user(**fields):
        async with session_scope() as db:
            user = (await db.scalars(select(User).where(User.subject_id == owner.subject_id))).one()
            for key, value in fields.items():
                setattr(user, key, value)

    if condition in {"off", "back"}:
        await set_user(disabled=True)
        if condition == "back":
            await set_user(disabled=False)
    elif condition == "member":
        await set_user(role="member")
    elif condition == "reset":
        await set_user(must_change_password=True)
    elif condition == "logout":
        owner.client.cookies.clear()
    else:
        assert condition == "ok"


@pytest.mark.parametrize("party", ["owner", "member"])
@pytest.mark.parametrize("mode", ["none", "notify", "deliver"])
async def test_chat_only_promises_what_its_own_authorizer_can_decide(
    logged_in, member, endpoint, party, mode
):
    owner = logged_in
    await wiring._bind_model(owner, enabled=True, kind="local")
    person = owner if party == "owner" else member
    window = await open_window(person)
    endpoint.tool_name = "work_manage"
    endpoint.script = [call(0, "start", delivery=mode), ({"content": "我先看看。"}, "stop")]
    text = (
        "写一段给石桥的信，约定" + {"none": "只保留", "notify": "提醒我", "deliver": "发给我"}[mode]
    )
    response = await person.client.post(
        f"/v1/sessions/{window}/turns", json={"client_turn_id": "only-mine", "text": text}
    )
    assert response.status_code == 200, response.text
    assert wiring._reply_text(await wiring.read_sse(response)) == "我先看看。"
    assert len(endpoint.requests) == 2
    offered = spec(endpoint)
    raw = next(
        json.loads(item["content"])
        for item in endpoint.requests[-1]["messages"]
        if item["role"] == "tool"
    )
    async with session_scope() as db:
        rows = (await db.scalars(select(WorkRow))).all()
    allowed = party == "owner" or mode == "none"
    assert len(rows) == int(allowed)
    choices = offered["parameters"]["properties"]["delivery"]["enum"]
    assert choices == (["none", "notify", "deliver"] if party == "owner" else ["none"])
    if party == "member":
        assert "无法授权" in offered["description"] and "协商" in offered["description"]
    if allowed:
        data = json.loads(raw["data"])
        assert data["id"] == rows[0].id and rows[0].subject_id == person.subject_id
        assert data["delivery"] == ("permission" if mode != "none" else "none")
        assert rows[0].objective == text
    else:
        assert "未登记" in raw["data"] and "授权" in raw["data"]
    assert not await delivery.dispatch(owner.settings)


@pytest.mark.parametrize("party", ["owner", "member"])
async def test_another_login_never_becomes_the_persons_approver(
    logged_in, member, monkeypatch, endpoint, party
):
    owner = logged_in
    await wiring._bind_model(owner, enabled=True, kind="local")
    worker = install(monkeypatch, "codex", "completed")
    monkeypatch.setenv("LING_WORK_RUNNERS", json.dumps({"codex": worker.model_dump(mode="json")}))
    await configure(owner, internal=True, runners=["codex"])
    person = owner if party == "owner" else member
    win = await open_window(person)
    text = "私密草稿的灯塔路标"
    (first,) = await turn(person, endpoint, win, text, call(0, "start"))
    wid = json.loads(first["data"])["id"]
    assert (await member.client.get("/v1/work")).status_code == 403
    assert (await member.client.get(f"/v1/work/{wid}")).status_code == 403
    items = await owner.client.get("/v1/work")
    assert items.status_code == 200
    assert ([x["id"] for x in items.json()] == [wid]) == (party == "owner")
    if party == "member":
        assert items.json() == []
        await get(owner, wid, code=404)
    m = Model({"action": "write", "text": "青灯"})
    assert await advance(owner.settings, m)
    async with session_scope() as db:
        w = await db.get_one(WorkRow, wid)
        ref = w.progress["latest"]
    assert m.inputs[0]["目标"] == text
    assert m.inputs[0]["可用助手"] == (["internal", "codex"] if party == "owner" else ["internal"])
    assert ("外部助手能力" in m.inputs[0]) == (party == "owner")
    assert await advance(
        owner.settings, Model({"action": "submit", "ref": ref, "note": "已核对青灯"})
    )
    async with session_scope() as db:
        assert (await db.get_one(WorkRow, wid)).state == "completed"
    assert not await delivery.dispatch(owner.settings)
    assert "青灯" not in await messages(win)
    if party == "member":
        await get(owner, wid, f"/artifacts/{ref}", code=404)
        await get(owner, wid, "/events", code=404)


@pytest.mark.parametrize("change", ["ok", "logout", "off", "back", "member", "reset"])
@pytest.mark.parametrize("effect", ["child", "http"])
async def test_pending_approval_needs_the_same_active_authority(
    logged_in, monkeypatch, peer, change, effect
):
    e = logged_in
    if effect == "child":
        wid, aid, _, _, runs = await offer(e, monkeypatch)
        await command(e, wid, "approve", target=aid)
    else:
        wid, _, _, _, aid = await propose(e, peer, "http")
        runs = peer.accepted
        await command(e, wid, "approve_tool", target=aid)
    assert not runs
    await alter(e, change)
    live = change in {"ok", "logout"}
    if effect == "child":
        claimed = await children.advance(e.settings, Model())
    else:
        assert await calls.dispatch(e.settings)
    assert len(runs) == int(live)
    if effect == "child":
        assert claimed == live
    async with session_scope() as db:
        a = await db.get_one(WorkAttempt, aid)
        assert (a.state in {"returned", "succeeded"}) == live
    assert not await calls.dispatch(e.settings)
    assert not await children.advance(e.settings, Model())
