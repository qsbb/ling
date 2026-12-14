"""Public owner/device HTTP APIs, PG transport, a real OneBot connector and synthetic UI."""

from __future__ import annotations

import asyncio

import pytest
from connectors.desktop import qq_actions
from connectors.onebot.connector import OneBotV11Connector
from connectors.onebot.settings import OneBotConfig
from connectors.sdk.qq_contract import APPLY, Heartbeat
from connectors.sdk.qq_host import Frame, QQCompanion

from ling.infra.db import session_scope
from ling.infra.models import ConnectorInstance, Operation, Window
from ling.kernel.channel_actions import KIND, _permit, binding, digest, set_grants
from tests.integration.test_desktop_tasks import linked as linked
from tests.integration.test_tools_turn_wiring import _bind_model

pytestmark = pytest.mark.w0_web
URL = "/v1/desktop/qq"
ACCOUNT, GROUP = "10001", "20002"
INSTANCE, NAMESPACE = "stableqq", "onebot-test"
GRANT = dict(
    window_id="win_synthetic",
    subject_id="sub_synthetic",
    instance_id=INSTANCE,
    receiver=ACCOUNT,
    targets=[GROUP],
    actions=[APPLY],
)


class SyntheticQQ:
    def __init__(self):
        self.crossed = 0

    def capabilities(self):
        return Heartbeat(receiver=ACCOUNT, capabilities=[APPLY])

    def observe(self, task):
        if self.crossed:
            return Frame("evidence", ACCOUNT, GROUP, "group_pending")
        return Frame("ready", ACCOUNT, GROUP)

    def operate(self, task, frame, command):
        assert command == "commit" and frame == Frame("ready", ACCOUNT, GROUP)
        self.crossed += 1
        return True


async def seed(settings):
    async with session_scope() as db:
        db.add(ConnectorInstance(scope="onebot", instance_id=INSTANCE, display_name="测试 QQ"))
        await db.flush()
        win = Window(
            id=GRANT["window_id"],
            actor_id=settings.actor_id,
            persona_id=settings.persona_id,
            subject_id=GRANT["subject_id"],
            title="合成私聊",
            channel="onebot",
            visibility="subject_private",
            origin_status="known",
            origin_scope="onebot",
            origin_instance_id=INSTANCE,
            platform_account_ref=ACCOUNT,
            connector_window_ref=f"{NAMESPACE}:private:12345",
        )
        db.add(win)
    return win


@pytest.mark.parametrize("permit", ["current", "missing", "expired"])
async def test_paired_qq_application_requires_separate_grant_live_account_and_pending_receipt(
    linked, logged_in, monkeypatch, permit
):
    from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry

    owner, companion = linked
    monkeypatch.setattr(qq_actions, "get_settings", lambda: logged_in.settings)
    win = await seed(logged_in.settings)
    connector = OneBotV11Connector(OneBotConfig(instance_id=NAMESPACE, self_id=ACCOUNT))
    await _bind_model(logged_in, enabled=True)
    async with session_scope() as db:
        await set_grants(
            db,
            actor=win.actor_id,
            window_id=win.id,
            revision=0,
            tools=["qq_membership_apply"],
            target_window_id=win.id,
        )
        db.add(
            Operation(
                id="op_synthetic",
                actor_id=win.actor_id,
                subject_id=win.subject_id,
                kind=KIND,
                state="dispatching",
                payload=dict(
                    tool="qq_membership_apply",
                    revision=1,
                    binding=binding(win),
                    permit=None if permit == "missing" else _permit(logged_in.settings, win.id, win.id),
                    digest=digest(["qq_membership_apply", binding(win), {"group_number": GROUP}]),
                    target=win.id,
                    source=win.id,
                ),
            )
        )
    context = dict(connector=connector, window=win, receiver=ACCOUNT, subject_id=win.subject_id)
    ui = SyntheticQQ()
    sdk = QQCompanion(companion, ui)

    async def apply(op, group=GROUP):
        return await qq_actions.apply_to_group(
            **context, group_number=group, verification_answer=None, operation_id=op
        )

    assert (await apply("op_ungranted"))[
        "status"
    ] == "unsupported"  # Notepad pairing alone is not QQ authority
    assert (await owner.put(URL + "/grant", json=GRANT)).status_code == 200
    assert (await apply("op_offline"))["status"] == "unsupported"
    assert not await sdk.tick()
    assert await qq_actions.available_client_actions(**context) == {APPLY}
    assert (await apply("op_elsewhere", "54321"))["status"] == "denied"
    if permit == "expired":
        registry = EmergencyStopRegistry(logged_in.settings.data_dir / EMERGENCY_STOP_FILENAME)
        registry.activate(win.id)
        registry.clear(win.id)
    run = asyncio.create_task(apply("op_synthetic"))
    for _ in range(30):
        if await sdk.tick():
            break
        await asyncio.sleep(0.05)
    got = await run
    if permit != "current":
        assert got["status"] == "denied" and ui.crossed == 0
        return
    assert got["status"] == "submitted" and got["evidence_type"] == "group_pending"
    assert (await apply("op_synthetic")) == got and ui.crossed == 1
    assert not await sdk.tick()
    assert (await owner.delete(URL + "/grant")).status_code == 200
    assert not await qq_actions.available_client_actions(**context)
    assert (await apply("op_revoked"))["status"] == "unsupported" and ui.crossed == 1


