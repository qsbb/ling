"""Paired QQ reports, durable action receipts and activity continuation in the same ledger."""

from __future__ import annotations

import asyncio
import json

import pytest
from connectors.sdk.qq_contract import APPLY
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities import action_settlement
from ling.infra.db import session_scope
from ling.infra.models import (
    ActivityRow,
    DeliveryReceiptRow,
    DesktopDeviceRow,
    IntentRow,
    Operation,
    OutboxEvent,
    Window,
)
from ling.kernel import channel_actions as actions
from tests.integration.test_desktop_tasks import linked as linked
from tests.integration.test_qq_client_capability_bridge import ACCOUNT, GRANT, GROUP, URL, seed
from tests.integration.test_tools_turn_wiring import _bind_model

pytestmark = pytest.mark.w0_web
TOOL = "qq_membership_apply"
OP = "op_original"
RECORD = "native_original"
HEART = {"receiver": ACCOUNT, "capabilities": [APPLY]}
REPORT = URL + "/companion/report"


def _label(env, record):
    return "qqr_" + env.app.state.secret_box.onebot_source_label(
        json.dumps([ACCOUNT, GROUP, record]).encode()
    )


async def _prepare(env, linked, *, state="submitted"):
    owner, companion = linked
    win = await seed(env.settings)
    await _bind_model(env, enabled=True)
    async with session_scope() as db:
        await actions.set_grants(
            db,
            actor=win.actor_id,
            window_id=win.id,
            revision=0,
            tools=[TOOL],
            target_window_id=win.id,
        )
        db.add(
            IntentRow(
                id="i",
                actor_id=win.actor_id,
                window_id=win.id,
                subject_id=win.subject_id,
                kind="act",
                source_kind="event",
                goal="核对入群回执",
                dedupe_key="i",
                state="handed_off",
            )
        )
        db.add(
            ActivityRow(
                id="a",
                actor_id=win.actor_id,
                intent_id="i",
                kind="act",
                state="paused",
                origin="tool_receipt",
                checkpoint={
                    "step": 3,
                    "observation": {
                        "tool": TOOL,
                        "operation_id": OP,
                        "operation_step": 2,
                        "status": "submitted",
                    },
                },
            )
        )
        db.add(
            Operation(
                id=OP,
                actor_id=win.actor_id,
                subject_id=win.subject_id,
                kind=actions.KIND,
                state="dispatching",
                payload={
                    "tool": TOOL,
                    "source": win.id,
                    "target": win.id,
                    "revision": 1,
                    "origin": "activity:a:2",
                    "binding": actions.binding(win),
                    "permit": actions._permit(env.settings, win.id, win.id),
                    "digest": actions.digest([TOOL, actions.binding(win), {"group_number": GROUP}]),
                    "apply_key": actions.digest(["onebot", ACCOUNT, GROUP]),
                },
            )
        )
    if state != "dispatching":
        await actions._finish(
            OP,
            "onebot",
            {
                "status": state,
                "operation_id": OP,
                "evidence_type": "group_pending",
                "evidence_ref": _label(env, RECORD),
            },
        )
    assert (await owner.put(URL + "/grant", json=GRANT)).status_code == 200
    assert (await companion.post(URL + "/companion/poll", json=HEART)).json() == {"task": None}
    return win


async def _ticket(linked, code="member_confirmed", record=RECORD):
    owner, companion = linked
    request = await owner.post(URL + "/reconcile", json={"operation_id": OP, "group_number": GROUP})
    assert request.status_code == 200, request.text
    assert request.json()["can_submit"] is False
    task = (await companion.post(URL + "/companion/poll", json=HEART)).json()["task"]
    assert task["mode"] == "observe_only" and task["operation_id"] == OP
    ids = {"operation_id": OP, "ticket": task["ticket"]}
    assert (await companion.post(URL + "/companion/cross", json=ids)).json() == {"permitted": False}
    return {**ids, "receiver": ACCOUNT, "target": GROUP, "code": code, "record_ref": record}


async def _ledger():
    async with session_scope() as db:
        op = await db.get(Operation, OP)
        rows = (
            await db.scalars(
                select(DeliveryReceiptRow).where(DeliveryReceiptRow.operation_id == OP)
            )
        ).all()
        events = (
            await db.scalars(select(OutboxEvent).where(OutboxEvent.topic == "qq.action.observed"))
        ).all()
        return (
            op.state,
            op.payload.get("evidence_type"),
            sorted(r.state for r in rows),
            [e.payload["operation_id"] for e in events],
        )


