"""Authorization/confirmation/idempotency at the public management contract on PostgreSQL.

The wire adapter is replaced; account/window/actor/permission checks and receipts are real.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from ling.capabilities import qq_catalog
from ling.infra.db import session_scope
from ling.infra.models import ConnectorInstance, DeliveryReceiptRow, Window
from ling.kernel import channel_actions as actions
from tests.integration.test_tools_turn_wiring import _bind_model


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["lost", "revoked", "cancelled"])
async def test_bound_write_claim_owner_decision_and_replay(logged_in, monkeypatch, outcome):
    env = logged_in
    settings = env.app.state.settings
    await _bind_model(env, enabled=True)
    async with session_scope() as db:
        db.add(ConnectorInstance(scope="onebot", instance_id="qa_ops", display_name="测试实例"))
        await db.flush()
        db.add(
            Window(
                id="qa_w",
                actor_id=settings.actor_id,
                persona_id=settings.persona_id,
                subject_id="qa_s",
                title="测试私窗",
                channel="onebot",
                visibility="subject_private",
                origin_status="known",
                origin_scope="onebot",
                origin_instance_id="qa_ops",
                platform_account_ref="800001",
                connector_window_ref="qa:private:200001",
            )
        )

    async def verified_receiver():
        return "800001"

    capable = SimpleNamespace(
        configured_account_id="800001",
        instance_id="qa",
        verified_recovery_receiver=verified_receiver,
    )

    async def version(connector, *, stable_instance):
        assert connector is capable and stable_instance == "qa_ops"
        return None

    monkeypatch.setattr(qq_catalog, "observe_version", version)
    monkeypatch.setattr(actions, "app_resolver", lambda app: lambda target: capable)
    dispatched = []

    async def external(**kwargs):
        dispatched.append(
            (kwargs["operation_id"], kwargs["receiver"], kwargs["args"]["group_number"])
        )
        if outcome == "lost":
            raise ConnectionError("synthetic interrupted after boundary")
        pytest.fail("revoked/cancelled must never reach external dispatch")

    monkeypatch.setattr(qq_catalog, "execute_capability", external)
    grant_url = "/v1/settings/qq-capabilities/windows/qa_w"
    headers = {"Origin": str(env.client.base_url).rstrip("/")}
    data = {"revision": 0, "tools": ["qq_membership_apply"]}
    saved = await env.client.put(grant_url, json=data, headers=headers)
    assert saved.status_code == 200, saved.text
    assert (await env.client.put(grant_url, json=data, headers=headers)).status_code == 409
    scoped = actions.Scope(settings.actor_id, "qa_s", "qa_w", "turn:qa-intent", 1)
    args = {"group_number": "300001"}
    proposal = await actions.propose(
        settings, scoped, lambda target: capable, "qq_membership_apply", args
    )
    assert proposal["state"] == "awaiting_confirmation" and not dispatched
    again = await actions.propose(
        settings, scoped, lambda target: capable, "qq_membership_apply", args
    )
    assert again["id"] == proposal["id"]
    base = "/v1/settings/qq-capabilities/operations/" + proposal["id"]
    details = (await env.client.get(base)).json()
    assert details["arguments"] == args and details["can_confirm"]
    assert (
        await env.client.post(base + "/confirm", json={"digest": "0" * 64}, headers=headers)
    ).status_code == 409
    if outcome == "revoked":
        assert (
            await env.client.put(grant_url, json={"revision": 1, "tools": []}, headers=headers)
        ).status_code == 200
    command = "cancel" if outcome == "cancelled" else "confirm"
    decisions = await asyncio.gather(
        *(
            env.client.post(
                base + "/" + command, json={"digest": proposal["digest"]}, headers=headers
            )
            for _ in range(2)
        )
    )
    assert all(reply.status_code == 200 for reply in decisions)
    detail = (await env.client.get(base)).json()
    assert (
        detail["state"]
        == {"revoked": "denied", "cancelled": "cancelled", "lost": "unknown"}[outcome]
    )
    assert len(dispatched) == (1 if outcome == "lost" else 0)
    assert "arguments" not in detail
    async with session_scope() as db:
        states = (
            await db.scalars(
                select(DeliveryReceiptRow.state).where(
                    DeliveryReceiptRow.operation_id == detail["id"]
                )
            )
        ).all()
        assert states.count(detail["state"]) == 1


@pytest.mark.asyncio
async def test_lost_process_claim_only_observed_and_late_receipt_wins_once(logged_in):
    from datetime import timedelta

    from ling.infra.models import Operation, OutboxEvent, utcnow

    settings = logged_in.app.state.settings
    oid = "op_qa_crash"
    async with session_scope() as db:
        db.add(
            Operation(
                id=oid,
                kind=actions.KIND,
                actor_id=settings.actor_id,
                subject_id="qa",
                state="dispatching",
                payload={"target": "missing_window"},
            )
        )
        db.add(
            OutboxEvent(
                id="qqwatch_" + oid,
                topic="qq.action.check_claim",
                payload={"contract": 1, "operation_id": oid},
                available_at=utcnow() + timedelta(hours=1),
            )
        )
    await actions.check_dispatch_claim(settings, oid)
    async with session_scope() as db:
        assert (await db.get(Operation, oid)).state == "dispatching"
        (await db.get(OutboxEvent, "qqwatch_" + oid)).available_at = utcnow() - timedelta(seconds=1)
    await asyncio.gather(
        actions.check_dispatch_claim(settings, oid), actions.check_dispatch_claim(settings, oid)
    )
    async with session_scope() as db:
        op = await db.get(Operation, oid)
        assert (
            op.state == "unknown"
            and op.payload["evidence_type"] == "dispatch_claim_without_receipt"
        )
    done = await actions._finish(
        oid, "onebot", {"status": "submitted", "evidence_type": "platform_pending"}
    )
    assert done["status"] == "submitted"
    await actions.check_dispatch_claim(settings, oid)
    await actions._finish(oid, "onebot", {"status": "unknown", "evidence_type": "other"})
    async with session_scope() as db:
        assert (await db.get(Operation, oid)).state == "submitted"
        assert (
            await db.scalars(
                select(DeliveryReceiptRow.state).where(DeliveryReceiptRow.operation_id == oid)
            )
        ).all() == ["unknown", "submitted"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["pair", "lost", "revoked", "review", "forbidden"])
async def test_same_window_send_then_recall_uses_only_verified_receipt(logged_in, monkeypatch, case):
    import json

    import httpx
    from connectors.onebot.connector import OneBotConfig, OneBotV11Connector

    from ling.infra.models import Turn

    env = logged_in
    settings = env.app.state.settings
    await _bind_model(env, enabled=True)
    url = "/v1/settings/qq-capabilities/windows/qa_pair"
    headers = {"Origin": str(env.client.base_url).rstrip("/")}
    async with session_scope() as db:
        db.add(ConnectorInstance(scope="onebot", instance_id="pair", display_name="实例"))
        await db.flush()
        db.add(Window(
            id="qa_pair", actor_id=settings.actor_id, persona_id=settings.persona_id,
            subject_id="qa_s", title="测试", channel="onebot", visibility="subject_private",
            origin_status="known", origin_scope="onebot", origin_instance_id="pair",
            platform_account_ref="800001", connector_window_ref="qa:private:200001",
        ))
        await db.flush()
        db.add(Turn(id="qa_tid", window_id="qa_pair", client_turn_id="test", state="streaming"))
    tools = ["qq_send_msg", "qq_delete_msg"]
    mode = {"automatic": tools} if case != "review" else {}
    if case == "forbidden":
        mode = {"automatic": ["qq_membership_apply"]}
    response = await env.client.put(url, json={"revision": 0, "tools": tools, **mode}, headers=headers)
    if case == "forbidden":
        assert response.status_code == 422
        assert (await env.client.get(url)).json()["revision"] == 0
        return
    assert response.status_code == 200, response.text
    calls = []

    async def handle(request):
        action = request.url.path[1:]
        args = json.loads(request.content)
        if action == "get_login_info":
            data = {"user_id": "800001"}
        elif action == "get_version_info":
            data = {"app_name": "NapCat.Onebot", "protocol_version": "v11", "app_version": "4.18.28"}
        else:
            calls.append((action, args))
            if case == "revoked":
                r = await env.client.put(url, json={"revision": 1, "tools": []}, headers=headers)
                assert r.is_success
            data = {} if case == "lost" or action == "delete_msg" else {"message_id": "27548"}
        return httpx.Response(200, json={"retcode": 0, "status": "ok", "data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        connector = OneBotV11Connector(OneBotConfig(
            self_id="800001", instance_id="qa", api_base="https://synthetic.invalid"), http=client)
        async with session_scope() as db:
            window = await db.get(Window, "qa_pair")
        specs = {spec.tool_id: (spec, handler) for spec, handler in await actions.project_tools(
            settings=settings, source=window, subject="qa_s", origin="turn:qa_tid", resolve=lambda w: connector)}
        spec, send = specs["qq_send_msg"]
        if case == "review":
            assert "recall_after_send" not in spec.input_schema["properties"]
            assert json.loads(await send({"text": "示例"}))["status"] == "awaiting_confirmation"
            assert not calls
            return
        assert "destination_ref" not in spec.input_schema["properties"]
        assert spec.requires_confirmation and isinstance(send, actions.ApprovedPrivateAction)
        assert send.matches("qq_send_msg", "qa_pair", "qa_tid", "qa_s")
        assert not send.matches("qq_send_msg", "qa_pair", "another", "qa_s")
        assert not send.matches("qq_send_msg", "elsewhere", "qa_tid", "qa_s")
        assert not send.matches("qq_delete_msg", "qa_pair", "qa_tid", "qa_s")
        assert not send.matches("qq_send_msg", "qa_pair", "qa_tid", "another")
        assert "recall_after_send" in spec.input_schema["properties"]
        assert json.loads(await send({"text": "示例", "destination_ref": "qr_" + "1"*40}))["status"] == "denied"
        assert json.loads(await specs["qq_delete_msg"][1]({"message_ref": "qr_" + "2"*40}))["status"] == "denied"
        assert not calls
        args = {"text": "示例", "recall_after_send": True}
        outcome = json.loads(await send(args))
        assert calls[0][0] == "send_msg" and str(calls[0][1]["user_id"]) == "200001"
        if case == "pair":
            assert outcome["status"] == "succeeded" and outcome["send"]["state"] == "succeeded"
            assert outcome["recall"]["evidence_type"] == "native_recall_receipt"
            assert calls[1][0] == "delete_msg" and str(calls[1][1]["message_id"]) == "27548"
            await send(args)
            assert len(calls) == 2
            async with session_scope() as db:
                (await db.get(Turn, "qa_tid")).state = "completed"
            assert json.loads(await send({"text": "结束后不能发送"}))["status"] == "denied"
            assert len(calls) == 2
        else:
            assert len(calls) == 1 and outcome["status"] != "succeeded"
            if case == "revoked":
                assert outcome["send"]["status"] == "succeeded"
