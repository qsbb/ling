import json

import httpx
import pytest
from connectors.onebot.connector import OneBotConfig, OneBotV11Connector

from ling.infra.db import session_scope
from ling.infra.models import ActorAccount, Turn, Window, utcnow
from ling.kernel import channel_actions as actions
from tests.integration.test_qq_private_defaults import private_chat
from tests.regression.chat_fixture import new_window

pytestmark = pytest.mark.w0_web


async def test_only_bound_self_can_receive_automatic_text(logged_in):
    env = logged_in
    sent = []

    async def wire(request):
        action = request.url.path[1:]
        if action == "get_login_info":
            data = {"user_id": "800001"}
        elif action == "get_version_info":
            data = {
                "app_name": "NapCat.Onebot",
                "protocol_version": "v11",
                "app_version": "4.18.28",
            }
        else:
            sent.append((action, json.loads(request.content)))
            data = {"message_id": "27548"}
        return httpx.Response(200, json={"retcode": 0, "status": "ok", "data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as http:
        connector = OneBotV11Connector(
            OneBotConfig(self_id="800001", instance_id="qa", api_base="https://synthetic.invalid"),
            http=http,
        )
        await private_chat(env, connector)
        key = await new_window(env)
        path = "/v1/settings/qq-capabilities/windows/" + key
        data = {
            "revision": 0,
            "target_window_id": "qa_local_chat",
            "tools": ["qq_send_msg"],
            "automatic": ["qq_send_msg"],
        }
        assert (await env.client.put(path, json=data)).status_code == 422
        async with session_scope() as db:
            db.add(
                ActorAccount(
                    id="proof",
                    connector_instance="qa",
                    external_account_id="200001",
                    subject_id=env.subject_id,
                    proof="proven",
                )
            )
            db.add(Turn(id="face", window_id=key, client_turn_id="face", state="streaming"))
        saved = await env.client.put(path, json=data)
        assert saved.status_code == 200, saved.text
        async with session_scope() as db:
            window = await db.get(Window, key)

        async def tools():
            return await actions.project_tools(
                settings=env.settings,
                source=window,
                subject=env.subject_id,
                origin="turn:face",
                resolve=lambda w: connector,
            )

        [(spec, send)] = await tools()
        assert spec.tool_id == "qq_send_msg" and isinstance(send, actions.ApprovedPrivateAction)
        result = json.loads(await send({"text": "公园西门"}))
        assert result["status"] == "succeeded", result
        assert len(sent) == 1 and str(sent[0][1]["user_id"]) == "200001"
        async with session_scope() as db:
            (await db.get(ActorAccount, "proof")).revoked_at = utcnow()
        assert not await tools()
        assert json.loads(await send({"text": "旧授权"}))["status"] == "denied"
        assert len(sent) == 1