@pytest.mark.parametrize(
    "later_code,record,expected",
    [
        ("member_confirmed", "req_native_1", "succeeded"),
        ("application_rejected", "req_native_1", "denied"),
        ("application_expired", "req_native_1", "failed"),
        ("already_member", "another_record", "submitted"),
    ],
)
async def test_shared_product_proposal_confirmation_and_read_only_native_reconciliation(
    linked, logged_in, later_code, record, expected
):
    import json

    import httpx
    from sqlalchemy import select

    from ling.infra.models import DeliveryReceiptRow
    from ling.kernel.channel_actions import dispatch, project_tools

    owner, companion = linked
    await _bind_model(logged_in, enabled=True)
    win = await seed(logged_in.settings)
    async with session_scope() as db:
        await set_grants(
            db,
            actor=win.actor_id,
            window_id=win.id,
            revision=0,
            tools=["qq_membership_apply"],
            target_window_id=win.id,
        )
        win = await db.get(Window, win.id)

    class ReceiptUI(SyntheticQQ):
        code = "group_pending"
        record = "req_native_1"

        def observe(self, task):
            if self.crossed:
                return Frame("evidence", ACCOUNT, GROUP, self.code, record_ref=self.record)
            return super().observe(task)

    protocol_calls = []

    def onebot(request):
        action = request.url.path.lstrip("/")
        protocol_calls.append(action)
        data = {
            "get_version_info": {
                "app_name": "NapCat.Onebot",
                "app_version": "4.18.28",
                "protocol_version": "v11",
            },
            "get_login_info": {"user_id": ACCOUNT},
            "get_group_list": [],
        }[action]
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(onebot)) as http:
        connector = OneBotV11Connector(
            OneBotConfig(
                api_base="http://synthetic.invalid", instance_id=NAMESPACE, self_id=ACCOUNT
            ),
            http=http,
        )

        def resolve(_window):
            return connector

        ui = ReceiptUI()
        sdk = QQCompanion(companion, ui)
        assert (await owner.put(URL + "/grant", json=GRANT)).status_code == 200
        assert not await sdk.tick()
        ((spec, handle),) = await project_tools(
            settings=logged_in.settings,
            source=win,
            subject=win.subject_id,
            origin="turn:synthetic",
            resolve=resolve,
        )
        assert spec.tool_id == "qq_membership_apply"
        proposed = json.loads(await handle({"group_number": GROUP}))
        assert proposed["state"] == "awaiting_confirmation" and ui.crossed == 0
        op_id = proposed["operation_id"]
        run = asyncio.create_task(
            dispatch(
                logged_in.settings,
                op_id,
                resolve,
                decision="confirm",
                expected_digest=proposed["digest"],
                operator="synthetic_owner",
            )
        )
        for _ in range(40):
            if run.done() or await sdk.tick():
                break
            await asyncio.sleep(0.04)
        out = await run
        assert out["state"] == "submitted" and out["evidence_ref"].startswith("qqr_")
        assert out["evidence_type"] == "group_pending" and ui.crossed == 1
        assert set(protocol_calls) == {"get_version_info", "get_login_info", "get_group_list"}
        ui.code, ui.record = later_code, record
        assert (
            await owner.post(
                URL + "/reconcile", json={"operation_id": op_id, "group_number": "34567"}
            )
        ).status_code == 409
        assert (
            await owner.post(
                URL + "/reconcile", json={"operation_id": op_id, "group_number": GROUP}
            )
        ).json()["can_submit"] is False
        data = (
            await companion.post(URL + "/companion/poll", json=ui.capabilities().model_dump())
        ).json()["task"]
        assert data["mode"] == "observe_only"
        ids = {"operation_id": op_id, "ticket": data["ticket"]}
        assert (await companion.post(URL + "/companion/cross", json=ids)).json() == {
            "permitted": False
        }
        from connectors.sdk.qq_contract import Assignment
        from connectors.sdk.qq_host import perform

        async def no_input(_):
            pytest.fail("观察申请记录不得取得写许可")

        proof = await perform(Assignment.model_validate(data), ui, no_input)
        assert (
            await companion.post(URL + "/companion/report", json=proof.model_dump())
        ).json() == {"accepted": True}
        async with session_scope() as db:
            op = await db.get(Operation, op_id)
            receipts = list(
                (
                    await db.scalars(
                        select(DeliveryReceiptRow).where(DeliveryReceiptRow.operation_id == op_id)
                    )
                ).all()
            )
            assert op.state == expected
            codes = [r.action_evidence.get("evidence_type") for r in receipts]
            assert (
                ("correlated_" if record == "req_native_1" else "uncorrelated_") + later_code
            ) in codes
        assert ui.crossed == 1


