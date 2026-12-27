"""Owner grants and paired-companion transport for narrow, typed QQ UI actions."""

from __future__ import annotations

import json
import re
from time import time

from fastapi import APIRouter, HTTPException, Request, Response

from connectors.desktop.qq_actions import (
    INPUT_LEASE,
    call_effect_key,
    epoch,
    grant_of,
    live,
    other_input_busy,
    scrub_expired,
)
from connectors.sdk.qq_contract import (
    APPLY,
    ARGUMENTS,
    CALL_WRITE,
    GROUP_NAMES,
    HANG,
    OPEN_MINIAPP,
    PRIVATE_CLIENT,
    READ_ACTIONS,
    SEARCH,
    Assignment,
    Grant,
    Heartbeat,
    Proof,
    Reconcile,
    Ticket,
    decode,
    result,
    target_granted,
)
from ling.api.deps import DbSession, SettingsDep
from ling.api.guards import OwnerAuth, OwnerWrite, OwnerWriteAction
from ling.api.routes.desktop import _companion, _require_pairing
from ling.capabilities import action_settlement
from ling.capabilities.action_settlement import (
    ApplicationReadback,
    claim_call_transition,
)
from ling.domains.desktop.service import lock_device
from ling.infra.models import Window, utcnow
from ling.infra.security import new_id

router = APIRouter(prefix="/desktop/qq", tags=["desktop"])
_ALLOWED = re.compile(r"^[1-9][0-9]{3,14}$|^(notification_sound|message_preview)$")


@router.get("/grant")
async def status(_auth: OwnerAuth, session: DbSession, settings: SettingsDep) -> dict:
    device = await lock_device(session, settings.actor_id)
    g = grant_of(device)
    return {
        "grant": Grant.model_validate({k: g[k] for k in Grant.model_fields if k in g}).model_dump()
        if g
        else None,
        "available": sorted(live(g)) if device and not device.paused else [],
    }


@router.put("/grant")
async def grant(body: Grant, _auth: OwnerWrite, session: DbSession, settings: SettingsDep) -> dict:
    device = _require_pairing(await lock_device(session, settings.actor_id))
    win = await session.get(Window, body.window_id)
    if (
        not win
        or win.actor_id != settings.actor_id
        or win.subject_id != body.subject_id
        or win.channel != "onebot"
        or win.origin_status != "known"
        or win.origin_scope != "onebot"
        or win.origin_instance_id != body.instance_id
        or win.platform_account_ref != body.receiver
        or win.archived
        or win.contact_unavailable
        or win.visibility not in {"subject_private", "group_scope"}
        or not set(body.actions) <= ARGUMENTS.keys()
        or not all(_ALLOWED.fullmatch(t) for t in body.targets)
        or (set(body.actions) & PRIVATE_CLIENT and win.visibility != "subject_private")
        or (set(body.actions) & SEARCH and not body.search_names)
        or (OPEN_MINIAPP in body.actions and not body.miniapp_names)
        or (set(body.actions) - SEARCH - {OPEN_MINIAPP} and not body.targets)
        or any(not q.strip() or q != q.strip() for q in body.search_names)
    ):
        raise HTTPException(422, "QQ 授权的窗口、账号、动作或目标无效")
    # Clear stale leases/capability advertisements even on a same-scope renewal.
    device.qq_grant = {**body.model_dump(), "epoch": epoch(device), "grant_id": new_id("grant")}
    return {"granted": True}


@router.delete("/grant")
async def revoke(_auth: OwnerWriteAction, session: DbSession, settings: SettingsDep) -> dict:
    device = await lock_device(session, settings.actor_id)
    if device:
        device.qq_grant = None
    return {"granted": False}


async def _identity(db, settings, task, g, *, pickup=False):
    from ling.kernel.channel_actions import device_action_identity

    if task.receiver != g["receiver"] or not target_granted(g, task.capability_id, task.target):
        return None
    return await device_action_identity(
        db,
        settings,
        operation_id=task.operation_id,
        window_id=g["window_id"],
        subject_id=g["subject_id"],
        tool_id=task.capability_id.replace(".", "_"),
        same_window=task.capability_id in PRIVATE_CLIENT,
        arguments=task.args if pickup and task.mode == "execute" else None,
        application=(task.receiver, task.target) if task.mode == "observe_only" else None,
    )


def _finish(device, g, job, receipt):
    device.qq_grant = {
        **g,
        "job": {
            "operation_id": job["operation_id"],
            "digest": job["digest"],
            "state": "finished",
            "result": receipt,
        },
    }


