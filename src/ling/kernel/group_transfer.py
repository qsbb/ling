"""An operator moves one group's participation without moving a private route or a receipt."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities.channels import connector_for_instance
from ling.contracts.errors import LingError, not_found
from ling.contracts.v1 import ErrorCode
from ling.domains.conversation.group_directory import directory
from ling.domains.conversation.service import _platform_unread
from ling.domains.identity.service import IdentityService
from ling.infra import group_identity, group_routing
from ling.infra.models import (
    ActorAccount,
    ConnectorConfigHead,
    ConnectorInstance,
    DeliveryReceiptRow,
    GroupArrival,
    GroupIdentity,
    GroupSource,
    GroupTransfer,
    Message,
    OneBotConnection,
    OneBotEffectAttempt,
    OneBotRecoveryReceiver,
    Operation,
    Window,
    utcnow,
)
from ling.infra.onebot_identity import account_digest
from ling.kernel import onebot_readiness
from ling.kernel.qq_verification import configured_receiver
from ling.settings.connector_overrides import current_access_snapshot, resolve_field_values

PENDING = ("preparing", "offline", "paused")


def conflict(reason: str = "接入或群来源已变化，请重新核对") -> LingError:
    return LingError(ErrorCode.conflict, reason, status_code=409)


async def choices(db: AsyncSession, actor: str, subject: str, instance: str) -> dict:
    slots = list(await db.scalars(select(ConnectorInstance).where(
        ConnectorInstance.scope == "onebot", ConnectorInstance.deleted_at.is_(None),
    ).order_by(ConnectorInstance.instance_id)))
    if instance not in {row.instance_id for row in slots}:
        raise not_found("未找到接入")
    groups = await db.scalars(group_identity.current_sources().where(
        GroupIdentity.actor_id == actor, GroupIdentity.namespace == "qq",
        Window.subject_id == subject, Window.archived.is_(False), GroupSource.instance == instance,
        GroupSource.evidence == "native", GroupSource.excluded.is_(False),
    ).order_by(GroupIdentity.external_id))
    return {
        "instances": [dict(instance=s.instance_id, name=s.display_name, enabled=s.enabled) for s in slots],
        "groups": [dict(id=g.id, number=g.external_id, state=(g.settings or {}).get("handover", {}).get("state"))
                   for g in groups.unique()],
    }


def picked(entries: list[group_identity.Route], instance: str) -> group_identity.Route | None:
    items = [r for r in entries if r.source.instance == instance and r.source.evidence == "native"
             and not r.source.excluded and r.source.through_sequence is None and r.window.trusted_instance_key
             and not r.window.origin_manually_bound and not r.window.historical_parent_id]
    if len(items) > 1:
        raise conflict("同一实例有多个接收来源，请先核对群来源")
    return items[0] if items else None


async def receiver(db: AsyncSession, app: Any, subject: str, instance: str, source: group_identity.Route | None,
                   group: GroupIdentity) -> dict:
    actor = app.state.settings.actor_id
    slot = await db.get(ConnectorInstance, ("onebot", instance), populate_existing=True)
    if not slot or slot.deleted_at:
        raise not_found("接入已不存在")
    head = await db.get(ConnectorConfigHead, ("onebot", instance), populate_existing=True)
    gen = head.generation if head else 0
    if head and head.candidate_revision_id:
        raise conflict("配置正在切换，请等生效后重新核对")
    connector = connector_for_instance(app, "onebot", instance)
    expected = configured_receiver(app, connector, instance)
    saved = await resolve_field_values(db, scope="onebot", instance_id=instance, settings=app.state.settings)
    account = saved.text("LING_ONEBOT_SELF_ID") or (expected.account if expected else None)
    namespace = saved.text("LING_ONEBOT_INSTANCE_ID")
    if expected and not (head and head.active_revision_id):
        namespace = expected.namespace
    if source and not expected and not (head and head.active_revision_id):
        account = account or source.source.receiver
        namespace = source.source.reference.split(":", 1)[0]
    if (not account or not account.isascii() or not account.isdecimal() or not namespace
            or (expected and (account, namespace, gen) != (expected.account, expected.namespace, expected.generation))
            or (source and (source.source.receiver != account
                            or source.source.reference != f"{namespace}:group:{group.external_id}"))):
        raise conflict("请为独立实例配置并核对原始接收账号、命名空间和生效版本")
    binding = await db.get(OneBotRecoveryReceiver, (actor, instance), populate_existing=True)
    verified = await db.scalar(select(ActorAccount.id).where(
        ActorAccount.connector_instance == namespace, ActorAccount.subject_id == subject,
        ActorAccount.proof.in_(IdentityService.PROVEN_LEVELS), ActorAccount.revoked_at.is_(None),
        ActorAccount.private_route["instance"].as_string() == instance,
        ActorAccount.private_route["receiver"].as_string() == account,
        ActorAccount.private_route["subject"].as_string() == subject,
    ).limit(1))
    status = getattr(connector, "ws_transport", None)
    current = getattr(status, "current", None)
    return {
        "instance": instance, "receiver": account, "namespace": namespace, "generation": gen,
        "enabled": slot.enabled, "connection": onebot_readiness.current_link(connector),
        "queue": current.events.qsize() if current and hasattr(current, "events") else None,
        "stale_inputs": getattr(connector, "_ling_stale_inputs", 0),
        "opened_at": getattr(current, "opened_at", None), "enabled_at": head.updated_at if head else slot.created_at,
        "mode": getattr(getattr(connector, "_config", None), "transport", None) or saved.text("LING_ONEBOT_TRANSPORT"),
        "window": source.window.id if source else None, "private_verified": bool(verified),
        "available": bool(source and source.available), "held": group_identity.on_hold(group.settings, instance),
        "dedicated": bool(binding), "epoch": binding.epoch if binding else None,
        "intake_revision": binding.intake_revision if binding else None,
        "intake_since": binding.intake_since if binding else None,
    }


async def activity(db: AsyncSession, actor: str, route: dict, group: GroupIdentity) -> dict:
    wid = route["window"]
    instance, account = route["instance"], route["receiver"]
    history = list(await db.scalars(select(OneBotConnection).where(
        OneBotConnection.actor_id == actor, OneBotConnection.instance_id == instance,
        OneBotConnection.receiver == account,
    ).order_by(OneBotConnection.opened_at.desc()).limit(20)))
    scope = (
        Operation.kind == "delivery", Operation.actor_id == actor,
        Operation.payload["window_ref"].as_string() == f"{route['namespace']}:group:{group.external_id}",
        Operation.payload["target_instance_id"].as_string() == instance,
        Operation.payload["onebot_account"].as_string() == account_digest(account),
    )
    pending = list(await db.scalars(select(Operation.id).where(
        *scope, Operation.state.in_(("reserved", "running", "uncertain", "proposed")),
    ).order_by(Operation.id)))
    route_key = group_routing.effect_route(actor, instance, account, f"{route['namespace']}:group:{group.external_id}")
    # The independent claim may already be committed while the caller's operation
    # is still inside a transaction. Capture it even if no operation row is visible.
    effects = await db.scalars(select(OneBotEffectAttempt.operation_id).where(
        OneBotEffectAttempt.group_route == route_key, OneBotEffectAttempt.state.in_(("dispatching", "unknown")),
        ~select(DeliveryReceiptRow.id).where(DeliveryReceiptRow.operation_id == OneBotEffectAttempt.operation_id,
                                             DeliveryReceiptRow.state.in_(("sent", "delivered"))).exists(),
    ))
    pending = sorted(set(pending).union(effects))
    sent = await db.scalar(select(func.max(DeliveryReceiptRow.observed_at)).join(
        Operation, DeliveryReceiptRow.operation_id == Operation.id,
    ).where(*scope, DeliveryReceiptRow.channel == "onebot", DeliveryReceiptRow.state.in_(("sent", "delivered")),
            DeliveryReceiptRow.platform_message_id.is_not(None)))
    samples = select(GroupArrival).where(
        GroupArrival.window_id == wid, GroupArrival.group_id == group.id, GroupArrival.receiver == account,
        func.coalesce(GroupArrival.generation, 0) == route["generation"],
        GroupArrival.reason.not_in(("history", "forgotten", "associated_sender")),
        GroupArrival.native_id.is_not(None), GroupArrival.received_at >= route["enabled_at"],
    )
    first = await db.scalar(samples.order_by(GroupArrival.received_at).limit(1))
    last = await db.scalar(samples.order_by(GroupArrival.received_at.desc()).limit(1))
    unread = await db.scalar(select(func.count()).select_from(Message).join(Window).where(
        Message.window_id == wid, _platform_unread(), group_routing.eligible(),
    )) if wid else 0
    window = (await db.get(Window, wid)) if wid else None
    return dict(
        last_send=sent, pending=pending, unread=unread, read_through=window.actor_read_sequence if window else None,
        first_received=first.received_at if first else None, last_received=last.received_at if last else None,
        last_occurred=last.occurred_at if last else None, last_id=last.id if last else None,
        lag_seconds=(last.received_at - last.occurred_at).total_seconds() if last and last.occurred_at else None,
        connections=[dict(opened_at=row.opened_at, verified_at=row.verified_at, closed_at=row.closed_at,
                          reason=row.reason, unprocessed=row.unprocessed, generation=row.generation)
                     for row in history],
    )


def _endpoint(data: dict) -> dict:
    return {key: data[key] for key in ("instance", "receiver", "namespace")}


def _token(user: str, group: GroupIdentity, old: dict, new: dict, allowed: str) -> str:
    # Do not include a moving queue length or live unread counter. Capture both at commit.
    fixed = ("instance", "receiver", "namespace", "generation", "enabled", "connection",
             "window", "available", "held", "epoch", "intake_revision", "dedicated")
    value = [user, group.id, group.revision, allowed, *[[r[k] for k in fixed] for r in (old, new)]]
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


async def _state(
    db: AsyncSession, app: Any, user: Any, gid: str, source: str, target: str, *, write: bool,
):
    if source == target:
        raise conflict("新旧接入应为两个独立实例")
    if write:
        for key in sorted((source, target)):
            if not await db.scalar(text("SELECT pg_try_advisory_xact_lock_shared(hashtext(:key))"),
                                   {"key": "connector:onebot:" + key}):
                raise conflict()
    actor = app.state.settings.actor_id
    group, entries = await directory(db, subject=user.subject_id, group_id=gid, actor=actor, edit=write)
    original = picked(entries, source)
    if group.namespace != "qq" or group.ended_at or not original:
        raise not_found("没有可换接的原群")
    old = await receiver(db, app, user.subject_id, source, original, group)
    new = await receiver(db, app, user.subject_id, target, picked(entries, target), group)
    if new["receiver"] == old["receiver"] or new["namespace"] == old["namespace"]:
        raise conflict("请先为新接入设置独立机器人 QQ 和命名空间")
    access = await current_access_snapshot(db, settings=app.state.settings)
    allowed = "listed_only" if access.mode == "whitelist" and group.external_id not in access.allow_groups else access.mode
    return group, old, new, allowed, _token(user.id, group, old, new, allowed)


def _check(view: dict, observed: dict, info: dict) -> dict:
    matched = all(view[k] == observed[k] for k in ("instance", "receiver", "namespace", "generation", "connection"))
    ready = bool(matched and view["available"] and not view["dedicated"] and observed["ready"])
    issue = ("dedicated" if view["dedicated"] else "disabled" if not view["enabled"] else
             observed["issue"] or ("changed" if not matched else
                                   "waiting" if not info["first_received"] or not view["window"] else
                                   "unavailable" if not view["available"] else None))
    return {**view, **info, "login": matched and observed["login"], "worker": observed["worker"],
            "ready": ready, "issue": issue}


def _receipt(user: str, gid: str, source: str, target: str, action: str, token: str) -> str:
    return hashlib.sha256(json.dumps([user, gid, source, target, action, token]).encode()).hexdigest()


async def transfer(db: AsyncSession, app: Any, user: Any, gid: str, source: str, target: str,
                   *, action: str | None = None, token: str = "", refresh: Any = None) -> dict:
    actor, subject = app.state.settings.actor_id, user.subject_id
    key = _receipt(user.id, gid, source, target, action or "", token)
    if action and (prior := await db.get(GroupTransfer, key)):
        await directory(db, subject=subject, group_id=gid, actor=actor)
        return prior.outcome
    group, old, new, policy, version = await _state(db, app, user, gid, source, target, write=False)
    if action and token != version:
        if prior := await db.get(GroupTransfer, key, populate_existing=True):
            return prior.outcome
        raise conflict()
    number = group.external_id
    await db.commit()
    checks = await asyncio.gather(*(
        onebot_readiness.probe(app, key, number, worker=(not action or action in ("activate", "restore", "release")))
        for key in (source, target)
    ))
    if refresh:
        login = user.id
        db.expire_all()
        user = await refresh()
        if user.id != login or user.subject_id != subject or user.role != "owner":
            raise not_found("未找到此群")
    group, old, new, policy, current = await _state(db, app, user, gid, source, target, write=bool(action))
    if action and (prior := await db.get(GroupTransfer, key, populate_existing=True)):
        return prior.outcome
    if version != current:
        raise conflict()
    old = _check(old, checks[0], await activity(db, actor, old, group))
    new = _check(new, checks[1], await activity(db, actor, new, group))
    stored = (group.settings or {}).get("handover", {})
    same = stored.get("from") == _endpoint(old) and stored.get("to") == _endpoint(new)
    pending = stored.get("state") in PENDING
    if pending and not same:
        raise conflict("此群有未完成的换接，请先回到原来选择的接入")
    if not action:
        if pending and same and (not new["last_received"]
                                 or new["last_received"] < datetime.fromisoformat(stored["began"])):
            new.update(ready=False, issue=new["issue"] or "waiting")
        return {
            "group": gid, "number": number, "token": current, "policy": policy,
            "source": old, "target": new, "transition": stored if same else None, "paused": group.paused,
        }
    if old["dedicated"] or new["dedicated"]:
        raise conflict("专用群接收按原绑定和接收权限运行，请到群接收页核对")
    if group.paused and action != "restore":
        raise conflict("本群已暂停参与，请先在群来源核对暂停状态")
    active = group_identity.primary(group, await group_identity.routes(db, gid))
    now = utcnow()
    held = set((group.settings or {}).get("held_instances", ()))
    record = dict(stored) if pending else {
        "from": _endpoint(old), "to": _endpoint(new), "began": now.isoformat(),
    }
    if action in ("prepare", "disconnect"):
        if pending or source in held or (active and active.window.id not in (old["window"], new["window"])):
            raise conflict("请从当前普通接收入口发起换接")
        if action == "prepare" and (not old["login"] or not old["available"]):
            raise conflict("旧接入没有确认在线，请按先断再接记录空档")
        held.add(target)
        if action == "disconnect":
            held.add(source)
            record["gap_start"] = now.isoformat()
        group.primary_window = old["window"]
        stage = "preparing" if action == "prepare" else "offline"
    elif action in ("activate", "restore") and same and pending:
        keep = old if action == "restore" else new
        if action == "activate" and (not new["ready"] or not new["last_received"]
                                     or new["last_received"] < datetime.fromisoformat(stored["began"])):
            if old["ready"] and old["available"] and source not in held:
                raise conflict("新号尚未核实后台通路和本群首条收件，仍由旧号接收")
            if stored["state"] in ("offline", "paused"):
                raise conflict("新号尚未就绪，本群两端仍只留档")
            held.update([source, target])
            stage = "paused"
            record["gap_start"] = now.isoformat()
        elif not keep["ready"]:
            held.update([source, target])
            stage = "paused"
            record.setdefault("gap_start", now.isoformat())
        else:
            held.discard(keep["instance"])
            held.add(target if keep is old else source)
            group.primary_window = keep["window"]
            stage = "restored" if keep is old else "active"
            record["effective"] = now.isoformat()
            if record.get("gap_start"):
                record["gap_end"] = now.isoformat()
    elif action == "release" and not pending and same and stored.get("state") in ("active", "restored"):
        retired = old if stored["state"] == "active" else new
        if retired["instance"] not in held or not retired["ready"]:
            raise conflict("原接入尚未就绪，不能恢复为其他接收号")
        held.remove(retired["instance"])
        record = dict(stored)
        stage = "released"
    else:
        raise conflict()
    record.update(state=stage, request=key)
    group.settings = {**(group.settings or {}), "held_instances": sorted(held), "handover": record}
    group.revision += 1
    await db.flush()
    assignment = await group_routing.assignment(
        db, group, await group_identity.routes(db, gid), change=action != "prepare", at=now,
    )
    # Keep all pending IDs on the original route. A confirmed connection or a login
    # does not mark any message seen, any action delivered, or any other app switched.
    result = {
        "group": gid, "number": number, "transition": record, "revision": group.revision,
        "at": now.isoformat(), "assignment": assignment.id, "primary": assignment.primary_window,
        "boundaries": [{
            "instance": r["instance"], "generation": r["generation"], "last_id": r["last_id"],
            "received": r["last_received"].isoformat() if r["last_received"] else None,
            "occurred": r["last_occurred"].isoformat() if r["last_occurred"] else None,
            "pending": r["pending"], "unread": r["unread"], "read_through": r["read_through"],
        } for r in (old, new)],
    }
    db.add(GroupTransfer(id=key, group_id=gid, user_id=user.id, action=action, at=now, outcome=result))
    await db.flush()
    return result


async def ledger(db: AsyncSession, app: Any, user: Any, gid: str, instance: str) -> dict:
    """A read-only way to resume an operation, including when there is only one route."""
    actor = app.state.settings.actor_id
    group, entries = await directory(db, subject=user.subject_id, group_id=gid, actor=actor)
    entry = picked(entries, instance)
    if group.namespace != "qq" or group.ended_at or not entry:
        raise not_found("未找到可核对的群来源")
    original = await receiver(db, app, user.subject_id, instance, entry, group)
    history = await activity(db, actor, original, group)
    transfer = (group.settings or {}).get("handover", {})
    current = transfer if transfer.get("from") == _endpoint(original) else None
    records = await db.scalars(select(GroupTransfer).where(
        GroupTransfer.group_id == gid, GroupTransfer.user_id == user.id,
        GroupTransfer.action.in_(("archive", "record")),
        GroupTransfer.outcome["instance"].as_string() == instance,
        GroupTransfer.outcome["receiver"].as_string() == original["receiver"],
    ).order_by(GroupTransfer.at.desc(), GroupTransfer.id).limit(20))
    return {
        "group": gid, "number": group.external_id, "instance": instance, "receiver": original["receiver"],
        "transition": current, "activity": history, "dedicated": original["dedicated"],
        "partial": entry.source.from_sequence != 0, "held": original["held"],
        "records": [dict(at=row.at, **row.outcome) for row in records],
    }
