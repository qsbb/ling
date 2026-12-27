"""From a private model proposal through consent, heartbeat, native page and receipt."""

import asyncio
import json

import httpx
import pytest
from connectors.onebot.connector import OneBotV11Connector
from connectors.onebot.settings import OneBotConfig
from connectors.sdk.qq_contract import OPEN_MINIAPP, Heartbeat
from connectors.sdk.qq_host import Frame, QQCompanion

from ling.infra.db import session_scope
from ling.infra.models import Window
from ling.kernel.channel_actions import dispatch, project_tools, set_grants
from tests.integration.test_desktop_tasks import linked as linked
from tests.integration.test_qq_client_capability_bridge import ACCOUNT, GRANT, NAMESPACE, URL, seed
from tests.integration.test_tools_turn_wiring import _bind_model

pytestmark = pytest.mark.w0_web
NAME = "示例日历"
TOOL = "qq_client_open_miniapp"


class MiniApp:
    opened = 0

    def capabilities(self):
        return Heartbeat(receiver=ACCOUNT, capabilities=[OPEN_MINIAPP])

    def observe(self, t):
        if self.opened:
            return Frame("evidence", ACCOUNT, NAME, "miniapp_opened")
        return Frame("ready", ACCOUNT, NAME)

    def operate(self, t, frame, command):
        assert t.target == NAME and t.args == {"miniapp_name": NAME} and command == "commit"
        self.opened += 1
        return True


async def test_only_explicit_miniapp_grant_and_current_review_can_open(linked, logged_in):
    owner, companion = linked
    settings = logged_in.settings
    win = await seed(settings)
    await _bind_model(logged_in, enabled=True)
    async with session_scope() as db:
        await set_grants(
            db,
            actor=win.actor_id,
            window_id=win.id,
            revision=0,
            tools=[TOOL],
            target_window_id=win.id,
        )
        win = await db.get(Window, win.id)
    host = MiniApp()
    sdk = QQCompanion(companion, host)
    g = {**GRANT, "targets": [], "actions": [OPEN_MINIAPP]}
    for extra in ({}, {"search_names": [NAME]}, {"miniapp_names": ["mqqapi://invalid"]}):
        assert (await owner.put(URL + "/grant", json=g | extra)).status_code == 422
    g["miniapp_names"] = [NAME]

    def server(req):
        data = {
            "get_login_info": {"user_id": ACCOUNT},
            "get_version_info": {
                "app_name": "NapCat.Onebot",
                "app_version": "4.18.42",
                "protocol_version": "v11",
            },
        }[req.url.path[1:]]
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as client:
        ob = OneBotV11Connector(
            OneBotConfig(
                api_base="http://synthetic.invalid", instance_id=NAMESPACE, self_id=ACCOUNT
            ),
            http=client,
        )

        def resolve(w):
            return ob

        async def tools(n):
            rows = await project_tools(
                settings=settings,
                source=win,
                subject=win.subject_id,
                origin="turn:miniapp" + str(n),
                resolve=resolve,
            )
            return {spec.tool_id: handle for spec, handle in rows}

        async def confirm(proposal):
            run = asyncio.create_task(
                dispatch(
                    settings,
                    proposal["operation_id"],
                    resolve,
                    decision="confirm",
                    expected_digest=proposal["digest"],
                    operator="fixture",
                )
            )
            for _ in range(60):
                if run.done() or await sdk.tick():
                    break
                await asyncio.sleep(0.03)
            return await run

        assert (await owner.put(URL + "/grant", json=g)).status_code == 200
        assert TOOL not in await tools(0)
        assert not await sdk.tick()
        for n, name in enumerate(("其他小程序", NAME), start=1):
            proposal = json.loads(await (await tools(n))[TOOL]({"miniapp_name": name}))
            assert proposal["state"] == "awaiting_confirmation" and not host.opened
            result = await confirm(proposal)
            if n == 1:
                assert result["state"] == "denied" and not host.opened
            else:
                assert result["state"] == "succeeded" and host.opened == 1
                assert result["evidence_type"] == "miniapp_opened"
                await confirm(proposal)
                assert host.opened == 1
        proposal = json.loads(await (await tools(3))[TOOL]({"miniapp_name": NAME}))
        assert (await owner.delete(URL + "/grant")).status_code == 200
        assert TOOL not in await tools(4)
        assert (await confirm(proposal))["state"] in {"denied", "unsupported"}
        assert host.opened == 1
