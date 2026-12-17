"""Binding one of the owner's private conversations does not grant permission to send."""

import json

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import ActorAccount, SessionPolicyRow, Window, WorkRow, utcnow
from ling.kernel.work import calls, delivery
from tests.integration import test_tools_turn_wiring as wiring
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.integration.test_work import command, get, post
from tests.integration.test_work_branches import decide
from tests.integration.test_work_chat_terms import call, open_window, spec, turn
from tests.integration.test_work_http import peer as peer
from tests.integration.test_work_http import propose
from tests.integration.test_work_terms import messages, submit


async def windows(e):
    response = await e.client.get("/v1/work-windows")
    assert response.status_code == 200
    assert "no-store" in response.headers["cache-control"]
    return {v["window_id"]: v for v in response.json()}


@pytest.mark.parametrize("case", ["archived", "other", "group", "instance", "sealed", "inactive"])
async def test_list_and_registration_require_the_same_private_audience(logged_in, case):
    e = logged_in
    theirs, mine = await open_window(e), await open_window(e)
    async with session_scope() as db:
        (await db.get(Window, mine)).title = "日记:group:手记"
        window = await db.get(Window, theirs)
        window.title = "看起来是私聊"
        if case == "archived":
            window.archived = True
        elif case == "other":
            window.subject_id = "other-subject"
        elif case == "group":
            window.visibility = "group"
        elif case == "instance":
            window.actor_id = "another-actor"
        elif case == "sealed":
            await db.merge(SessionPolicyRow(subject_id=e.subject_id, mode="sealed"))
        elif case == "inactive":
            window.channel = "onebot"
            window.origin_status = "unknown"
            window.contact_unavailable_reason = "friend_deleted"

    offered = await windows(e)
    assert theirs not in offered
    assert "看起来是私聊" not in str(offered)
    await post(e, dict(objective="不应登记", window_id=theirs), code=409)
    if case == "sealed":
        assert not offered
        await post(e, dict(objective="已关闭", window_id=mine), key="sealed", code=409)
    else:
        assert offered[mine] == dict(window_id=mine, title="日记:group:手记", channel="web")
        wid = (await post(e, dict(objective="只保存", window_id=mine), key="mine"))["id"]
        assert (await get(e, wid))["audience"] == offered[mine]
        async with session_scope() as db:
            (await db.get(Window, mine)).archived = True
        assert mine not in await windows(e)
        await get(e, wid, code=404)
        await post(e, dict(objective="不可再次登记", window_id=mine), key="gone", code=409)
    async with session_scope() as db:
        rows = list(await db.scalars(select(WorkRow.objective)))
        assert rows == ([] if case == "sealed" else ["只保存"])


@pytest.mark.parametrize("send", [False, True])
async def test_private_tools_and_delivery_have_independent_permissions(logged_in, peer, send):
    e = logged_in
    wid, win, _, args, job = await propose(e, peer, "http")
    item = await get(e, wid)
    assert item["audience"] == (await windows(e))[win]
    assert item["delivery"]["mode"] == "none" and not peer.accepted
    await command(e, wid, "approve_tool", target=job)
    await calls.dispatch(e.settings)
    assert peer.accepted == [{"schema_version": "v1", **args}]
    await decide(e, "write", text="独立核对海棠路站")
    await submit(e, wid)
    assert not await delivery.dispatch(e.settings)
    assert not await messages(win)
    assert (await get(e, wid))["state"] == "completed"
    if send:
        await command(e, wid, "change_delivery", delivery="deliver")
        assert not await delivery.dispatch(e.settings)
        assert not await messages(win)
        await command(e, wid, "allow_delivery", text="deliver")
        assert await delivery.dispatch(e.settings)
        assert await messages(win) == ["独立核对海棠路站"]
    assert not await delivery.dispatch(e.settings)
    assert len(await messages(win)) == int(send)
    assert len(peer.accepted) == 1


async def test_private_link_supplies_progress_only_to_the_original_window(logged_in, endpoint):
    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    mine, other = await open_window(e), await open_window(e)
    linked = (await post(e, dict(objective="潮汐草稿", window_id=mine)))["id"]
    private = (await post(e, dict(objective="不关联的草稿"), key="unlinked"))["id"]
    assert (await get(e, private))["audience"] is None
    await decide(e, "write", text="去往堤岸")
    await turn(e, endpoint, mine, "刚才那篇进度如何", call(1, "status", id=linked))
    description = spec(endpoint)["description"]
    assert linked in description and "潮汐草稿" in description and private not in description
    endpoint.requests.clear()
    await turn(e, endpoint, other, "有在写什么吗", call(1, "find", query="草稿"))
    actual = json.dumps(endpoint.requests, ensure_ascii=False)
    assert linked not in actual and private not in actual and "潮汐草稿" not in actual
    assert "work_manage" in actual


@pytest.mark.parametrize("change", ["unavailable", "revoked", "recovery"])
async def test_platform_window_must_still_be_bound_and_reachable(logged_in, endpoint, change):
    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    wiring._install(e, wiring.FakeOneBot())
    await wiring._bind(e)
    assert (await wiring._post(e, wiring._event_body())).status_code == 200
    async with session_scope() as db:
        source = await db.scalar(select(Window).where(Window.channel == "onebot"))
        win = source.id
        source.display_name_override = "海边的私聊"
    assert (await windows(e))[win] == dict(window_id=win, title="海边的私聊", channel="onebot")
    async with session_scope() as db:
        source = await db.get(Window, win)
        if change == "unavailable":
            source.contact_unavailable_reason = "friend_deleted"
        elif change == "revoked":
            account = await db.scalar(
                select(ActorAccount).where(ActorAccount.subject_id == e.subject_id)
            )
            account.revoked_at = utcnow()
        else:
            source.visibility = "admin_only"
            source.subject_id = "qrecwin:" + source.id
            source.recovery_owner_subject_id = e.subject_id
            source.connector_window_ref = "recovery/demo/100200300"
            assert source.onebot_receive_only
    assert win not in await windows(e)
    await post(e, dict(objective="旧窗口", window_id=win), code=409)
