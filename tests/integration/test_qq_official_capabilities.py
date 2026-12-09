"""User-facing callback -> durable opaque handle -> isolated official API receipt."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from connectors.qqbot.connector import QQBotConnector

from ling.capabilities import qq_official as qq
from tests.integration.conftest import TestEnv
from tests.integration.test_qqbot_loop import APP_ID, CFG, GROUP_OPENID, OPENID, _post

pytestmark = pytest.mark.w0_web


def window(env, ref):
    return SimpleNamespace(
        channel="qqbot",
        trusted_instance_key=("qqbot", "default"),
        actor_id=env.settings.actor_id,
        subject_id=env.subject_id,
        archived=False,
        contact_unavailable=False,
        id="synthetic-window",
        visibility="group_scope" if ":group:" in ref else "subject_private",
        platform_account_ref=APP_ID,
        connector_window_ref=ref,
    )


def bind(env, handler, *scopes):
    from ling.infra.security import SecretBox

    async def transport(request):
        if request.url.path.endswith("/getAppAccessToken"):
            return httpx.Response(200, json={"access_token": "local-only", "expires_in": 7200})
        return handler(request)

    c = QQBotConnector(
        replace(CFG, official_scopes=frozenset(scopes)),
        http=httpx.AsyncClient(transport=httpx.MockTransport(transport)),
    )
    # Direct entry-point calls need the same application-owned key that production
    # injects during signed ingress and role-granted action dispatch.
    c._qq_ref_box = getattr(env.app.state, "secret_box", None) or SecretBox(env.settings)
    env.app.state.qqbot_connector = c
    return c


async def perform(c, w, name, args, oid="test-op"):
    return await qq.execute(
        connector=c,
        window=w,
        receiver=APP_ID,
        capability="qqbot_" + name,
        args=args,
        operation_id=oid,
        subject_id="requester",
    )


async def notify(env, typ, data, native="synthetic-e"):
    body = json.dumps({"op": 0, "t": typ, "id": native, "d": data}).encode()
    resp = await _post(env, body)
    assert resp.status_code == 200
    return resp.json()


async def test_verified_request_qualifications_and_durable_claim(logged_in: TestEnv):
    env = logged_in
    calls = []
    role = ["member"]
    after = [{}]

    def handler(req):
        calls.append((req.method, req.url.path, json.loads(req.content or b"{}")))
        if req.url.path.endswith("/bot_state"):
            return httpx.Response(200, json={"member_role": role[0]})
        return httpx.Response(200, json=after[0])

    c = bind(env, handler, "group_admin")
    ref = f"{CFG.instance_id}:group:{GROUP_OPENID}"
    w = window(env, ref)
    payload = {
        "group_openid": GROUP_OPENID,
        "member_openid": "M1",
        "join_request_id": "private-native-token",
    }
    body = json.dumps({"op": 0, "t": "GROUP_JOIN_REQUEST", "id": "e1", "d": payload}).encode()
    rejected = await _post(
        env, body, headers={"X-Signature-Ed25519": "00" * 64, "X-Signature-Timestamp": "1"}
    )
    assert rejected.status_code in (401, 403)
    assert not (await perform(c, w, "objects", {}))["data"]["items"]
    assert (await notify(env, "GROUP_JOIN_REQUEST", payload))["accepted"]
    assert (await notify(env, "GROUP_JOIN_REQUEST", payload))["accepted"]
    items = (await perform(c, w, "objects", {}))["data"]["items"]
    assert len(items) == 1 and "private-native-token" not in str(items)
    handle = items[0]["ref"]
    params = {"handle": handle, "decision": "approve"}
    assert (await perform(c, w, "group_review", params))["status"] == "denied"
    role[0] = "admin"
    other = window(env, ref + "-other")
    assert (await perform(c, other, "group_review", params))["status"] == "denied"
    another = bind(env, handler, "group_admin")
    result = await perform(another, w, "group_review", params)
    assert result["status"] == "submitted" and result["evidence_type"] == "application_review_ack"
    assert (await perform(c, w, "group_review", params, "new-op"))["status"] == "denied"
    posts = [i for i in calls if i[0] == "POST"]
    assert posts == [
        (
            "POST",
            f"/v2/groups/{GROUP_OPENID}/approval_join_request/M1",
            {"op": "approve", "join_request_id": "private-native-token"},
        )
    ]
    await notify(
        env,
        "GROUP_JOIN_REQUEST",
        {**payload, "auto_approved": {"strategy_id": "automatic"}},
        native="auto",
    )
    assert not (await perform(c, w, "objects", {}))["data"]["items"]


async def test_button_ack_and_timeout_never_complete_underlying_work(logged_in: TestEnv):
    calls = []

    def handler(req):
        calls.append((req.method, req.url.path))
        raise httpx.ReadTimeout("synthetic lost acknowledgement")

    c = bind(logged_in, handler, "interaction")
    w = window(logged_in, f"{CFG.instance_id}:private:{OPENID}")
    data = {
        "scene": "c2c",
        "application_id": APP_ID,
        "user_openid": OPENID,
        "type": 11,
        "id": "callback-1",
        "data": {"resolved": {"button_data": "NOT A COMMAND"}},
    }
    assert not (
        await notify(logged_in, "INTERACTION_CREATE", {**data, "application_id": "foreign"})
    )["accepted"]
    assert (await notify(logged_in, "INTERACTION_CREATE", data))["accepted"]
    items = (await perform(c, w, "objects", {}))["data"]["items"]
    h = next(r["ref"] for r in items if r["kind"] == "interaction")
    assert "NOT A COMMAND" not in str(items)
    assert (await perform(c, w, "button_ack", {"handle": h}))["status"] == "unknown"
    await notify(logged_in, "INTERACTION_CREATE", data)
    assert (await perform(c, w, "button_ack", {"handle": h}, "retry"))["status"] == "denied"
    assert calls == [("PUT", "/interactions/callback-1")]


async def test_signed_push_rejection_is_scoped_and_ordered(logged_in: TestEnv):
    c = bind(logged_in, lambda req: httpx.Response(200, json={"id": "sent-id"}))
    c._config = replace(c.config, supports_proactive=True)
    w = window(logged_in, f"{CFG.instance_id}:private:{OPENID}")
    now = int(datetime.now(UTC).timestamp())
    await notify(logged_in, "C2C_MSG_RECEIVE", {"openid": OPENID, "timestamp": now - 3}, "a")
    assert (await perform(c, w, "push", {"text": "hello"}))["status"] == "succeeded"
    await notify(logged_in, "C2C_MSG_REJECT", {"openid": OPENID, "timestamp": now}, "b")
    await notify(logged_in, "C2C_MSG_RECEIVE", {"openid": OPENID, "timestamp": now - 1}, "c")
    assert (await perform(c, w, "push", {"text": "hello"}))["status"] == "denied"


async def test_scopes_roundtrip_per_instance_via_settings(logged_in: TestEnv):
    from tests.integration.test_connector_instances_api import _create, _read, _save

    key = "LING_QQBOT_OFFICIAL_SCOPES"
    for name in ("guild-a", "guild-b"):
        created = await _create(
            logged_in, scope="qqbot", display_name=name, instance_id=name, enabled=False
        )
        assert created.status_code == 201, created.text
    saved = await _save(
        logged_in,
        scope="qqbot",
        instance_id="guild-a",
        set_values={key: ["guild_channel", "guild_dm"]},
    )
    assert saved.status_code in (200, 202), saved.text
    for name, expected in (("guild-a", ["guild_channel", "guild_dm"]), ("guild-b", None)):
        r = await _read(logged_in, instance_id=name)
        cfg = next(x for x in r.json()["connectors"] if x["id"] == "qqbot")
        assert next(f for f in cfg["fields"] if f["key"] == key)["value"] == expected


async def test_group_page_cursor_bound_and_list_does_not_mint_approval(logged_in: TestEnv):
    hits = []

    def handler(req):
        hits.append((req.url.path, dict(req.url.params)))
        if req.url.path.endswith("/bot_state"):
            return httpx.Response(200, json={"member_role": "admin"})
        if req.url.path.endswith("/members"):
            return httpx.Response(
                200,
                json={
                    "members": [
                        {"member_openid": "M1", "username": "测试成员", "member_role": "member"}
                    ],
                    "next_cursor": "private-page-token",
                },
            )
        if req.url.path.endswith("/members/M1"):
            return httpx.Response(
                200, json={"member_openid": "M1", "member_role": "member", "username": "测试成员"}
            )
        if req.url.path.endswith("/join_request_list"):
            return httpx.Response(
                200,
                json={
                    "list": [
                        {
                            "member_openid": "M1",
                            "join_request_id": "sensitive-flag",
                            "username": "某申请人",
                        }
                    ],
                    "next_cursor": "",
                },
            )
        pytest.fail("unexpected")

    c = bind(logged_in, handler, "group_admin")
    w = window(logged_in, f"{CFG.instance_id}:group:{GROUP_OPENID}")
    first = await perform(c, w, "members", {"cursor": "first"})
    page = first["data"]
    assert (
        not page["complete"]
        and "private-page-token" not in str(first)
        and page["next"].startswith("qr_")
    )
    assert (await perform(c, w, "member", {"handle": page["items"][0]["handle"]}))["data"][
        "member_role"
    ] == "member"
    other = window(logged_in, w.connector_window_ref + "-other")
    assert (await perform(c, other, "members", {"cursor": page["next"]}))["status"] == "denied"
    assert (await perform(c, w, "members", {"cursor": page["next"]}))["status"] == "observed"
    assert hits[-1][1] == {"cursor": "private-page-token"}
    observed = await perform(c, w, "requests", {"cursor": "first"})
    assert observed["data"]["items"][0]["review_available"] is False
    await notify(
        logged_in,
        "GROUP_JOIN_REQUEST",
        {"group_openid": GROUP_OPENID, "member_openid": "M1", "join_request_id": "sensitive-flag"},
    )
    observed = await perform(c, w, "requests", {"cursor": "first"})
    assert observed["data"]["items"][0]["review_available"] is True and "sensitive-flag" not in str(
        observed
    )


@pytest.mark.parametrize("wrong_ref_key", [False, True])
async def test_official_owner_grant_model_proposal_review_and_dispatch(
    logged_in: TestEnv, monkeypatch, wrong_ref_key
):
    from sqlalchemy import select

    import ling.config as config
    from ling.infra.db import session_scope
    from ling.infra.models import ConnectorInstance, Window
    from ling.infra.qq_references import QQBoundReference
    from ling.infra.security import SecretBox
    from ling.kernel.channel_actions import app_resolver, project_tools
    from tests.integration.test_tools_turn_wiring import _bind_model

    env = logged_in
    calls = []

    def handler(req):
        calls.append((req.method, req.url.path))
        if req.method == "GET":
            return httpx.Response(200, json={"member_role": "admin"})
        return httpx.Response(200, json={})

    c = bind(env, handler, "group_admin")
    await _bind_model(env, enabled=True)
    async with session_scope() as db:
        if not await db.get(ConnectorInstance, ("qqbot", "default")):
            db.add(ConnectorInstance(scope="qqbot", instance_id="default", display_name="离线测试"))
            await db.flush()
        win = Window(
            id="official-window",
            actor_id=env.settings.actor_id,
            persona_id=env.settings.persona_id,
            subject_id=env.subject_id,
            title="合成群",
            channel="qqbot",
            visibility="group_scope",
            origin_status="known",
            origin_scope="qqbot",
            origin_instance_id="default",
            platform_account_ref=APP_ID,
            connector_window_ref=f"{CFG.instance_id}:group:{GROUP_OPENID}",
        )
        db.add(win)
    await notify(
        env,
        "GROUP_JOIN_REQUEST",
        {"group_openid": GROUP_OPENID, "member_openid": "M2", "join_request_id": "unexported"},
    )
    h = (await perform(c, win, "objects", {}))["data"]["items"][0]["ref"]
    base = "/v1/settings/qq-capabilities"
    grant = await env.client.put(
        base + "/windows/" + win.id,
        json={"revision": 0, "tools": ["qqbot_group_review"], "target_window_id": win.id},
    )
    assert grant.status_code == 200, grant.text
    async with session_scope() as db:
        source = await db.scalar(select(Window).where(Window.id == win.id))
        ((spec, handle),) = await project_tools(
            settings=env.settings,
            source=source,
            subject=env.subject_id,
            origin="turn:example",
            resolve=app_resolver(env.app),
        )
    proposal = json.loads(await handle({"handle": h, "decision": "approve"}))
    assert (
        spec.tool_id == "qqbot_group_review"
        and proposal["state"] == "awaiting_confirmation"
        and calls == []
    )
    url = base + "/operations/" + proposal["operation_id"]
    # Owner routes use the actual App root, not the process default. A key change
    # to the source only must block both preview and confirmation, with zero network.
    alternate = replace(env.settings, root_key="separate-test-application-root")
    monkeypatch.setattr(config, "get_settings", lambda: alternate)
    if wrong_ref_key:
        async with session_scope() as db:
            row = await db.get(QQBoundReference, h)
            assert row
            row.ciphertext = SecretBox(alternate).encrypt(
                SecretBox(env.settings).decrypt(row.ciphertext)
            )
    inspect = await env.client.get(url)
    if wrong_ref_key:
        assert inspect.status_code == 200 and not inspect.json()["can_confirm"]
        assert inspect.json()["objects"]["handle"].startswith("不可核准")
        denied = await env.client.post(url + "/confirm", json={"digest": proposal["digest"]})
        assert denied.status_code == 200 and denied.json()["state"] == "denied"
        assert not calls
        return
    assert (
        inspect.status_code == 200
        and inspect.json()["can_confirm"]
        and "unexported" not in inspect.text
    )
    assert (
        "M2" in inspect.json()["objects"]["handle"]
        and GROUP_OPENID in inspect.json()["objects"]["target"]
    )
    result = await env.client.post(url + "/confirm", json={"digest": proposal["digest"]})
    assert result.status_code == 200 and result.json()["state"] == "submitted", result.text
    await env.client.post(url + "/confirm", json={"digest": proposal["digest"]})
    assert [x for x in calls if x[0] == "POST"] == [
        ("POST", f"/v2/groups/{GROUP_OPENID}/approval_join_request/M2")
    ]


async def test_signed_media_reopens_only_visible_same_window_source(logged_in: TestEnv):
    from sqlalchemy import select

    from ling.infra.db import session_scope
    from ling.infra.models import Message, Window
    from tests.integration.test_qqbot_loop import _bind

    hits = []

    def handle(req):
        if req.url.host == "test.qpic.cn":
            assert not {"authorization", "cookie"} & set(req.headers)
            hits.append("fetch")
            return httpx.Response(
                200, headers={"Content-Type": "application/pdf"}, content=b"%PDF-synthetic"
            )
        if req.url.path.endswith("/files"):
            body = json.loads(req.content)
            assert (
                body["file_name"] == "document.pdf"
                and body["file_type"] == 4
                and body["srv_send_msg"] is False
            )
            hits.append("stage")
            return httpx.Response(200, json={"file_info": "same-target-stage"})
        if req.url.path.endswith("/messages"):
            body = json.loads(req.content)
            if body.get("msg_type") == 7:
                assert req.url.path == f"/v2/users/{OPENID}/messages" and body["media"] == {
                    "file_info": "same-target-stage"
                }
                hits.append("deliver")
            return httpx.Response(200, json={"id": "ROBOT1.0_out="})
        pytest.fail("unexpected request")

    env = logged_in
    c = bind(env, handle, "rich_file")
    await _bind(env)
    data = {
        "id": "ROBOT1.0_received=",
        "author": {"user_openid": OPENID},
        "content": "收到资料",
        "attachments": [
            {"url": "https://test.qpic.cn/scoped-file", "content_type": "application/pdf"}
        ],
    }
    assert (await notify(env, "C2C_MESSAGE_CREATE", data))["accepted"]
    async with session_scope() as db:
        w = await db.scalar(select(Window).where(Window.channel == "qqbot"))
        assert w is not None
        source = await db.scalar(
            select(Message).where(Message.window_id == w.id, Message.role == "user")
        )
        assert source is not None
        mid = source.id
    objects = (await perform(c, w, "objects", {}))["data"]["items"]
    h = next(x["ref"] for x in objects if x["kind"] == "media")
    assert "scoped-file" not in str(objects)
    hits.clear()
    assert (await perform(c, w, "media_send", {"handle": h}))["status"] == "succeeded"
    assert hits == ["fetch", "stage", "deliver"]
    async with session_scope() as db:
        row = await db.get(Message, mid)
        row.retracted_at = datetime.now(UTC)
    hits.clear()
    assert (await perform(c, w, "media_send", {"handle": h}))["status"] == "denied"
    assert not hits


async def test_guild_review_labels_only_with_app_box(logged_in: TestEnv, monkeypatch):
    from connectors.qqbot import evidence

    import ling.config as config
    from ling.capabilities.qq_state import remember
    from ling.infra.db import session_scope
    from ling.infra.security import SecretBox

    w = window(logged_in, f"{CFG.instance_id}:group:guild.11.22")
    good = SecretBox(logged_in.settings)
    other = replace(logged_in.settings, root_key="another-test-root")
    bad = SecretBox(other)
    monkeypatch.setattr(config, "get_settings", lambda: other)
    scope = evidence.scope(w.actor_id, w.trusted_instance_key[1], w.platform_account_ref)
    async with session_scope() as db:
        h = await remember(
            db,
            scope,
            good,
            kind="qo_g_member",
            value={"id": "55", "guild": "11", "channel": "", "label": "test-member"},
            target=evidence.locator(w.connector_window_ref),
        )
        for box, expected in ((bad, "不可核准"), (good, "已验证")):
            labels = await qq.describe_review_refs(
                db, w, w.subject_id, {"member_refs": [h]}, box=box
            )
            assert labels["member_refs"].startswith(expected)
            assert ("test-member" in labels["member_refs"]) is (box is good)
