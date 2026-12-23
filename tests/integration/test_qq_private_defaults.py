"""真实窗口、授权、操作账本及 QQ 适配器，仅将平台 HTTP 替换为本地回执。"""
from __future__ import annotations

import json
from dataclasses import replace

import httpx
import pytest
from connectors.onebot.connector import OneBotConfig, OneBotV11Connector
from connectors.qqbot import evidence

from ling.infra.db import session_scope
from ling.infra.models import ConnectorInstance, Turn, Window
from ling.infra.platform_window import platform_window_identity
from ling.kernel import channel_actions as actions
from tests.integration.test_qqbot_loop import (
    APP_ID,
    CFG,
    OPENID,
    FakeQQBot,
    _bare_connector,
    _bind,
    _c2c_event,
    _install,
    _post,
)
from tests.integration.test_tools_turn_wiring import _bind_model, _draft, _publish
from tests.integration.test_tools_turn_wiring import endpoint as endpoint

URL = "/v1/settings/qq-capabilities/windows/qa_local_chat"
OFFICIAL = {"qqbot_objects", "qqbot_c2c_reply", "qqbot_recall_own"}
PERSONAL = {"qq_messages_current_objects", "qq_send_msg", "qq_delete_msg"}


async def private_chat(env, connector):
    await _bind_model(env, enabled=True)
    channel = connector.connector_id
    connector._ling_instance_key = (channel, "qa_private")
    settings = env.app.state.settings
    if channel == "qqbot":
        receiver, ref = APP_ID, f"{CFG.instance_id}:private:{OPENID}"
    else:
        receiver, ref = "800001", "qa:private:200001"
    async with session_scope() as db:
        db.add(ConnectorInstance(scope=channel, instance_id="qa_private", display_name="私聊"))
        await db.flush()
        window = Window(
            id="qa_local_chat", actor_id=settings.actor_id, persona_id=settings.persona_id,
            subject_id=env.subject_id, title="测试", channel=channel, visibility="subject_private",
            origin_status="known", origin_scope=channel, origin_instance_id="qa_private",
            platform_account_ref=receiver, connector_window_ref=ref,
            platform_identity=platform_window_identity(settings.actor_id, channel, receiver, ref),
        )
        db.add(window)
        await db.flush()
        db.add(Turn(id="qa_live", window_id=window.id, client_turn_id="qa", state="streaming"))

    async def projected(subject=env.subject_id, origin="turn:qa_live"):
        async with session_scope() as db:
            source = await db.get(Window, window.id)
        return {spec.tool_id: (spec, handler) for spec, handler in await actions.project_tools(
            settings=settings, source=source, subject=subject, origin=origin,
            resolve=lambda w: connector,
        )}
    return projected


async def save(env, **data):
    response = await env.client.put(
        URL, headers={"Origin": str(env.client.base_url).rstrip("/")}, json=data,
    )
    assert response.is_success, response.text
    return response.json()


@pytest.mark.parametrize("case", ["pair", "disabled", "no_scope", "no_receipt", "withdrawn"])
async def test_official_daily_actions_need_current_private_reply_and_own_receipt(logged_in, case):
    deletes = []

    class Peer(FakeQQBot):
        async def handler(self, request):
            if request.method == "DELETE":
                deletes.append(request.url.path)
                return httpx.Response(200)
            response = await super().handler(request)
            if case == "withdrawn" and self.sends:
                await save(logged_in, revision=0, tools=[])
            return response

    cfg = replace(
        CFG, official_scopes=frozenset({"group_admin"}) if case == "no_scope" else frozenset({"c2c_recall"}),
    )
    connector, peer = _bare_connector(cfg, fake=Peer(omit_message_id=case == "no_receipt"))
    project = await private_chat(logged_in, connector)
    allowed = OFFICIAL - {"qqbot_recall_own"} if case == "no_scope" else OFFICIAL
    assert set(await project()) == allowed - {"qqbot_c2c_reply"}
    connector.normalize_inbound(json.loads(_c2c_event()))
    assert not await project("foreign")
    assert not await project(origin="activity:qa_live:1")
    assert not await project(origin="turn:unobserved")
    specs = await project()
    assert set(specs) == allowed
    spec, send = specs["qqbot_c2c_reply"]
    assert isinstance(send, actions.ApprovedPrivateAction)
    assert ("recall_after_send" in spec.input_schema["properties"]) is (case != "no_scope")
    assert json.loads(await send({"text": "示例", "destination_ref": "other"}))["status"] == "denied"
    if case != "no_scope":
        recall = specs["qqbot_recall_own"][1]
        assert json.loads(await recall({"message": "someone-else"}))["status"] == "denied"
    assert not peer.sends and not deletes
    if case == "disabled":
        response = await save(logged_in, revision=0, tools=[])
        assert response["revision"] == 1
        assert not await project()
        assert json.loads(await send({"text": "拒绝"}))["status"] == "denied"
        assert not peer.sends
        return
    outcome = json.loads(await send({"text": "示例", "recall_after_send": True}))
    if case == "no_scope":
        assert outcome["status"] == "denied" and not peer.sends
        assert json.loads(await send({"text": "可以补发"}))["status"] == "succeeded"
    elif case == "pair":
        assert outcome["status"] == "succeeded", outcome
        assert outcome["send"]["evidence_ref"] == "qqmsg-1"
        assert outcome["recall"]["evidence_type"] == "confirmed_own_recall"
        assert deletes == [f"/v2/users/{OPENID}/messages/qqmsg-1"]
        await send({"text": "示例", "recall_after_send": True})
        assert len(deletes) == 1
    else:
        assert outcome["status"] != "succeeded" and not deletes
    assert len(peer.sends) == 1
    assert peer.sends[0]["path"] == f"/v2/users/{OPENID}/messages"