@pytest.mark.parametrize("change", ["proposal", "group", "record", "origin", "revoke", "account"])
async def test_original_application_cannot_be_replaced_after_poll(linked, logged_in, change):
    win = await _prepare(logged_in, linked)
    proof = await _ticket(linked)
    async with session_scope() as db:
        op = await db.get(Operation, OP)
        if change == "revoke":
            await actions.set_grants(
                db,
                actor=win.actor_id,
                window_id=win.id,
                revision=1,
                tools=[],
                target_window_id=None,
            )
        elif change == "account":
            (await db.get(Window, win.id)).platform_account_ref = "30003"
        else:
            if change == "record":
                proof["record_ref"] = "later_record"
            replacement = {
                "proposal": {"digest": actions.digest(["replacement"])},
                "group": {"apply_key": actions.digest(["onebot", ACCOUNT, "30003"])},
                "record": {"evidence_ref": _label(logged_in, "later_record")},
                "origin": {"origin": "turn:new"},
            }[change]
            op.payload = {**op.payload, **replacement}
    response = await linked[1].post(REPORT, json=proof)
    assert await _ledger() == ("submitted", "group_pending", ["submitted"], [])
    assert response.status_code == 409


async def test_readbacks_preserve_best_evidence_and_never_attribute_other_records(
    linked, logged_in
):
    await _prepare(logged_in, linked, state="unknown")
    _, companion = linked
    for mismatch in ({"receiver": "30003"}, {"target": "30003"}, {"code": "contact_confirmed"}):
        proof = {**await _ticket(linked), **mismatch}
        assert (await companion.post(REPORT, json=proof)).json() == {"accepted": True}
    assert await _ledger() == ("unknown", "group_pending", ["unknown"], [])
    for ref in (None, "manual_join", "manual_join"):
        proof = await _ticket(linked, "already_member", ref)
        assert (await companion.post(REPORT, json=proof)).json() == {"accepted": True}
        assert (await _ledger())[:2] == ("unknown", "group_pending")
    assert await _ledger() == ("unknown", "group_pending", ["observed", "observed", "unknown"], [])
    for code in ("group_pending", "application_approved", "group_pending"):
        proof = await _ticket(linked, code)
        assert (await companion.post(REPORT, json=proof)).json() == {"accepted": True}
    assert await _ledger() == (
        "submitted",
        "correlated_application_approved",
        ["observed", "observed", "submitted", "submitted", "unknown"],
        [],
    )
    proof = await _ticket(linked, "already_member")
    assert (await companion.post(REPORT, json=proof)).json() == {"accepted": True}
    assert (await _ledger())[:2] == ("succeeded", "correlated_already_member")


async def test_report_rollback_retry_and_duplicate_delivery_resume_only_once(
    linked, logged_in, monkeypatch
):
    calls = []
    settle = action_settlement.settle_action

    async def trace(db, op_id, channel, report, **kwargs):
        calls.append((op_id, channel, type(report)))
        return await settle(db, op_id, channel, report, **kwargs)

    monkeypatch.setattr(action_settlement, "settle_action", trace)
    await _prepare(logged_in, linked)
    _, companion = linked
    proof = await _ticket(linked)
    commit = AsyncSession.commit
    failed = False

    async def interrupt(db):
        nonlocal failed
        await db.flush()
        if not failed and (await db.get(Operation, OP)).state == "succeeded":
            assert (await db.get(DesktopDeviceRow, logged_in.settings.actor_id)).qq_grant["job"][
                "state"
            ] == "finished"
            assert await db.scalar(
                select(OutboxEvent.id).where(OutboxEvent.topic == "qq.action.observed")
            )
            failed = True
            raise RuntimeError("stop before commit")
        await commit(db)

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", interrupt)
        with pytest.raises(RuntimeError, match="stop before commit"):
            await companion.post(REPORT, json=proof)
    assert failed and await _ledger() == ("submitted", "group_pending", ["submitted"], [])
    responses = await asyncio.gather(*(companion.post(REPORT, json=proof) for _ in range(2)))
    assert sorted(r.status_code for r in responses) == [200, 409]
    assert calls == [
        (OP, "onebot", dict),
        (OP, "onebot", action_settlement.ApplicationReadback),
        (OP, "onebot", action_settlement.ApplicationReadback),
    ]
    await actions._finish(OP, "onebot", {"status": "failed", "evidence_type": "late_failure"})
    assert await _ledger() == (
        "succeeded",
        "correlated_member_confirmed",
        ["submitted", "succeeded"],
        [OP],
    )
    for _ in range(2):
        await actions.resume_observed_activity(logged_in.settings, OP)
    async with session_scope() as db:
        row = await db.get(ActivityRow, "a")
        assert row.state == "running" and row.completion_evidence is None
        obs = row.checkpoint["observation"]
        assert obs["status"] == "succeeded" and obs["evidence_ref"] == _label(logged_in, RECORD)
        assert (
            await db.scalars(
                select(OutboxEvent.id).where(OutboxEvent.topic == "activity.intent.step")
            )
        ).all() == ["step_a_3"]
        assert RECORD not in json.dumps(row.checkpoint)