async def test_lost_ack_then_human_joins_does_not_complete_or_retry(linked, logged_in, monkeypatch):
    from sqlalchemy import select

    from ling.infra.models import DeliveryReceiptRow
    from ling.kernel.channel_actions import _finish

    owner, companion = linked
    win = await seed(logged_in.settings)
    await _bind_model(logged_in, enabled=True)
    monkeypatch.setattr(qq_actions, "INPUT_LEASE", 1.0)
    monkeypatch.setattr(qq_actions, "get_settings", lambda: logged_in.settings)
    connector = OneBotV11Connector(OneBotConfig(instance_id=NAMESPACE, self_id=ACCOUNT))
    async with session_scope() as db:
        await set_grants(
            db,
            actor=win.actor_id,
            window_id=win.id,
            revision=0,
            tools=["qq_membership_apply"],
            target_window_id=win.id,
        )
        db.add(
            Operation(
                id="op_lost",
                kind=KIND,
                state="dispatching",
                actor_id=win.actor_id,
                subject_id=win.subject_id,
                payload={
                    "tool": "qq_membership_apply",
                    "source": win.id,
                    "target": win.id,
                    "binding": binding(win),
                    "permit": _permit(logged_in.settings, win.id, win.id),
                    "revision": 1,
                    "apply_key": digest(["onebot", ACCOUNT, GROUP]),
                    "digest": digest(
                        ["qq_membership_apply", binding(win), {"group_number": GROUP}]
                    ),
                },
            )
        )
    assert (await owner.put(URL + "/grant", json=GRANT)).status_code == 200
    heart = {"receiver": ACCOUNT, "capabilities": [APPLY]}
    assert (await companion.post(URL + "/companion/poll", json=heart)).json() == {"task": None}
    run = asyncio.create_task(
        qq_actions.apply_to_group(
            connector=connector,
            window=win,
            receiver=ACCOUNT,
            subject_id=win.subject_id,
            group_number=GROUP,
            operation_id="op_lost",
        )
    )
    for _ in range(30):
        data = (await companion.post(URL + "/companion/poll", json=heart)).json()["task"]
        if data:
            break
        await asyncio.sleep(0.02)
    assert data
    ticket = {"ticket": data["ticket"], "operation_id": data["operation_id"]}
    assert (await companion.post(URL + "/companion/cross", json=ticket)).json()["permitted"]
    assert not (await companion.post(URL + "/companion/cross", json=ticket)).json()["permitted"]
    lost = await run
    assert lost["status"] == "unknown"
    await _finish("op_lost", "onebot", lost)
    assert (await companion.post(URL + "/companion/poll", json=heart)).json() == {"task": None}
    assert (
        await owner.post(
            URL + "/reconcile", json={"operation_id": "op_lost", "group_number": GROUP}
        )
    ).json()["can_submit"] is False
    task = (await companion.post(URL + "/companion/poll", json=heart)).json()["task"]
    assert task["mode"] == "observe_only"
    ticket["ticket"] = task["ticket"]
    assert not (await companion.post(URL + "/companion/cross", json=ticket)).json()["permitted"]
    assert (
        await companion.post(
            URL + "/companion/report",
            json={
                **ticket,
                "code": "already_member",
                "receiver": ACCOUNT,
                "target": GROUP,
                "record_ref": "manual_record",
            },
        )
    ).json()["accepted"]
    async with session_scope() as db:
        assert (await db.get(Operation, "op_lost")).state == "unknown"
        codes = [
            r.action_evidence["evidence_type"]
            for r in (
                await db.scalars(
                    select(DeliveryReceiptRow).where(DeliveryReceiptRow.operation_id == "op_lost")
                )
            ).all()
        ]
        assert "uncorrelated_already_member" in codes