@router.post("/reconcile")
async def reconcile(
    body: Reconcile, request: Request, _auth: OwnerWrite, session: DbSession, settings: SettingsDep
) -> dict:
    device = _require_pairing(await lock_device(session, settings.actor_id))
    g = grant_of(device)
    if device.paused or not g or body.group_number not in g["targets"] or APPLY not in live(g):
        raise HTTPException(409, "同账号的目标或客户端当前不可观察")
    task = Assignment(
        operation_id=body.operation_id,
        capability_id=APPLY,
        args={"group_number": body.group_number},
        receiver=g["receiver"],
        target=body.group_number,
        ticket=new_id("ui"),
        mode="observe_only",
    )
    identity = await _identity(session, settings, task, g)
    if not identity:
        raise HTTPException(409, "只能核对仍获准的原账号与原群待定申请")
    previous = g.get("job") or {}
    if (
        previous.get("state") in {"offered", "picked", "crossed"}
        and previous.get("until", 0) > time()
    ):
        raise HTTPException(409, "设备仍有执行中租约")
    device.qq_grant = {
        **g,
        "job": {
            "operation_id": task.operation_id,
            "digest": identity,
            "ticket": task.ticket,
            "envelope": request.app.state.secret_box.encrypt(task.model_dump_json()),
            "state": "offered",
            "until": time() + INPUT_LEASE,
        },
    }
    return {
        "state": "observation_requested",
        "operation_id": task.operation_id,
        "can_submit": False,
    }


def _record_ref(box, task, proof):
    # Native correlation ids are never shown to the model or persisted in clear.
    if not proof.record_ref:
        return None
    return "qqr_" + box.onebot_source_label(
        json.dumps([task.receiver, task.target, proof.record_ref]).encode()
    )


async def _reconciled(session, task, proof, box, identity):
    if task.target == proof.target and task.receiver == proof.receiver:
        readback = ApplicationReadback(
            task.receiver, task.target, proof.code, _record_ref(box, task, proof)
        )
        settled = await action_settlement.settle_action(
            session, task.operation_id, "onebot", readback, expected=identity
        )
        if settled and settled.receipt:
            return settled.receipt
    return result(
        task.operation_id, "unknown", "not_observed", "没有回读到原账号、原目标的申请或成员记录。"
    )