async def test_durable_device_ack_survives_lost_dispatcher(linked, logged_in):
    """A report accepted by the API must survive loss of both its caller and device lease."""
    from connectors.desktop.qq_actions import apply_to_group, qq_execution_settings
    from connectors.onebot.connector import OneBotV11Connector
    from connectors.onebot.settings import OneBotConfig

    from tests.integration.test_qq_client_capability_bridge import NAMESPACE

    win = await _prepare(logged_in, linked, state="dispatching")
    owner, companion = linked
    connector = OneBotV11Connector(OneBotConfig(instance_id=NAMESPACE, self_id=ACCOUNT))
    with qq_execution_settings(logged_in.settings):
        waiting = asyncio.create_task(
            apply_to_group(
                connector=connector,
                window=win,
                receiver=ACCOUNT,
                subject_id=win.subject_id,
                group_number=GROUP,
                operation_id=OP,
            )
        )
    try:
        async with asyncio.timeout(5):
            while not (
                task := (await companion.post(URL + "/companion/poll", json=HEART)).json()["task"]
            ):
                await asyncio.sleep(0.02)
        assert task["mode"] == "execute"
        ids = {"operation_id": OP, "ticket": task["ticket"]}
        assert (await companion.post(URL + "/companion/cross", json=ids)).json()["permitted"]
        assert not (await companion.post(URL + "/companion/cross", json=ids)).json()["permitted"]
        proof = {
            **ids,
            "target": GROUP,
            "receiver": ACCOUNT,
            "code": "group_pending",
            "record_ref": RECORD,
        }
        assert (await companion.post(REPORT, json=proof)).json() == {"accepted": True}
        assert (await companion.post(REPORT, json=proof)).status_code == 409
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
    assert (await owner.put(URL + "/grant", json=GRANT)).status_code == 200
    assert (await companion.post(URL + "/companion/poll", json=HEART)).json()["task"] is None
    assert await _ledger() == ("submitted", "group_pending", ["submitted"], [])
    proof = await _ticket(linked)
    assert (await companion.post(REPORT, json=proof)).json()["accepted"]
    assert await _ledger() == (
        "succeeded",
        "correlated_member_confirmed",
        ["submitted", "succeeded"],
        [OP],
    )


@pytest.mark.parametrize("change", ["record", "receipt", "proposal"])
async def test_application_requires_original_submission_even_before_new_observation(
    linked, logged_in, change
):
    await _prepare(logged_in, linked)
    async with session_scope() as db:
        op = await db.get(Operation, OP)
        if change == "receipt":
            await db.delete(
                await db.scalar(
                    select(DeliveryReceiptRow).where(DeliveryReceiptRow.operation_id == OP)
                )
            )
        elif change == "proposal":
            op.payload = {**op.payload, "digest": actions.digest(["new_args"])}
        else:
            op.payload = {**op.payload, "evidence_ref": _label(logged_in, "other_record")}
    owner, companion = linked
    request = await owner.post(URL + "/reconcile", json={"operation_id": OP, "group_number": GROUP})
    assert request.status_code == 409
    assert (await companion.post(URL + "/companion/poll", json=HEART)).json()["task"] is None
    assert (await _ledger())[:2] == ("submitted", "group_pending")


