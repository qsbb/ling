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
            op.payload["evidence_type"],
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
