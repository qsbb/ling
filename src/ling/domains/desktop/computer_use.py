"""Computer use authority and durable state. All writes hold the actor's device row."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from typing import Literal, NoReturn
from urllib.parse import urlsplit

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts import computer_use as c
from ling.contracts.errors import LingError
from ling.contracts.v1 import ErrorCode
from ling.domains.desktop.service import HEARTBEAT_TTL
from ling.infra.computer_use import ComputerGrant as Grant
from ling.infra.computer_use import ComputerRun as Run
from ling.infra.computer_use import ComputerStep as Step
from ling.infra.models import DesktopDeviceRow as Device
from ling.infra.models import IdempotencyKey, OutboxEvent, utcnow
from ling.infra.security import SecretBox, new_id
from ling.ports.computer_use import ComputerRequest
from ling.ports.config import EffectiveConfig

ACTION = "life.action"
VISION = "perception.vision"


def reject(reason: str, message: str) -> NoReturn:
    raise LingError(ErrorCode.conflict, message, detail=reason, status_code=409)


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def destination(cfg: EffectiveConfig, profile: str) -> c.Destination | None:
    target = cfg.resolve_profile(profile)
    if not target.usable or not target.provider_id or not target.model_id:
        return None
    provider = cfg.providers.get(target.provider_id)
    if not provider or not provider.enabled or (provider.kind == "fake" and not cfg.test_mode):
        return None
    # Pin actual identity and route, never relay a URL containing path/query credentials to the UI.
    key = digest([profile, provider.kind, provider.provider_id, provider.base_url, target.model_id])
    host = urlsplit(provider.base_url or "").hostname
    label = f"{target.provider_id} / {target.model_id}"
    return c.Destination(key=key, label=label + (f" · {host}" if host else ""))


def online(device: Device, now: datetime) -> bool:
    link = device.computer_link or {}
    return bool(
        device.token_hash
        and link.get("connected")
        and link["seen"] > (now - HEARTBEAT_TTL).timestamp()
    )


def grant_problem(
    device: Device, grant: Grant, now: datetime, cfg: EffectiveConfig | None = None
) -> str:
    if (
        device.actor_id != grant.actor_id
        or not device.token_hash
        or grant.pairing_rev != device.pairing_rev
    ):
        return "pairing_changed"
    if grant.revoked_at:
        return "revoked"
    if grant.expires_at and grant.expires_at <= now:
        return "expired"
    if not online(device, now):
        return "offline"
    link = device.computer_link or {}
    if link["scope"] != grant.policy["scope"]:
        return "scope_changed"
    if cfg is not None:
        action = destination(cfg, ACTION)
        if not action or action.key != grant.policy["action_model"]:
            return "model_changed"
        if grant.policy["vision_model"]:
            vision = destination(cfg, VISION)
            if not vision or vision.key != grant.policy["vision_model"]:
                return "model_changed"
        if not cfg.dialogue.tools_enabled:
            return "tools_disabled"
    if device.paused:
        return "paused"
    if link["taken"]:
        return "taken"
    if not link["ready"]:
        return "unavailable"
    return ""


def grant_view(device: Device, grant: Grant, now: datetime, cfg: EffectiveConfig) -> c.GrantView:
    policy = grant.policy
    reason = grant_problem(device, grant, now, cfg)
    return c.GrantView(
        id=grant.id,
        revision=grant.revision,
        scope=policy["scope"],
        mode=policy["mode"],
        purposes=policy["purposes"],
        confirm_input=policy["confirm_input"],
        pixels=bool(policy["vision_model"]),
        expires_at=grant.expires_at,
        remember_until=policy.get("remember_until"),
        available=not reason,
        reason=reason,
    )


async def grants(db: AsyncSession, device: Device) -> list[Grant]:
    return list(
        await db.scalars(
            select(Grant)
            .where(
                Grant.actor_id == device.actor_id,
                Grant.revoked_at.is_(None),
                Grant.pairing_rev == device.pairing_rev,
            )
            .order_by(Grant.id)
        )
    )


def transition(run: Run, state: str, reason: str = "") -> None:
    run.state, run.reason = state, reason
    run.revision += 1
    run.updated_at = utcnow()


def terminal(run: Run) -> bool:
    return run.state in ("stopping", "ended")


def emit(db: AsyncSession, run: Run) -> None:
    if run.source == "life":
        db.add(
            OutboxEvent(
                id=new_id("cu"),
                topic="computer.progress",
                payload={"run_id": run.id, "seq": run.seq, "revision": run.revision},
            )
        )


def end(db: AsyncSession, run: Run, reason: str, outcome: str = "") -> None:
    if run.state == "ended":
        return
    transition(run, "ended", reason)
    run.decision = None
    run.outcome = outcome or ("unresolved" if run.evidence.get("uncertain") else "incomplete")
    # A work item owns its manuscript. The copy used by the live link is dispensable.
    if run.source != "manual":
        run.sealed = ""
    emit(db, run)


def owns_input(device: Device, run: Run) -> bool:
    return (device.computer_input or {}).get("run_id") == run.id


async def interrupt(
    db: AsyncSession, device: Device, run: Run, reason: str, *, pause=False
) -> None:
    if terminal(run):
        return
    now = utcnow()
    run.decision = None
    if run.seq:
        last = await db.scalar(select(Step).where(Step.run_id == run.id, Step.seq == run.seq))
        if last and last.phase == "prepared":
            settle_step(last, "not_called", "not_called", now)
    link = device.computer_link or {}
    watching = link.get("observing")
    if watching and watching["run_id"] == run.id:
        # Stopping new dispatch does not prove a local call or upload has drained.
        run.evidence = {**run.evidence, "release_watch": watching["watch_id"]}
        device.computer_link = {**link, "observing": {**watching, "interrupted": True}}
    if pause and reason in {
        "taken",
        "task_paused",
        "owner_paused",
        "connection_lost",
        "unavailable",
    }:
        # The application may now have edits from another writer in its undo stack.
        run.evidence = {**run.evidence, "shared_history": True}
    issued = owns_input(device, run)
    if issued:
        # The previous observation says nothing about a call already permitted.
        run.evidence = {**run.evidence, "uncertain": True}
    if pause:
        transition(run, "paused", reason)
    elif issued:
        transition(run, "stopping", reason)
    else:
        end(db, run, reason)


async def forget_readings(
    db: AsyncSession,
    actor: str,
    *,
    grant_id: str | None = None,
    expired: datetime | None = None,
    activity_id: str | None = None,
) -> None:
    query = update(Run).where(
        Run.actor_id == actor, Run.source == "life", Run.state == "ended", Run.sealed != ""
    )
    if grant_id:
        query = query.where(Run.grant_id == grant_id)
    if activity_id:
        query = query.where(Run.binding["activity_id"].as_string() == activity_id)
    if expired:
        query = query.where(Run.evidence["reading_until"].as_float() <= expired.timestamp())
    await db.execute(query.values(sealed="").execution_options(synchronize_session="fetch"))


async def invalidate(
    db: AsyncSession, device: Device, reason: str, *, grant_id: str | None = None
) -> None:
    query = select(Run).where(Run.actor_id == device.actor_id, Run.state != "ended")
    if grant_id:
        query = query.where(Run.grant_id == grant_id)
    for run in await db.scalars(query):
        await interrupt(db, device, run, reason, pause=reason == "owner_paused")
        if reason in {"revoked", "pairing_changed", "grant_changed"}:
            run.sealed = ""
    if reason in {"revoked", "pairing_changed", "grant_changed"}:
        await forget_readings(db, device.actor_id, grant_id=grant_id)
    if reason == "pairing_changed":
        for grant in await grants(db, device):
            grant.revoked_at = utcnow()
            grant.revision += 1
        device.pairing_rev += 1
        device.computer_epoch += 1
        device.computer_link = None
        # An earlier in-flight call cannot be declared unsuccessful by a re-pair.
        # The new companion has to confirm local handover before another writer.


async def put_grant(
    db: AsyncSession,
    device: Device,
    owner: str,
    key: str,
    req: c.GrantRequest,
    cfg: EffectiveConfig,
) -> Grant:
    now = utcnow()
    grant = await db.get(Grant, key)
    if (grant is None and req.expected_revision != 0) or (
        grant
        and (
            grant.actor_id != device.actor_id
            or grant.owner != owner
            or grant.revoked_at
            or grant.revision != req.expected_revision
            or grant.pairing_rev != device.pairing_rev
        )
    ):
        reject("grant_changed", "授权已更新或收回，请重新选择")
    if not online(device, now):
        reject("offline", "请启动支持电脑操作的伴生端")
    scope = c.Scope.model_validate((device.computer_link or {})["scope"])
    if scope.scope_ref != req.scope_ref:
        reject("scope_changed", "请重新选择本机共享对象")
    if req.expires_at and req.expires_at <= now:
        reject("expired", "授权时间已过")
    if req.remember_until:
        if (
            scope.kind == "field"
            or not cfg.memory.max_injected_memories
            or cfg.memory.records_on_request
        ):
            reject("reading_disabled", "当前范围或记忆设置不支持保留电脑观察")
        if not now < req.remember_until <= now + timedelta(days=cfg.memory.max_retention_days):
            reject("reading_deadline", "请选择记忆保留期内的未来时间")
    if (
        (req.mode == "field" and (scope.kind != "field" or "set_value" not in scope.actions))
        or (req.mode == "operate" and (scope.kind == "field" or not scope.actions))
        or (req.vision_model and not scope.pixels)
        or ("work" in req.purposes and req.mode == "read" and scope.kind == "field")
    ):
        reject(
            "cannot_constrain_effect", "此共享对象不支持选定操作。交付稿件请在本机选定固定编辑区"
        )
    action = destination(cfg, ACTION)
    vision = destination(cfg, VISION)
    if (
        not action
        or action.key != req.action_model
        or (req.vision_model and (not vision or vision.key != req.vision_model))
    ):
        reject("model_changed", "模型设置已变，请核对当前的接收方")
    if not grant:
        grant = Grant(
            id=key,
            actor_id=device.actor_id,
            owner=owner,
            pairing_rev=device.pairing_rev,
            scope_ref=req.scope_ref,
            revision=0,
        )
        db.add(grant)
    else:
        await invalidate(db, device, "grant_changed", grant_id=key)
    grant.revision += 1
    grant.scope_ref = req.scope_ref
    grant.expires_at = req.expires_at
    grant.policy = {
        **req.model_dump(mode="json", exclude={"expected_revision", "expires_at"}),
        "scope": scope.model_dump(mode="json", exclude_none=True),
    }
    await db.flush()
    return grant


async def revoke(db: AsyncSession, device: Device, owner: str, key: str) -> None:
    grant = await db.get(Grant, key)
    if (
        grant
        and grant.actor_id == device.actor_id
        and grant.owner == owner
        and not grant.revoked_at
    ):
        grant.revoked_at = utcnow()
        grant.revision += 1
        await invalidate(db, device, "revoked", grant_id=key)


def unseal(box: SecretBox, run: Run) -> dict:
    return json.loads(box.decrypt(run.sealed)) if run.sealed else {}


def work_check(policy: dict) -> c.Check:
    """A fixed field only warrants a readback. A general commission needs an owner review."""
    if policy["mode"] == "field":
        return "value"
    if policy["mode"] == "operate" and policy["scope"].get("artifact"):
        return "artifact"
    return "review"


def purpose(source: str, binding: dict) -> str:
    # A role's own long-running work cannot borrow permission from a commission.
    return "life" if source == "work" and binding.get("kind") == "life" else source


async def start(
    db: AsyncSession,
    device: Device,
    box: SecretBox,
    cfg: EffectiveConfig,
    req: ComputerRequest,
    gate: str | None,
) -> Run:
    now = utcnow()
    key = digest([req.source, req.binding.get("owner"), req.request_id])
    # Use the application's protected label, not a plaintext content hash for short private goals.
    fingerprint = box.computer_label(
        json.dumps(
            [req.grant_id, req.grant_revision, req.goal, req.check, req.value, req.binding],
            sort_keys=True,
            ensure_ascii=False,
        ).encode()
    )
    old = await db.scalar(
        select(Run).where(Run.actor_id == device.actor_id, Run.request_key == key)
    )
    if old:
        if old.request_digest != fingerprint:
            reject("request_id_conflict", "这个编号已用于另一项电脑任务")
        return old
    grant = await db.get(Grant, req.grant_id)
    if not grant or grant.actor_id != device.actor_id or grant.revision != req.grant_revision:
        reject("grant_changed", "需要当前任务的有效授权")
    if purpose(req.source, req.binding) not in grant.policy["purposes"] or (
        req.source == "manual" and grant.owner != req.binding.get("owner")
    ):
        reject("wrong_source", "此授权未开放给本次用途")
    if problem := grant_problem(device, grant, now, cfg):
        reject(problem, "当前电脑范围或授权不可用，请检查设备与模型设置")
    if gate is None:
        reject("emergency_stop", "工具已暂停，无法开始")
    mode = grant.policy["mode"]
    if (
        (req.check == "value") != (req.value is not None)
        or (
            req.binding.get("review_sources")
            and (
                req.source != "manual"
                or req.check != "review"
                or grant.policy["scope"]["kind"] == "field"
            )
        )
        or (req.check == "value" and mode != "field")
        or (req.check == "copy" and (mode != "operate" or not grant.policy["scope"]["verify_copy"]))
        or (
            req.check == "artifact"
            and (
                mode != "operate"
                or not grant.policy["scope"].get("artifact")
                or (device.computer_link or {}).get("version") != "computer.v2"
            )
        )
        or (
            req.source == "work"
            and (
                req.check != work_check(grant.policy)
                or (
                    req.check != "value"
                    and (
                        req.binding.get("kind") not in {"owner", "chat"}
                        or req.binding.get("check") != req.check
                    )
                )
            )
        )
    ):
        reject("wrong_check", "已选范围无法核对此结果")
    deadlines = [t for t in (grant.expires_at, req.until) if t]
    if deadlines and min(deadlines) <= now:
        reject("expired", "本次使用已到期")
    run = Run(
        id=new_id("cu"),
        actor_id=device.actor_id,
        grant_id=grant.id,
        grant_revision=grant.revision,
        request_key=key,
        request_digest=fingerprint,
        source=req.source,
        binding=req.binding,
        gate=gate,
        sealed=box.encrypt(json.dumps({"goal": req.goal, "value": req.value}, ensure_ascii=False)),
        check=req.check,
        state="queued",
        expires_at=min(deadlines) if deadlines else None,
        created_at=now,
        updated_at=now,
    )
    db.add(run)
    await db.flush()
    return run


def artifact_view(run: Run, grant: Grant) -> c.ArtifactView:
    facts = run.evidence.get("artifact", {})
    pending = run.decision or {}
    state = "pending"
    if run.evidence.get("accepted_version"):
        state = "accepted"
    elif pending.get("kind") == "review":
        state = "rechecking" if pending.get("approved") else "waiting"
    return c.ArtifactView.model_validate(
        {
            "format": grant.policy["scope"]["artifact"],
            "original": facts.get("original", "pending"),
            "output": facts.get("output", "pending"),
            "region": facts.get("region"),
            "version": facts.get("version", 0),
            "review": state,
            "saved": run.evidence.get("saved") if state == "accepted" else None,
        }
    )


def describe(run: Run) -> str:
    if run.evidence.get("accepted_version"):
        return "已复核验收时的文件版本与原件" + (
            "，上一步输入的实际影响仍未知" if run.evidence.get("uncertain") else ""
        )
    if run.outcome == "already_satisfied":
        return "核对时目标已经满足，未重复操作"
    if run.evidence.get("uncertain"):
        return "上一步可能已生效，尚待核实"
    return {
        "value_matches": "已核对选定编辑区，内容一致",
        "copy_created": "已核对指定位置出现新的非空副本，未核对内容",
        "accepted": "所有者已核对结果",
        "control_changed": "已观察到目标控件变化",
        "scene_changed": "已观察到目标画面变化",
        "observed": "已读取获准范围内的界面",
        "unchanged": "暂未观察到预期变化",
        "partial": "只完成了部分输入",
    }.get(run.evidence.get("proof", ""), "尚未取得可核实结果")


def release_status(device: Device | None, run: Run) -> str | None:
    watch = run.evidence.get("release_watch")
    if not watch:
        return None
    if device and online(device, utcnow()):
        live = (device.computer_link or {}).get("observing", {})
        if live.get("watch_id") == watch and live["run_id"] == run.id:
            return "pending"
    return "unconfirmed"


def wants_sources(run: Run) -> bool:
    return (
        run.source == "manual"
        and run.check == "review"
        and run.binding.get("review_sources") is True
    )


def view(
    box: SecretBox,
    run: Run,
    grant: Grant | None,
    *,
    device: Device | None = None,
    visible: bool = True,
    focused: bool = False,
) -> c.RunView:
    available = bool(
        visible
        and grant
        and grant.revision == run.grant_revision
        and not grant.revoked_at
        and (not grant.expires_at or grant.expires_at > utcnow())
    )
    goal = {"manual": "手动任务", "life": "自主活动", "work": "事项稿件"}.get(
        run.source, "电脑任务"
    )
    commission = run.source == "work" and run.check != "value"
    if commission:
        goal = "事项委托"
    preview = None
    if available:
        if run.source == "manual" and run.sealed:
            goal = unseal(box, run)["goal"]
        # Questions and input previews can quote the same window text as a report.
        if (
            run.decision
            and not run.decision.get("approved")
            and (focused or not (commission or wants_sources(run)))
        ):
            if commission and run.sealed:
                goal = unseal(box, run)["goal"]
            preview = c.DecisionView.model_validate_json(box.decrypt(run.decision["preview"]))
    return c.RunView.model_validate(
        dict(
            id=run.id,
            grant_id=run.grant_id,
            source=run.source,
            goal=goal,
            scope=grant.policy["scope"]["label"] if available and grant else "原共享范围",
            check=run.check,
            state=run.state,
            reason=run.reason,
            outcome=run.outcome,
            revision=run.revision,
            goal_rev=run.evidence.get("goal_rev", 1),
            review_sources=wants_sources(run),
            artifact=artifact_view(run, grant)
            if available and grant and run.check == "artifact"
            else None,
            release=release_status(device, run),
            previous_action=run.evidence.get("previous_action")
            if available and run.source == "manual"
            else None,
            seq=run.seq,
            summary=describe(run),
            decision=preview,
            created_at=run.created_at,
            updated_at=run.updated_at,
        )
    )


def decision(
    box: SecretBox,
    run: Run,
    kind: Literal["input", "review", "uncertain", "question"],
    *,
    target: str,
    action: str = "",
    detail: str = "",
    text: str | None = None,
    pointer: c.PointerPreview | None = None,
    report: c.ReviewReport | None = None,
    pending: dict | None = None,
) -> None:
    key = new_id("decision")
    preview = c.DecisionView(
        id=key,
        kind=kind,
        target=target,
        action=action,
        detail=detail,
        text=text,
        pointer=pointer,
        report=report,
    )
    run.decision = {
        "id": key,
        "kind": kind,
        "preview": box.encrypt(preview.model_dump_json()),
        "pending": box.encrypt(json.dumps(pending)) if pending else None,
        "conflict": (pending or {}).get("conflict"),
    }
    transition(run, "waiting", kind)


async def command(
    db: AsyncSession, device: Device, run: Run, cmd: c.Command, *, problem: str = ""
) -> None:
    key = digest([run.id, str(cmd.command_id)])
    signature = digest(cmd.model_dump(mode="json"))
    existing = await db.get(IdempotencyKey, key)
    if existing:
        if existing.result_ref != signature:
            reject("request_id_conflict", "命令编号已用过")
        return
    if cmd.kind not in {"stop", "pause"}:
        if run.revision != cmd.expected_revision or terminal(run):
            reject("run_changed", "任务已改变，请刷新后再决定")
        if problem and cmd.kind != "reject":
            reject(problem, "设备或原授权不可用")
    if cmd.kind == "stop":
        await interrupt(db, device, run, "stopped")
    elif cmd.kind == "pause":
        if run.state != "paused":
            await interrupt(db, device, run, "task_paused", pause=True)
    elif cmd.kind == "resume":
        if run.state != "paused" or owns_input(device, run):
            reject("not_released", "请确认本机已交还控制")
        transition(run, "queued")
    else:
        item = run.decision
        if (
            not item
            or item["id"] != cmd.decision_id
            or item.get("approved")
            or run.state != "waiting"
        ):
            reject("decision_changed", "确认请求已过期")
        if cmd.kind == "reject":
            end(db, run, "rejected")
        elif item["kind"] == "question":
            reject("answer_required", "请回复这个问题，或修改任务目标")
        elif item["kind"] == "review" and run.check != "artifact":
            run.evidence = {**run.evidence, "proof": "accepted", "acceptance": item["id"]}
            end(db, run, "reviewed", "achieved")
        elif item["kind"] == "uncertain":
            # Consent to retry after local inspection does not retroactively verify the first effect.
            run.evidence = {
                **run.evidence,
                "uncertain": False,
                "reviewed": run.seq,
                "acknowledged": item.get("conflict"),
            }
            run.decision = None
            transition(run, "queued")
        else:
            run.decision = {**item, "approved": True}
            transition(run, "queued")
    db.add(IdempotencyKey(id=key, scope="computer.command", key=key, result_ref=signature))


def settle_step(step: Step, dispatch: str, effect: str, now: datetime) -> None:
    step.phase, step.dispatch, step.effect = "settled", dispatch, effect
    step.updated_at = now
