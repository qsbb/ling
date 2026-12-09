"""Owner grants and paired-companion transport for narrow, typed QQ UI actions."""

from __future__ import annotations

import json
import re
from time import time

from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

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
    CALL_WORK,
    CALL_WRITE,
    GROUP_NAMES,
    HANG,
    OUTCOMES,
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
from ling.domains.desktop.service import lock_device
from ling.infra.models import DeliveryReceiptRow, IdempotencyKey, Operation, Window, utcnow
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
        or (set(body.actions) & (CALL_WORK | SEARCH) and win.visibility != "subject_private")
        or (set(body.actions) & SEARCH and not body.search_names)
        or (set(body.actions) - SEARCH and not body.targets)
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


async def _authorized(db, settings, task, g):
    from ling.kernel.channel_actions import valid_device_operation

    if task.capability_id in SEARCH | CALL_WORK:
        op = await db.get(Operation, task.operation_id)
        if not op or op.payload.get("source") != g["window_id"]:
            return False
    return await valid_device_operation(
        db,
        settings,
        operation_id=task.operation_id,
        window_id=g["window_id"],
        subject_id=g["subject_id"],
        tool_id=task.capability_id.replace(".", "_"),
        reconciliation=task.mode == "observe_only",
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
    from ling.kernel.channel_actions import digest

    device = _require_pairing(await lock_device(session, settings.actor_id))
    g = grant_of(device)
    if device.paused or not g or body.group_number not in g["targets"] or APPLY not in live(g):
        raise HTTPException(409, "同账号的目标或客户端当前不可观察")
    op = await session.get(Operation, body.operation_id)
    if (
        not op
        or op.state not in {"submitted", "unknown"}
        or op.payload.get("apply_key") != digest(["onebot", g["receiver"], body.group_number])
    ):
        raise HTTPException(409, "只能核对原账号与原群的待定申请")
    task = Assignment(
        operation_id=body.operation_id,
        capability_id=APPLY,
        args={"group_number": body.group_number},
        receiver=g["receiver"],
        target=body.group_number,
        ticket=new_id("ui"),
        mode="observe_only",
    )
    if not await _authorized(session, settings, task, g):
        raise HTTPException(409, "原操作不再获准")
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
            "digest": op.payload["digest"],
            "ticket": task.ticket,
            "envelope": request.app.state.secret_box.encrypt(task.model_dump_json()),
            "state": "offered",
            "until": time() + INPUT_LEASE,
        },
    }
    return {"state": "observation_requested", "operation_id": op.id, "can_submit": False}


def _record_ref(box, task, proof):
    # Native correlation ids are never shown to the model or persisted in clear.
    if not proof.record_ref:
        return None
    return "qqr_" + box.onebot_source_label(
        json.dumps([task.receiver, task.target, proof.record_ref]).encode()
    )


async def _reconciled(session, task, proof, box):
    from ling.kernel.channel_actions import digest

    code = proof.code
    entry = OUTCOMES.get(code)
    if (
        task.target != proof.target
        or task.receiver != proof.receiver
        or not entry
        or code
        not in {
            "group_pending",
            "already_member",
            "member_confirmed",
            "application_approved",
            "application_rejected",
            "application_expired",
        }
    ):
        return result(
            task.operation_id,
            "unknown",
            "not_observed",
            "没有回读到原账号、原目标的申请或成员记录。",
        )
    op = await session.scalar(
        select(Operation).where(Operation.id == task.operation_id).with_for_update()
    )
    if not op or op.state not in {"submitted", "unknown"}:
        return result(task.operation_id, "unknown", "state_changed", "原操作已变化；本次没有改写。")
    ref = _record_ref(box, task, proof)
    same = bool(ref and ref == (op.payload or {}).get("evidence_ref"))
    state, kind = entry.status, "correlated_" + code
    if same and code == "already_member":
        state = "succeeded"  # exact original native record id and current membership
    if not same:
        state, kind = "observed", "uncorrelated_" + code
    summary = (
        entry.summary
        if same
        else "已在当前账号核对目标状态，但不能归因于 Ling 的原申请。" + entry.summary
    )
    receipt_id = "ui_" + digest([op.id, kind, ref])[:32]
    if not await session.get(DeliveryReceiptRow, receipt_id):
        session.add(
            DeliveryReceiptRow(
                id=receipt_id,
                operation_id=op.id,
                channel="onebot",
                state=state,
                action_evidence={
                    "evidence_type": kind,
                    "safe_summary": summary,
                    **({"evidence_ref": ref} if same else {}),
                },
            )
        )
    if same:
        op.state, op.detail = state, summary
        op.payload = {**op.payload, "evidence_type": kind}
        from ling.kernel.channel_actions import enqueue_activity_receipt

        await enqueue_activity_receipt(session, op)
    return result(op.id, state, kind, summary)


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
    if not await _authorized(session, settings, task, g):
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
    if task.mode == "execute":
        from ling.kernel.channel_actions import binding, digest

        op = await session.get(Operation, task.operation_id)
        win = await session.get(Window, g["window_id"])
        if (
            not op
            or not win
            or op.payload.get("digest")
            != digest([task.capability_id.replace(".", "_"), binding(win), task.args])
        ):
            _finish(
                device,
                g,
                job,
                result(
                    task.operation_id, "denied", "proposal_changed", "设备任务与已批准参数不一致。"
                ),
            )
            return {"task": None}
    # The answer is delivered once; later authorization/receipt checks need no copy.
    redacted = task.model_copy(
        update={"args": {k: v for k, v in task.args.items() if k != "verification_answer"}}
    )
    device.qq_grant = {
        **g,
        "job": {
            **job,
            "state": "picked",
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
        not win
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
    if not await _authorized(session, settings, task, g):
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
        won = await session.scalar(
            insert(IdempotencyKey)
            .values(
                id=new_id("idem"),
                scope="qq_native_call_transition",
                key=key,
                result_ref=task.operation_id,
            )
            .on_conflict_do_nothing(index_elements=["scope", "key"])
            .returning(IdempotencyKey.id)
        )
        if not won:
            return {"permitted": False}
    # A second host/process cannot obtain another irreversible permit for this attempt.
    device.qq_grant = {**g, "job": {**job, "state": "crossed"}}
    await session.commit()
    return {"permitted": True}


@router.post("/companion/report")
async def report(body: Proof, request: Request, session: DbSession, settings: SettingsDep) -> dict:
    device, g, job, task = await _ticket(body, request, session, settings)
    if task.mode == "observe_only":
        receipt = await _reconciled(session, task, body, request.app.state.secret_box)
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