@router.post("/companion/poll")
async def poll(
    body: Heartbeat, request: Request, response: Response, session: DbSession, settings: SettingsDep
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    device = await _companion(request, session, settings.actor_id)
    g = grant_of(device)
    if not g:
        return {"task": None}
    g = scrub_expired(device, g)
    if (g.get("client_kind", "windows_uia"), g.get("host_binding")) != (
        body.client_kind,
        body.host_binding,
    ):
        return {"task": None}
    exact = body.receiver == g["receiver"]
    offered = set(body.capabilities) & set(g["actions"]) if exact else set()
    g = {**g, "seen": sorted(offered), "seen_at": time()}
    device.qq_grant = g
    # Paired QQ host itself can prove readiness to resume a paused desktop (never unpause it).
    if exact and offered:
        device.ready, device.last_seen_at = True, utcnow()
    job = g.get("job") or {}
    if (
        device.paused
        or job.get("state") != "offered"
        or job.get("until", 0) <= time()
        or await other_input_busy(session, device.actor_id)
    ):
        return {"task": None}
    task = Assignment.model_validate_json(request.app.state.secret_box.decrypt(job["envelope"]))
    identity = await _identity(session, settings, task, g, pickup=True)
    if not identity or (task.mode == "observe_only" and job["digest"] != identity):
        _finish(
            device,
            g,
            job,
            result(
                task.operation_id, "denied", "grant_revoked", "操作或会话授权已失效；没有派发。"
            ),
        )
        return {"task": None}
    if task.capability_id not in offered:
        return {"task": None}
    from ling.domains.desktop.execution import mark_legacy

    mark_legacy(device, request.headers.get("x-ling-input") == "desktop.v1", job["until"])
    # The answer is delivered once; later authorization/receipt checks need no copy.
    redacted = task.model_copy(
        update={"args": {k: v for k, v in task.args.items() if k != "verification_answer"}}
    )
    device.qq_grant = {
        **g,
        "job": {
            **job,
            "state": "picked",
            "identity": identity,
            "envelope": request.app.state.secret_box.encrypt(redacted.model_dump_json()),
        },
    }
    await session.commit()
    return {"task": task.model_dump(), "valid_seconds": max(0.0, job["until"] - time())}


async def _ticket(body: Ticket, request, session, settings):
    device = await _companion(request, session, settings.actor_id)
    g = grant_of(device)
    job = g.get("job") or {}
    if (
        not g
        or device.paused
        or job.get("operation_id") != body.operation_id
        or job.get("ticket") != body.ticket
        or job.get("state") not in {"picked", "crossed"}
        or job.get("until", 0) <= time()
    ):
        raise HTTPException(409, "设备任务已失效")
    task = Assignment.model_validate_json(request.app.state.secret_box.decrypt(job["envelope"]))
    win = await session.get(Window, g["window_id"])
    if (
        task.operation_id != body.operation_id
        or task.ticket != body.ticket
        or not win
        or win.archived
        or win.contact_unavailable
        or win.subject_id != g["subject_id"]
        or win.actor_id != settings.actor_id
        or win.origin_status != "known"
        or win.origin_scope != "onebot"
        or win.origin_instance_id != g["instance_id"]
        or win.platform_account_ref != task.receiver
        or task.capability_id not in g["actions"]
        or not target_granted(g, task.capability_id, task.target)
    ):
        raise HTTPException(409, "QQ 窗口或授权已变化")
    identity = await _identity(session, settings, task, g)
    if not identity or job.get("identity") != identity:
        crossed = job["state"] == "crossed"
        _finish(
            device,
            g,
            job,
            result(
                task.operation_id,
                "unknown" if crossed else "denied",
                "grant_revoked",
                "权限已变化，不继续或重放。",
            ),
        )
        await session.commit()
        raise HTTPException(409, "原操作授权已失效")
    return device, g, job, task


@router.post("/companion/check")
async def check(body: Ticket, request: Request, session: DbSession, settings: SettingsDep) -> dict:
    device, _, job, _ = await _ticket(body, request, session, settings)
    return {
        "permitted": job["state"] == "picked"
        and not await other_input_busy(session, device.actor_id)
    }


@router.post("/companion/cross")
async def cross(body: Ticket, request: Request, session: DbSession, settings: SettingsDep) -> dict:
    device, g, job, task = await _ticket(body, request, session, settings)
    if (
        job["state"] != "picked"
        or task.mode == "observe_only"
        or task.capability_id in READ_ACTIONS
        or await other_input_busy(session, device.actor_id)
    ):
        return {"permitted": False}
    if task.capability_id in CALL_WRITE:
        if not task.call_session or not task.call_media:
            return {"permitted": False}
        key = call_effect_key(
            request.app.state.secret_box,
            device.actor_id,
            task.receiver,
            task.target,
            task.call_session,
            task.call_media,
            "connected" if task.capability_id == HANG else "incoming",
        )
        if not await claim_call_transition(session, task.operation_id, key):
            return {"permitted": False}
    # A second host/process cannot obtain another irreversible permit for this attempt.
    device.qq_grant = {**g, "job": {**job, "state": "crossed"}}
    await session.commit()
    return {"permitted": True}


@router.post("/companion/report")
async def report(body: Proof, request: Request, session: DbSession, settings: SettingsDep) -> dict:
    device, g, job, task = await _ticket(body, request, session, settings)
    if task.mode == "observe_only":
        receipt = await _reconciled(
            session, task, body, request.app.state.secret_box, job["identity"]
        )
    else:
        receipt = decode(task, body, crossed=job["state"] == "crossed")
        if receipt["evidence_type"] in {"matching_names", "live_call"}:
            from ling.capabilities.qq_state import BoundScope, remember
            from ling.infra.platform_window import split_window_ref

            win = await session.get(Window, g["window_id"])
            parts = split_window_ref(win.connector_window_ref or "") if win else None
            if not win or win.visibility != "subject_private" or not parts or parts[1] != "private":
                raise HTTPException(409, "候选或通话不可跨受众")
            scope = BoundScope(
                win.actor_id,
                parts[0],
                task.receiver,
                win.id,
                g["subject_id"],
                parts[2],
                False,
                win.origin_instance_id or "",
            )
            box = request.app.state.secret_box
            if receipt["evidence_type"] == "matching_names":
                field, kind = (
                    ("group_ref", "found_group")
                    if task.capability_id == GROUP_NAMES
                    else ("person_ref", "found_person")
                )
                hits = []
                for c in body.candidates:
                    r = await remember(
                        session, scope, box, kind=kind, value=c.number, target=parts[2], ttl=300
                    )
                    hits.append(
                        {
                            "display_name": re.sub(r"[0-9]{4,}", "••••", c.name),
                            "number_suffix": c.number[-2:],
                            field: r,
                        }
                    )
                receipt["data"] = {
                    "query": task.target,
                    "candidates": hits,
                    "truncated": body.truncated,
                    "selected": False,
                }
            else:
                call = await remember(
                    session,
                    scope,
                    box,
                    kind="call",
                    target=task.target,
                    ttl=90,
                    value={
                        "record": body.record_ref,
                        "state": body.call_state,
                        "media": body.call_media,
                        "grant_id": g.get("grant_id"),
                        "device": [
                            g["epoch"],
                            g.get("client_kind", "windows_uia"),
                            g.get("host_binding"),
                        ],
                    },
                )
                receipt["data"] = {
                    "call_ref": call,
                    "state": body.call_state,
                    "media": body.call_media,
                }

        if job["state"] == "crossed" and receipt["status"] == "submitted":
            ref = _record_ref(request.app.state.secret_box, task, body)
            if ref:
                receipt["evidence_ref"] = ref
        # The device lease can be replaced as soon as this request commits. The
        # dispatcher may already have disappeared, so persist the proof with the lease.
        if not await action_settlement.settle_action(
            session, task.operation_id, "onebot", receipt, expected=job["identity"]
        ):
            raise HTTPException(409, "原操作已变化，不能登记本次回执")
    private_data = (
        receipt.pop("data", None)
        if receipt["evidence_type"] in {"live_call", "matching_names"}
        else None
    )
    _finish(device, g, job, receipt)
    if private_data is not None:
        done = device.qq_grant
        device.qq_grant = {
            **done,
            "job": {
                **done["job"],
                "read_until": time() + INPUT_LEASE,
                "private_data": request.app.state.secret_box.encrypt(
                    json.dumps(private_data, ensure_ascii=False)
                ),
            },
        }
    await session.commit()
    return {"accepted": True}