@pytest.mark.parametrize("case", ["commit_lost", "rollback", "other_operation", "replaced"])
async def test_confirmation_settles_only_original_report_without_second_dispatch(
    logged_in, monkeypatch, case
):
    from types import SimpleNamespace

    from sqlalchemy.exc import OperationalError

    from ling.capabilities import qq_catalog
    from tests.integration.test_qq_client_capability_bridge import NAMESPACE

    settings = logged_in.settings
    win = await seed(settings)
    await _bind_model(logged_in, enabled=True)

    async def account():
        return ACCOUNT

    async def version(*args, **kwargs):
        return None

    peer = SimpleNamespace(
        configured_account_id=ACCOUNT, instance_id=NAMESPACE, verified_recovery_receiver=account
    )
    monkeypatch.setattr(qq_catalog, "observe_version", version)
    monkeypatch.setattr(actions, "app_resolver", lambda app: lambda target: peer)
    async with session_scope() as db:
        await actions.set_grants(
            db,
            actor=win.actor_id,
            window_id=win.id,
            revision=0,
            tools=[TOOL],
            target_window_id=win.id,
        )
    scope = actions.Scope(win.actor_id, win.subject_id, win.id, "turn:qa", 1)
    proposal = await actions.propose(
        settings, scope, lambda target: peer, TOOL, {"group_number": GROUP}
    )
    key = proposal["id"]
    calls = []

    async def dispatch(**request):
        calls.append(
            (request["operation_id"], request["receiver"], request["args"]["group_number"])
        )
        if case == "replaced":
            async with session_scope() as db:
                op = await db.get(Operation, key)
                op.payload = {**op.payload, "digest": actions.digest(["other"])}
        return {
            "operation_id": "other" if case == "other_operation" else key,
            "status": "submitted",
            "evidence_type": "group_pending",
            "evidence_ref": _label(logged_in, RECORD),
            "data": {"private": "only this call"},
        }

    monkeypatch.setattr(qq_catalog, "execute_capability", dispatch)
    commit = AsyncSession.commit
    interrupted = False

    async def interrupt(db):
        nonlocal interrupted
        if calls and not interrupted and case in {"rollback", "commit_lost"}:
            await db.flush()
            if await db.scalar(
                select(DeliveryReceiptRow.id).filter_by(operation_id=key, state="submitted")
            ):
                interrupted = True
                if case == "commit_lost":
                    await commit(db)
                raise OperationalError("commit", {}, ConnectionError("interrupted"))
        await commit(db)

    monkeypatch.setattr(AsyncSession, "commit", interrupt)
    path = "/v1/settings/qq-capabilities/operations/" + key + "/confirm"
    confirm = {"digest": proposal["digest"]}
    response = await logged_in.client.post(path, json=confirm)
    again = await logged_in.client.post(path, json=confirm)
    assert calls == [(key, ACCOUNT, GROUP)]
    async with session_scope() as db:
        op = await db.get(Operation, key)
        rows = (
            await db.scalars(
                select(DeliveryReceiptRow.state).where(DeliveryReceiptRow.operation_id == key)
            )
        ).all()
        if case == "replaced":
            assert response.status_code == again.status_code == 409
            assert op.state == "dispatching" and rows == ["confirmed"]
        elif case == "other_operation":
            assert response.json()["state"] == again.json()["state"] == "unknown"
            assert "data" not in response.json() and not op.payload.get("evidence_ref")
            assert sorted(rows) == ["confirmed", "unknown"]
        else:
            assert interrupted
            assert response.json()["state"] == again.json()["state"] == "submitted"
            assert sorted(rows) == ["confirmed", "submitted"]
            assert op.payload["evidence_ref"] == _label(logged_in, RECORD)


async def test_existing_submitted_operation_still_needs_its_opaque_native_record(linked, logged_in):
    await _prepare(logged_in, linked)
    async with session_scope() as db:
        op = await db.get(Operation, OP)
        row = await db.get(DeliveryReceiptRow, op.payload["application_receipt"])
        # Existing operations predate the local pointer and retain the original native label.
        op.payload = {k: v for k, v in op.payload.items() if k != "application_receipt"}
        row.action_evidence = {
            "evidence_type": "group_pending",
            "evidence_ref": _label(logged_in, RECORD),
        }
    for ref, state in (("other_record", "submitted"), (RECORD, "succeeded")):
        proof = await _ticket(linked, record=ref)
        assert (await linked[1].post(REPORT, json=proof)).json() == {"accepted": True}
        assert (await _ledger())[0] == state
    assert (await _ledger())[2:] == (["observed", "submitted", "succeeded"], [OP])
