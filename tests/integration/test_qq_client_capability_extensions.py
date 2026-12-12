"""Run scoped search + live calls through model tool projection, approval, paired HTTP and PG."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from connectors.onebot.connector import OneBotV11Connector
from connectors.onebot.settings import OneBotConfig
from connectors.sdk.qq_contract import (
    ANSWER,
    CALL_INSPECT,
    CONTACT_NAMES,
    DECLINE,
    GROUP_NAMES,
    HANG,
    Heartbeat,
)
from connectors.sdk.qq_host import Frame, QQCompanion

from ling.infra.db import session_scope
from ling.infra.models import DesktopDeviceRow, Window
from ling.kernel.channel_actions import dispatch, project_tools, set_grants
from tests.integration.test_desktop_tasks import linked as linked
from tests.integration.test_qq_client_capability_bridge import (
    ACCOUNT,
    GRANT,
    GROUP,
    NAMESPACE,
    URL,
    seed,
)
from tests.integration.test_tools_turn_wiring import _bind_model

pytestmark = pytest.mark.w0_web
Q = "青松"
ACTIONS = [GROUP_NAMES, CONTACT_NAMES, CALL_INSPECT, ANSWER, DECLINE, HANG]


class Surface:
    state = "incoming"
    record = "native_original_1"
    changes = 0
    lost = False

    def capabilities(self):
        return Heartbeat(receiver=ACCOUNT, capabilities=ACTIONS)

    def observe(self, t):
        if t.capability_id in {GROUP_NAMES, CONTACT_NAMES}:
            return Frame(
                "results", ACCOUNT, Q, candidates=((Q, "5810001"), (Q, "7700001")), truncated=True
            )
        return Frame(
            "call_record",
            ACCOUNT,
            GROUP,
            record_ref=self.record,
            call_state=self.state,
            call_media="video",
        )

    def operate(self, t, frame, command):
        assert t.capability_id in {ANSWER, DECLINE, HANG} and command == "commit"
        self.changes += 1
        if self.lost:
            return False
        self.state = {ANSWER: "connected", DECLINE: "declined", HANG: "ended"}[t.capability_id]
        return True


async def test_search_refs_and_one_use_live_call_handles(linked, logged_in):
    owner, companion = linked
    win = await seed(logged_in.settings)
    await _bind_model(logged_in, enabled=True)
    async with session_scope() as db:
        await set_grants(
            db,
            actor=win.actor_id,
            window_id=win.id,
            revision=0,
            tools=[a.replace(".", "_") for a in ACTIONS],
            target_window_id=win.id,
        )
        win = await db.get(Window, win.id)
    ui = Surface()
    sdk = QQCompanion(companion, ui)
    g = {**GRANT, "search_names": [Q], "actions": ACTIONS}
    assert (await owner.put(URL + "/grant", json=g)).status_code == 200
    assert not await sdk.tick()

    def server(req):
        data = {
            "get_version_info": {
                "app_name": "NapCat.Onebot",
                "app_version": "4.18.28",
                "protocol_version": "v11",
            },
            "get_login_info": {"user_id": ACCOUNT},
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

        index = 0

        async def paired(coro):
            run = asyncio.create_task(coro)
            for _ in range(60):
                if run.done() or await sdk.tick():
                    break
                await asyncio.sleep(0.03)
            return await run

        async def invoke(act, args):
            nonlocal index
            index += 1
            wire = act.replace(".", "_")
            tools = await project_tools(
                settings=logged_in.settings,
                source=win,
                subject=win.subject_id,
                origin=f"turn:fixture{index}",
                resolve=resolve,
            )
            handle = dict((s.tool_id, h) for s, h in tools)[wire]
            proposal = json.loads(await paired(handle(args)))
            if act in (ANSWER, DECLINE, HANG):
                assert proposal["state"] == "awaiting_confirmation", proposal
                return await paired(
                    dispatch(
                        logged_in.settings,
                        proposal["operation_id"],
                        resolve,
                        decision="confirm",
                        expected_digest=proposal["digest"],
                        operator="fixture",
                    )
                )
            return proposal

        for act, field in [(GROUP_NAMES, "group_ref"), (CONTACT_NAMES, "person_ref")]:
            found = await invoke(act, {"query": Q})
            assert found["state"] == "observed", found
            data = found["data"]
            assert data["query"] == Q and data["truncated"] and not data["selected"]
            a, b = data["candidates"]
            assert (
                a["display_name"] == b["display_name"] == Q
                and a[field] != b[field]
                and a[field].startswith("qr_")
            )
            assert "5810001" not in str(found) and ui.changes == 0
        denied = await invoke(GROUP_NAMES, {"query": "未授权名称"})
        assert denied["state"] == "denied" and ui.changes == 0

        async def inspect_call():
            found = await invoke(CALL_INSPECT, {"contact_number": GROUP})
            assert found["state"] == "observed" and ui.record not in str(found), found
            return {"contact_number": GROUP, "call_ref": found["data"]["call_ref"]}

        incoming = await inspect_call()
        wrong = await invoke(HANG, incoming)
        assert wrong["state"] == "denied" and not ui.changes
        assert (await invoke(ANSWER, incoming))[
            "evidence_type"
        ] == "call_answered" and ui.changes == 1
        assert (await invoke(DECLINE, incoming))["state"] == "denied" and ui.changes == 1
        connected = await inspect_call()
        assert (
            connected != incoming
            and (await invoke(HANG, connected))["evidence_type"] == "call_ended"
            and ui.changes == 2
        )
        ui.record, ui.state = "native_original_2", "incoming"
        two = await inspect_call()
        ui.record = "native_original_3"
        assert (await invoke(DECLINE, two))["state"] == "denied" and ui.changes == 2
        assert (await invoke(DECLINE, await inspect_call()))[
            "evidence_type"
        ] == "call_declined" and ui.changes == 3
        ui.record, ui.state, ui.lost = "native_original_4", "incoming", True
        uncertain = await inspect_call()
        assert (await invoke(ANSWER, uncertain))["state"] == "unknown" and ui.changes == 4
        # Renewing the operator grant must not reset the native side-effect fence.
        assert (await owner.put(URL + "/grant", json=g)).status_code == 200
        assert not await sdk.tick()
        fresh = await inspect_call()
        assert fresh != uncertain
        assert (await invoke(DECLINE, fresh))["state"] == "denied" and ui.changes == 4
        async with session_scope() as db:
            row = await db.get(DesktopDeviceRow, win.actor_id)
            assert "native_original_4" not in str(row.qq_grant)