async def test_official_only_offers_current_visible_objects_and_valid_reply(logged_in, monkeypatch):
    now = 0.0
    connector, peer = _bare_connector(CFG, clock=lambda: now)
    project = await private_chat(logged_in, connector)
    connector.normalize_inbound(json.loads(_c2c_event()))
    tools = await project()

    async def entries(*args, **kwargs):
        return [
            {"ref": "no-message", "kind": "relation", "value": {"event": "FRIEND_ADD"}},
            {"ref": "unavailable", "kind": "media", "value": {"mid": "hidden"}},
            {"ref": "here", "kind": "media", "value": {"mid": "active"}},
        ]

    async def visible(c, wid, mid):
        return wid == "qa_local_chat" and mid == "active"

    monkeypatch.setattr(evidence, "entries", entries)
    monkeypatch.setattr(evidence, "active_source", visible)
    result = json.loads(await tools["qqbot_objects"][1]({}))
    assert result["data"]["items"] == [{"ref": "here", "kind": "media"}]
    now += CFG.passive_window_seconds_private + 1
    assert set(await project()) == {"qqbot_objects", "qqbot_recall_own"}
    failure = json.loads(await tools["qqbot_c2c_reply"][1]({"text": "过期"}))
    assert failure["status"] == "denied" and not peer.sends
    await save(logged_in, revision=0, tools=["qqbot_objects"])
    async with session_scope() as db:
        db.add(Turn(id="qa_next", window_id="qa_local_chat", client_turn_id="qa_next", state="streaming"))
    restricted = await project(origin="turn:qa_next")
    result = json.loads(await restricted["qqbot_objects"][1]({}))
    assert result["data"]["items"] == [{"ref": "here", "kind": "media"}]