async def test_all_other_client_tools_reachable_only_with_current_device_and_real_receipts(
    linked, logged_in
):
    import json

    import httpx
    from connectors.sdk.qq_contract import (
        ADD,
        CLIENT_ACTIONS,
        CONTACT,
        READ,
        SET,
        VIDEO,
        VOICE,
    )
    from connectors.sdk.qq_contract import (
        GROUP as FIND_GROUP,
    )

    from ling.kernel.channel_actions import dispatch, project_tools

    owner, companion = linked
    win = await seed(logged_in.settings)
    await _bind_model(logged_in, enabled=True)
    account, target = ACCOUNT, GROUP
    setting = "notification_sound"
    samples = {
        FIND_GROUP: ({"group_number": target}, "observed", "group_found"),
        CONTACT: ({"contact_number": target}, "observed", "contact_found"),
        ADD: ({"contact_number": target}, "submitted", "contact_pending"),
        VOICE: ({"contact_number": target}, "submitted", "voice_ringing"),
        VIDEO: ({"contact_number": target}, "succeeded", "video_connected"),
        READ: ({"setting": setting}, "observed", "setting_observed"),
        SET: ({"setting": setting, "enabled": True}, "succeeded", "setting_changed"),
    }
    assert samples.keys() == CLIENT_ACTIONS.keys()
    wire = {key: key.replace(".", "_") for key in samples}
    async with session_scope() as db:
        await set_grants(
            db,
            actor=win.actor_id,
            window_id=win.id,
            revision=0,
            tools=list(wire.values()),
            target_window_id=win.id,
        )
        win = await db.get(Window, win.id)

    class Surface:
        clicked = set()

        def capabilities(self):
            return Heartbeat(receiver=account, capabilities=list(samples))

        def observe(self, t):
            if t.operation_id in self.clicked:
                return Frame(
                    "evidence",
                    account,
                    t.target,
                    samples[t.capability_id][2],
                    value=t.capability_id == SET,
                )
            return Frame(
                "ready", account, t.target, value=False if t.capability_id in {SET, READ} else None
            )

        def operate(self, t, f, cmd):
            assert (
                cmd == "commit"
                and t.operation_id not in self.clicked
                and t.capability_id not in {READ, FIND_GROUP, CONTACT}
            )
            self.clicked.add(t.operation_id)
            return True

    def native(request):
        name = request.url.path.lstrip("/")
        data = {
            "get_version_info": {
                "app_name": "NapCat.Onebot",
                "protocol_version": "v11",
                "app_version": "4.18.28",
            },
            "get_login_info": {"user_id": account},
        }[name]
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(native)) as http:
        connector = OneBotV11Connector(
            OneBotConfig(
                instance_id=NAMESPACE, self_id=account, api_base="http://synthetic.invalid"
            ),
            http=http,
        )

        def resolve(_):
            return connector

        async def projection():
            return {
                s.tool_id: h
                for s, h in await project_tools(
                    settings=logged_in.settings,
                    source=win,
                    subject=win.subject_id,
                    origin="turn:other-surfaces",
                    resolve=resolve,
                )
            }

        assert not await projection()
        assert (
            await owner.put(
                URL + "/grant",
                json={**GRANT, "actions": list(samples), "targets": [target, setting]},
            )
        ).status_code == 200
        assert not await projection()  # a stored grant is not an online device
        ui = Surface()
        sdk = QQCompanion(companion, ui)
        assert not await sdk.tick()
        handlers = await projection()
        assert set(handlers) == set(wire.values())

        async def pump(run):
            while not run.done():
                await sdk.tick()
                await asyncio.sleep(0.025)
            return await run

        for cid, (args, state, evidence) in samples.items():
            proposal = json.loads(await pump(asyncio.create_task(handlers[wire[cid]](args))))
            if proposal["state"] == "awaiting_confirmation":
                out = await pump(
                    asyncio.create_task(
                        dispatch(
                            logged_in.settings,
                            proposal["operation_id"],
                            resolve,
                            decision="confirm",
                            expected_digest=proposal["digest"],
                            operator="synthetic_owner",
                        )
                    )
                )
            else:
                out = proposal
            assert (out["state"], out["evidence_type"]) == (state, evidence), (cid, out)
        assert len(ui.clicked) == 4
