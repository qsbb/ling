"""Account/window-bound product entry for the authenticated desktop companion.

The device row is a single short-lived input lease, NOT an external-effect log.
The caller owns the durable logical operation and its receipts across routes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic, time

from pydantic import ValidationError
from sqlalchemy import select

from connectors.sdk.qq_contract import (
    APPLY,
    ARGUMENTS,
    CALL_WORK,
    CALL_WRITE,
    SEARCH,
    Assignment,
    result,
    target_granted,
    target_of,
)
from connectors.sdk.qq_contract import (
    CLIENT_ACTIONS as CLIENT_ACTIONS,
)
from ling.config import Settings, get_settings
from ling.domains.desktop.service import lock_device
from ling.infra.db import independent_session_scope
from ling.infra.models import DesktopDeviceRow, DesktopTaskRow
from ling.infra.platform_window import split_window_ref
from ling.infra.security import SecretBox, new_id

INPUT_LEASE = 14.0
HEARTBEAT = 10.0
_settings: ContextVar[Settings | None] = ContextVar("qq_execution_settings", default=None)


@contextmanager
def qq_execution_settings(settings: Settings):
    token = _settings.set(settings)
    try:
        yield
    finally:
        _settings.reset(token)


def epoch(device: DesktopDeviceRow) -> str:
    # Not a device credential; re-pairing makes even an uncleared grant invalid.
    return hashlib.sha256(("qq-lease:" + (device.token_hash or "")).encode()).hexdigest()


def grant_of(device: DesktopDeviceRow | None) -> dict:
    if device is None or not device.token_hash:
        return {}
    g = device.qq_grant or {}
    return g if g.get("epoch") == epoch(device) else {}


def busy(device: DesktopDeviceRow) -> bool:
    job = grant_of(device).get("job") or {}
    return job.get("state") in {"picked", "crossed"} and job.get("until", 0) > time()


def scrub_expired(device: DesktopDeviceRow, g: dict) -> dict:
    job = g.get("job") or {}
    if job.get("state") not in {"offered", "picked", "crossed"} or job.get("until", 0) > time():
        return g
    crossed = job["state"] == "crossed"
    outcome = result(
        job["operation_id"],
        "unknown" if crossed else "failed",
        "receipt_missing" if crossed else "expired_before_submit",
        "已越过提交边界但无回执；不重放。" if crossed else "设备任务已失效，未获提交许可。",
    )
    device.qq_grant = {
        **g,
        "job": {
            "state": "finished",
            "operation_id": job["operation_id"],
            "digest": job["digest"],
            "result": outcome,
        },
    }
    return device.qq_grant


def _permits(g, window, receiver, subject_id, connector):
    return bool(
        g
        and window.channel == "onebot"
        and window.origin_scope == "onebot"
        and window.origin_status == "known"
        and window.visibility in {"group_scope", "subject_private"}
        and not window.archived
        and not window.contact_unavailable
        and window.origin_instance_id == g["instance_id"]
        and (split_window_ref(window.connector_window_ref) or ("",))[0] == connector.instance_id
        and window.platform_account_ref == g["receiver"] == receiver
        and window.id == g["window_id"]
        and window.subject_id == g["subject_id"] == subject_id
        and connector.recovery_header_matches(receiver)
    )


def live(g: dict) -> set[str]:
    return (
        set(g.get("actions", [])) & set(g.get("seen", []))
        if g.get("seen_at", 0) > time() - HEARTBEAT
        else set()
    )


async def available_client_actions(*, connector, window, receiver, subject_id, db=None) -> set[str]:
    if db is None:
        async with independent_session_scope() as session:
            return await available_client_actions(
                connector=connector,
                window=window,
                receiver=receiver,
                subject_id=subject_id,
                db=session,
            )
    device = await db.get(DesktopDeviceRow, window.actor_id)
    g = grant_of(device)
    if device is None or device.paused or not _permits(g, window, receiver, subject_id, connector):
        return set()
    return live(g) if window.visibility == "subject_private" else live(g) - CALL_WORK - SEARCH


async def other_input_busy(db, actor_id) -> bool:
    device = await db.get(DesktopDeviceRow, actor_id)
    if device and device.computer_input:
        return True
    return bool(
        await db.scalar(
            select(DesktopTaskRow.id)
            .where(
                DesktopTaskRow.actor_id == actor_id,
                DesktopTaskRow.state == "running",
            )
            .limit(1)
        )
    )


async def apply_to_group(
    *, connector, window, receiver, subject_id, group_number, verification_answer=None, operation_id
) -> dict:
    return await execute_client_action(
        APPLY,
        {
            "group_number": group_number,
            **(
                {"verification_answer": verification_answer}
                if verification_answer is not None
                else {}
            ),
        },
        connector=connector,
        window=window,
        receiver=receiver,
        subject_id=subject_id,
        operation_id=operation_id,
    )


def call_effect_key(box, actor, receiver, target, record, media, before):
    # A call's platform-record id, not an expiring reference, UI label or request id.
    # Exclude local grant, window and host: reauthorization cannot replay the same effect.
    return box.onebot_source_label(
        json.dumps(
            ["qq:call-transition:v1", actor, receiver, target, record, media, before],
            separators=(",", ":"),
        ).encode()
    )


def _read_result(job, box):
    r = job["result"]
    if job.get("private_data") and job.get("read_until", 0) > time():
        return {**r, "data": json.loads(box.decrypt(job["private_data"]))}
    return r


async def execute_client_action(
    capability_id, arguments, *, connector, window, receiver, subject_id, operation_id
) -> dict:
    op = operation_id
    if capability_id not in ARGUMENTS:
        return result(op, "unsupported", "no_such_capability", "没有这个客户端动作。")
    try:
        args = ARGUMENTS[capability_id][1].model_validate(arguments).model_dump(exclude_none=True)
        target = target_of(args)
        if not isinstance(target, str):
            return result(op, "denied", "invalid_arguments", "缺少准确目标。")
        task = Assignment(
            operation_id=op,
            capability_id=capability_id,
            receiver=receiver,
            target=target,
            args=args,
            ticket=new_id("ui"),
        )
    except ValidationError:
        return result(op, "denied", "invalid_arguments", "参数不符合此动作合同。")
    async with independent_session_scope() as db:
        device = await lock_device(db, window.actor_id)
        g = grant_of(device)
        if not g or device is None:
            return result(
                op, "unsupported", "no_paired_qq_grant", "需要配对并单独授权能回读 QQ 的客户端。"
            )
        if (
            device.paused
            or not _permits(g, window, receiver, subject_id, connector)
            or capability_id not in g["actions"]
            or not target_granted(g, capability_id, target)
            or (capability_id in CALL_WORK | SEARCH and window.visibility != "subject_private")
        ):
            return result(
                op, "denied", "scope_changed", "设备已暂停，或账号、窗口、动作或目标未获授权。"
            )
        box = SecretBox(_settings.get() or get_settings())
        digest = box.onebot_source_label(
            json.dumps(
                [capability_id, args, window.id, op], sort_keys=True, separators=(",", ":")
            ).encode()
        )
        job = g.get("job") or {}
        if job.get("operation_id") == op:
            if job["digest"] != digest:
                return result(op, "denied", "operation_collision", "操作引用与原目标不一致。")
            if job.get("result"):
                return _read_result(job, box)
            # Never reassign; a second caller may only observe the first attempt.
        else:
            if capability_id not in live(g):
                return result(
                    op,
                    "unsupported",
                    "no_live_qq_surface",
                    "没有同账号、可回读该动作的在线 QQ 客户端。",
                )
            if (
                job.get("state") in {"offered", "picked", "crossed"}
                and job.get("until", 0) > time()
                or await other_input_busy(db, window.actor_id)
            ):
                return result(
                    op, "failed", "input_busy", "受控设备正在执行别的操作；当前动作未提交。"
                )
            if capability_id in CALL_WRITE:
                from ling.capabilities.qq_execution import scope_for
                from ling.capabilities.qq_state import ScopeError, get_ref

                try:
                    native, _ = await get_ref(
                        db,
                        scope_for(connector, window, receiver, subject_id),
                        box,
                        args["call_ref"],
                        {"call"},
                        target=target,
                    )
                except ScopeError:
                    return result(
                        op,
                        "denied",
                        "call_stale",
                        "原通话已过期、已有人处理，或不属于当前账号与窗口。",
                    )
                if (
                    native.get("device")
                    != [g["epoch"], g.get("client_kind", "windows_uia"), g.get("host_binding")]
                    or native.get("grant_id") != g.get("grant_id")
                    or native["state"]
                    != ("connected" if capability_id == "qq.call.hang_up" else "incoming")
                ):
                    return result(op, "denied", "call_changed", "原设备授权或通话状态已变化。")
                try:
                    await get_ref(
                        db,
                        scope_for(connector, window, receiver, subject_id),
                        box,
                        args["call_ref"],
                        {"call"},
                        target=target,
                        claim=op,
                    )
                except ScopeError:
                    return result(op, "denied", "call_stale", "原会话不存在或已处理。")
                task = task.model_copy(
                    update={"call_session": native["record"], "call_media": native["media"]}
                )
            g = {
                **g,
                "job": {
                    "operation_id": op,
                    "digest": digest,
                    "ticket": task.ticket,
                    "envelope": box.encrypt(task.model_dump_json()),
                    "state": "offered",
                    "until": time() + INPUT_LEASE,
                },
            }
            device.qq_grant = g
    deadline = monotonic() + INPUT_LEASE
    while monotonic() < deadline:
        await asyncio.sleep(0.18)
        async with independent_session_scope() as db:
            device = await db.get(DesktopDeviceRow, window.actor_id)
            job = grant_of(device).get("job") or {}
            if job.get("operation_id") != op:
                break
            if job.get("result"):
                return _read_result(job, box)
            if job.get("until", 0) <= time():
                break
    async with independent_session_scope() as db:
        device = await lock_device(db, window.actor_id)
        if device is not None:
            job = scrub_expired(device, grant_of(device)).get("job") or {}
            if job.get("operation_id") == op and job.get("result"):
                return _read_result(job, box)
    return result(op, "unknown", "receipt_missing", "未取得最终回执，不重复派发。")