@pytest.mark.parametrize("case", ["pair", "confirm", "switched", "archived", "untrusted", "no_account", "rebound"])
async def test_personal_daily_actions_stay_bound_to_account_peer_and_turn(logged_in, case):
    writes = []

    async def handle(request):
        action = request.url.path[1:]
        if action == "get_login_info":
            data = {"user_id": "800001"}
        elif action == "get_version_info":
            data = {"app_name": "NapCat.Onebot", "protocol_version": "v11", "app_version": "4.18.28"}
        else:
            writes.append((action, json.loads(request.content)))
            data = {} if action == "delete_msg" else {"message_id": "27548"}
        return httpx.Response(200, json={"retcode": 0, "status": "ok", "data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        connector = OneBotV11Connector(OneBotConfig(
            self_id="800001", instance_id="qa", api_base="https://synthetic.invalid"), http=client)
        project = await private_chat(logged_in, connector)
        current = (await logged_in.client.get(URL)).json()
        assert set(current["tools"]) == PERSONAL
        assert set(current["automatic"]) == {"qq_send_msg", "qq_delete_msg"}
        assert current["revision"] == 0 and "binding" not in current
        tools = await project()
        assert set(tools) == PERSONAL
        send = tools["qq_send_msg"][1]
        assert isinstance(send, actions.ApprovedPrivateAction)
        if case == "pair":
            result = json.loads(await send({"text": "示例", "recall_after_send": True}))
            assert result["status"] == "succeeded", result
            assert [action for action, _ in writes] == ["send_msg", "delete_msg"]
            assert str(writes[0][1]["user_id"]) == "200001"
            assert str(writes[1][1]["message_id"]) == "27548"
            return
        if case == "confirm":
            await save(logged_in, revision=0, tools=["qq_send_msg"])
            latest = await project()
            assert set(latest) == {"qq_send_msg"}
            assert json.loads(await latest["qq_send_msg"][1]({"text": "需确认"}))["status"] == "awaiting_confirmation"
        elif case == "switched":
            connector._ling_instance_key = ("onebot", "other")
        else:
            async with session_scope() as db:
                window = await db.get(Window, "qa_local_chat")
                if case == "archived":
                    window.archived = True
                elif case == "no_account":
                    window.platform_account_ref = None
                    assert not actions.grant_data(window)["tools"]
                elif case == "untrusted":
                    window.platform_identity = None
                else:
                    window.connector_window_ref = "qa:private:200002"
                    window.platform_identity = platform_window_identity(
                        window.actor_id, window.channel, window.platform_account_ref, window.connector_window_ref,
                    )
        assert json.loads(await send({"text": "拒绝"}))["status"] == "denied"
        assert not writes


@pytest.mark.w0_web
async def test_unconfigured_official_chat_offers_local_actions_on_signed_inbound(logged_in, endpoint):
    """未经逐项声明的真实入站、模型清单、工具执行、普通回复和回执必须一致。"""
    deletes = []

    class Peer(FakeQQBot):
        async def handler(self, request):
            if request.method == "DELETE":
                deletes.append(request.url.path)
                return httpx.Response(200)
            return await super().handler(request)

    connector, peer = _install(logged_in, fake=Peer())
    logged_in.app.state.connector_runtime._publish("qqbot", "default", {"qqbot_connector": connector})
    await _bind(logged_in)
    await _bind_model(logged_in, enabled=True)
    await _publish(logged_in, await _draft(logged_in, {"dialogue": {"direct_inbound_debug": True}}))
    endpoint.script = [
        ({"tool_calls": [{
            "index": 0, "id": "call_reply", "type": "function",
            "function": {"name": "qqbot_c2c_reply", "arguments": json.dumps({
                "text": "试发", "recall_after_send": True,
            })},
        }]}, "tool_calls"),
        ({"content": '{"action":"send_recall","quote":"试试发一条再撤回"}'}, "stop"),
        ({"content": "试好了。"}, "stop"),
    ]
    response = await _post(logged_in, _c2c_event("试试发一条再撤回"))
    assert response.json().get("delivered"), response.text
    assert len(endpoint.requests) == 3
    assert "tools" not in endpoint.requests[1]
    offered = {t["function"]["name"] for t in endpoint.requests[0]["tools"]}
    assert {name for name in offered if name.startswith("qq")} == OFFICIAL
    assert len(peer.sends) == 2
    assert all(s["path"] == f"/v2/users/{OPENID}/messages" for s in peer.sends)
    assert peer.sends[0]["body"]["content"] == "试发"
    assert "试好了" in peer.sends[1]["body"]["content"]
    assert deletes == [f"/v2/users/{OPENID}/messages/qqmsg-1"]
    rows = (await logged_in.client.get("/v1/logs/inbound")).json()["items"]
    assert rows[0]["tools"]["executed"] == [{
        "tool_id": "qqbot_c2c_reply", "outcome": "succeeded", "send": "succeeded", "recall": "succeeded",
    }]


async def test_official_channel_dm_does_not_inherit_c2c_actions(logged_in):
    """频道私信和 C2C 共享 private 可见性槽，但不能共享 C2C 的默认权限。"""
    connector, _ = _bare_connector(replace(CFG, official_scopes=frozenset({"guild_dm"})))
    project = await private_chat(logged_in, connector)
    assert set(await project()) == {"qqbot_objects"}
    async with session_scope() as db:
        window = await db.get(Window, "qa_local_chat")
        window.connector_window_ref = f"{CFG.instance_id}:private:guilddm.12"
        window.platform_identity = platform_window_identity(
            window.actor_id, window.channel, window.platform_account_ref, window.connector_window_ref,
        )
    assert not await project()
    assert (await logged_in.client.get(URL)).json()["tools"] == []
