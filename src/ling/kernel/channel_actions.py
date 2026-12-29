"""One scoped action ledger for a dialogue turn, independent activity, and operator review.

A model never supplies account, origin window, permission revision or confirmation.
The first dispatcher commits its claim before touching an external interface. A lost
response remains unknown. A read/observation is not a send or proof of membership.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any

from jsonschema import Draft202012Validator
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities import action_settlement, qq_activity
from ling.capabilities.action_settlement import (
    ACTIVITY_TERMINAL,
    KIND,
    action_identity,
    digest,
    enqueue_activity_receipt,
    lock_action,
)
from ling.capabilities.tools import ToolHandler, ToolRisk, ToolSpec
from ling.config import Settings
from ling.infra.db import independent_session_scope
from ling.infra.models import (
    DeliveryReceiptRow,
    IdempotencyKey,
    Message,
    Operation,
    OutboxEvent,
    Window,
    utcnow,
)
from ling.infra.security import SecretBox, new_id
from ling.kernel.activity_focus import conversation_surface
from ling.ports.channel import ChannelError
from ling.settings.service import ConfigService

WAIT = "awaiting_confirmation"
STATES = action_settlement.STATES


@dataclass(frozen=True)
class PrivateActions:
    send: str
    recall: str
    objects: str
    reference: str
    evidence: str

    @property
    def writes(self) -> frozenset[str]:
        return frozenset((self.send, self.recall))


PRIVATE_ACTIONS = {
    "onebot": PrivateActions(
        "qq_send_msg", "qq_delete_msg", "qq_messages_current_objects", "message_ref", "native_message_id",
    ),
    "qqbot": PrivateActions(
        "qqbot_c2c_reply", "qqbot_recall_own", "qqbot_objects", "message", "platform_message_id",
    ),
}
PRIVATE_WRITES = frozenset().union(*(actions.writes for actions in PRIVATE_ACTIONS.values()))
ACTIVE_APPLY = {WAIT, "dispatching", "unknown", "submitted", "waiting_human"}
SENSITIVE = {
    "token",
    "access_token",
    "cookie",
    "password",
    "raw",
    "secret",
    "flag",
    "headers",
    "authorization",
}


class ScopeError(ValueError):
    pass


def catalog() -> list[dict]:
    from ling.capabilities.qq_catalog import capability_catalog

    return list(capability_catalog())


def grant_data(window: Window) -> dict:
    """未配置的可信私聊沿用本窗口能力。已保存的禁止、待确认及旧授权均保留。"""
    if window.tool_grants is not None:
        return {"revision": 0, "tools": [], "target_window_id": None, **window.tool_grants}
    from ling.infra.platform_window import platform_window_identity, split_window_ref

    actions = PRIVATE_ACTIONS.get(window.channel)
    parts = split_window_ref(window.connector_window_ref or "")
    if window.channel == "qqbot" and parts:
        from connectors.qqbot.surfaces import SEGMENT

        # A qualified guild DM also occupies the private slot, but is not a C2C OpenID.
        if not SEGMENT.fullmatch(parts[2]):
            actions = None
    if (actions and window.visibility == "subject_private" and window.subject_id
            and parts and parts[1] == "private" and origin_allowed(window, window)
            and window.platform_account_ref and window.platform_identity
            and window.platform_identity == platform_window_identity(
                window.actor_id, window.channel, window.platform_account_ref, window.platform_reference,
            )):
        # This is authority to offer the actions only in a live turn. Platform support,
        # current recipient and individual receipts are checked again before dispatch.
        return {
            "revision": 0, "tools": [actions.objects, actions.send, actions.recall],
            "automatic": [actions.send, actions.recall], "target_window_id": window.id,
            "binding": binding(window),
        }
    return {"revision": 0, "tools": [], "target_window_id": None}


def origin_allowed(source: Window, target: Window) -> bool:
    if (
        source.archived
        or target.archived
        or target.channel not in {"onebot", "qqbot"}
        or not conversation_surface(target)
    ):
        return False
    if source.actor_id != target.actor_id:
        return False
    if source.id == target.id:
        return source.visibility in {"subject_private", "group_scope"}
    return (
        source.channel == "web"
        and source.visibility == target.visibility == "subject_private"
        and source.subject_id == target.subject_id
    )


def binding(target: Window) -> str:
    return digest(
        [
            target.actor_id,
            target.id,
            target.subject_id,
            target.visibility,
            target.trusted_instance_key,
            target.platform_account_ref,
            target.platform_reference,
        ]
    )


async def _private_recipient(db, source, target):
    """A standing Web-to-QQ send follows the owner's proven account, never a nickname."""
    from ling.domains.identity.service import IdentityService
    from ling.infra.models import ActorAccount, User

    if not origin_allowed(source, target) or not await IdentityService(db).owns_private_window(
        target, source.subject_id,
    ):
        raise ScopeError("target_not_bound")
    owner = await db.scalar(select(User).where(
        User.subject_id == source.subject_id, User.role == "owner", ~User.disabled,
    ))
    ns, _, account = target.platform_reference.rpartition(":private:")
    proof = await db.scalar(select(ActorAccount).where(
        ActorAccount.connector_instance == ns, ActorAccount.external_account_id == account,
        ActorAccount.revoked_at.is_(None),
    ))
    if not owner or not proof or owner.must_change_password:
        raise ScopeError("target_not_bound")
    return digest([owner.id, binding(source), binding(target), proof.id, proof.consent_revision,
                   proof.updated_at.isoformat(), source.external_tools_revision, target.external_tools_revision])


async def set_grants(
    session: AsyncSession,
    *,
    actor: str,
    window_id: str,
    revision: int,
    tools: list[str],
    target_window_id: str | None,
    automatic: list[str] | None = None,
    independent_browse_label: str | None = None,
) -> dict:
    source = await session.scalar(
        select(Window).where(Window.id == window_id, Window.actor_id == actor).with_for_update()
    )
    if source is None:
        raise ScopeError("window_not_found")
    prev = grant_data(source)
    if revision != prev["revision"]:
        raise ScopeError("revision_conflict")
    target = await session.get(Window, target_window_id or source.id)
    normalized = sorted(set(tools))
    if independent_browse_label is not None:
        independent_browse_label = independent_browse_label.strip()
        if (
            not target or source.id != target.id or source.channel != "onebot"
            or source.visibility != "group_scope" or not source.subject_id
            or not qq_activity.visit_readers(normalized)
            or not 1 <= len(independent_browse_label) <= 60 or not independent_browse_label.isprintable()
        ):
            raise ScopeError("independent_browse_invalid")
    direct = set(automatic or ())
    cross = bool(target and source.channel == "web" and target.id != source.id)
    actions = PRIVATE_ACTIONS.get(target.channel) if target else None
    if direct and (
        not actions or not direct.issubset(actions.writes.intersection(normalized))
        or target is None or (source.id != target.id and not cross)
        or (cross and direct != {actions.send})
        or target.visibility != "subject_private"
        or (actions.recall in direct and actions.send not in direct)
    ):
        raise ScopeError("automatic_scope_invalid")
    if normalized:
        if not target or not origin_allowed(source, target):
            raise ScopeError("target_not_bound")
        valid = {
            row["grant_key"]
            for row in catalog()
            if row.get("model_callable") and row["channel"] == target.channel
        }
        if set(normalized) - valid:
            raise ScopeError("not_grantable")
    recipient = await _private_recipient(session, source, target) if cross and direct else None
    source.tool_grants = {
        **({"recipient": recipient} if recipient else {}),
        **({"independent_browse_label": independent_browse_label} if independent_browse_label else {}),
        "revision": revision + 1,
        "tools": normalized,
        **({"automatic": sorted(direct)} if direct else {}),
        "target_window_id": target.id if target and normalized else None,
        "binding": binding(target) if target and normalized else None,
    }
    return {k: v for k, v in source.tool_grants.items() if k not in {"binding", "recipient"}}


def app_resolver(app):
    from ling.capabilities.channels import connector_for_instance

    def resolve(window):
        key = window.trusted_instance_key
        return connector_for_instance(app, *key) if key and key[0] == window.channel else None

    return resolve


@dataclass(frozen=True)
class Scope:
    actor: str
    subject: str
    source: str
    origin: str
    revision: int
    source_binding: str | None = None
    permit: str | None = None


async def _source_readers(
    db: AsyncSession, scope: Scope, settings: Settings
) -> frozenset[str] | None:
    """Reject withdrawn sources. A visit also narrows the window grant, even on receipt replay."""
    from ling.infra.models import ActivityRow, IntentRow, Turn, utcnow

    if scope.origin.startswith("turn:"):
        tid = scope.origin[5:]
        turn = await db.get(Turn, tid)
        # Some internally supplied manual/legacy source IDs have no turn row. They
        # carry no new authority; the persisted window grant and owner review are still mandatory.
        if turn is not None:
            if turn.window_id != scope.source or turn.state in {
                "stopping",
                "stopped",
                "cancelled",
                "failed",
            }:
                raise ScopeError("source_withdrawn")
            if await db.scalar(
                select(Message.id)
                .where(
                    Message.turn_id == tid,
                    Message.window_id == scope.source,
                    Message.role == "user",
                    Message.retracted_at.is_not(None) | Message.recalled_at.is_not(None),
                )
                .limit(1)
            ):
                raise ScopeError("source_withdrawn")
    elif scope.origin.startswith("activity:"):
        from ling.domains.activity_sources import source_current
        from ling.kernel import group_visit

        split = scope.origin.rsplit(":", 1)[0][len("activity:") :]
        activity = await db.get(ActivityRow, split)
        if (
            not activity
            or not activity.intent_id
            or activity.actor_id != scope.actor
            or activity.state in {"cancelled", "failed"}
            or not await source_current(db, activity)
        ):
            raise ScopeError("source_withdrawn")
        intent = await db.get(IntentRow, activity.intent_id)
        if (
            not intent
            or intent.window_id != scope.source
            or intent.subject_id != scope.subject
            or intent.explicit_deadline
            and intent.expires_at
            and intent.expires_at <= utcnow()
        ):
            raise ScopeError("source_withdrawn")
        if group_visit.is_visit(intent):
            source = await db.get(Window, scope.source)
            if not source or not (
                readers := await group_visit.allowed(db, settings, activity, intent, source)
            ):
                raise ScopeError("grant_revoked")
            return readers
    return None


async def _bound(
    db: AsyncSession, scope: Scope, resolve, *, settings: Settings, lock: bool = False
):
    from ling.capabilities.qq_catalog import capability_specs
    from ling.kernel.audience import AudienceSnapshot

    visit_readers = await _source_readers(db, scope, settings)
    query = select(Window).where(Window.id == scope.source, Window.actor_id == scope.actor)
    if visit_readers is not None:
        query = query.execution_options(populate_existing=True)
    source = await db.scalar(query.with_for_update() if lock else query)
    if not source:
        raise ScopeError("window_not_found")
    grant = grant_data(source)
    if not grant["tools"] or scope.revision != grant["revision"]:
        raise ScopeError("grant_revoked")
    inherited = source.tool_grants is None
    if inherited and (not scope.origin.startswith("turn:") or scope.source_binding != binding(source)):
        raise ScopeError("binding_changed")
    target = await db.get(Window, grant["target_window_id"])
    if (
        not target
        or not origin_allowed(source, target)
        or grant.get("binding") != binding(target)
        or (source.visibility != "group_scope" and scope.subject != source.subject_id)
    ):
        raise ScopeError("binding_changed")
    if source.id != target.id and grant.get("automatic") and (
        source.external_tools_paused or target.external_tools_paused
        or grant.get("recipient") != await _private_recipient(db, source, target)
    ):
        raise ScopeError("binding_changed")
    audience = await AudienceSnapshot.freeze(
        db, subject_id=scope.subject, window_id=source.id, window_visibility=source.visibility
    )
    if audience.mode.value == "sealed":
        raise ScopeError("sealed")
    permit = _permit(settings, scope.source, target.id)
    if not permit or (scope.permit is not None and permit != scope.permit):
        raise ScopeError("emergency_stop_changed")
    if visit_readers is not None:
        grant = {**grant, "tools": sorted(visit_readers)}
    connector = resolve(target) if resolve else None
    if inspect.isawaitable(connector):
        connector = await connector
    if (
        connector is None
        or getattr(connector, "_ling_runtime_active", True) is False
        or not getattr(connector, "configured_account_id", None)
        or str(connector.configured_account_id) != str(target.platform_account_ref)
    ):
        raise ScopeError("account_unavailable")
    if inherited or (grant.get("recipient") and scope.origin.startswith("turn:")):
        from ling.infra.models import Turn
        from ling.infra.platform_window import split_window_ref

        turn = await db.get(Turn, scope.origin[5:])
        parts = split_window_ref(target.platform_reference)
        if (
            not turn or turn.window_id != source.id or turn.state != "streaming"
            or getattr(connector, "_ling_instance_key", None) != target.trusted_instance_key
            or not parts or connector.instance_id != parts[0] or connector.connector_id != target.channel
            or not connector.capabilities().enabled
        ):
            raise ScopeError("unavailable_private_turn")
    client_grants: set[str] = set()
    group_role = None
    if target.channel == "onebot":
        from connectors.desktop.qq_actions import available_client_actions

        from ling.capabilities.qq_catalog import current_role_for_projection, observe_version
        from ling.kernel.qq_native_witness import install

        current_receiver = getattr(connector, "verified_recovery_receiver", None)
        if not callable(current_receiver):
            raise ScopeError("account_unavailable")
        try:
            receiver = await current_receiver()
        except (TimeoutError, ChannelError) as exc:
            # Verification limits the optional actions, not the ordinary text reply.
            raise ScopeError("account_unavailable") from exc
        if receiver != str(target.platform_account_ref):
            raise ScopeError("account_unavailable")
        install(connector, box=SecretBox(settings))
        await observe_version(connector, stable_instance=target.origin_instance_id)
        group_role = await current_role_for_projection(connector, target, frozenset(grant["tools"]))
        if not inherited and visit_readers is None:
            client_grants = await available_client_actions(
                connector=connector,
                window=target,
                receiver=target.platform_account_ref,
                subject_id=scope.subject,
                db=db,
            )
    elif target.channel == "qqbot":
        connector._qq_ref_box = SecretBox(settings)
    specs = capability_specs(
        channel=target.channel,
        grants=frozenset(grant["tools"]),
        window=target,
        connector=connector,
        client_grants=frozenset(client_grants),
        group_role=group_role,
    )
    projected = {x.tool_id: x for x in specs}
    if visit_readers is not None:
        projected = {
            name: spec for name, spec in projected.items()
            if name in visit_readers and spec.risk == ToolRisk.read_only and not spec.requires_confirmation
        }
    actions = PRIVATE_ACTIONS.get(target.channel)
    if (actions and scope.origin.startswith("turn:") and (target.id == source.id or grant.get("recipient"))
            and target.visibility == "subject_private" and grant.get("automatic")):
        from ling.infra.models import Turn

        direct = actions.writes.intersection(grant["automatic"])
        if target.channel == "qqbot" and not connector.can_reply_private(target.platform_reference):
            projected.pop(actions.send, None)
        turn = await db.get(Turn, scope.origin[5:])
        if turn is None or turn.window_id != source.id or turn.state != "streaming":
            for tool in direct:
                projected.pop(tool, None)
        else:
            for tool in direct.intersection(projected):
                spec = projected[tool]
                field = "text" if tool == actions.send else actions.reference
                prop = spec.input_schema["properties"][field]
                if field == "message_ref":
                    prop = {**prop, "pattern": "^qr_[a-f0-9]{40}$"}
                projected[tool] = replace(
                    spec, requires_confirmation=False,
                    description=(("向本人已绑定的 QQ 私聊单独发送纯文本，不重复发送。" if source.id != target.id
                                  else "直接向当前私聊发送一条纯文本，返回本人消息引用。不要重复发送。")
                                 if field == "text" else
                                 f"只可撤回本轮刚发送的私聊消息，{field} 取发送回执里的 evidence_ref。"),
                    input_schema={"type": "object", "additionalProperties": False,
                                  "properties": {field: prop}, "required": [field]},
                )
    if _permit(settings, scope.source, target.id) != permit:
        raise ScopeError("emergency_stop_changed")
    return target, connector, projected, permit


async def _check_direct_target(db, scope: Scope, spec, args: dict) -> None:
    actions = next((a for a in PRIVATE_ACTIONS.values() if a.recall == spec.tool_id), None)
    if not actions or spec.requires_confirmation:
        return
    from ling.domains.conversation.recall import RECALL_WINDOW_SECONDS

    sent = await db.scalar(select(Operation).where(
        Operation.kind == KIND, Operation.actor_id == scope.actor,
        Operation.subject_id == scope.subject, Operation.state == "succeeded",
        Operation.payload["source"].as_string() == scope.source,
        Operation.payload["target"].as_string() == scope.source,
        Operation.payload["revision"].as_integer() == scope.revision,
        Operation.payload["origin"].as_string() == scope.origin,
        Operation.payload["tool"].as_string() == actions.send,
        Operation.payload["evidence_type"].as_string() == actions.evidence,
        Operation.payload["evidence_ref"].as_string() == args.get(actions.reference),
    ))
    if sent is None or not 0 <= (utcnow() - sent.created_at).total_seconds() <= RECALL_WINDOW_SECONDS:
        raise ScopeError("own_message_receipt_missing_or_expired")


def public_operation(op: Operation) -> dict:
    p = op.payload or {}
    return {
        "id": op.id,
        "operation_id": op.id,
        "state": op.state,
        "status": op.state,
        "tool_id": p.get("tool"),
        "window_id": p.get("source"),
        "target_window_id": p.get("target"),
        "summary": op.detail,
        "digest": p.get("digest"),
        "evidence_type": p.get("evidence_type"),
        "evidence_ref": p.get("evidence_ref"),
        "updated_at": str(op.updated_at or ""),
    }


def _review_args(value: Any, depth: int = 0) -> Any:
    if depth > 10:
        raise ScopeError("arguments_too_deep")
    if isinstance(value, dict):
        if any(str(k).lower() in SENSITIVE for k in value):
            raise ScopeError("credential_fields_forbidden")
        return {k: _review_args(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_review_args(v, depth + 1) for v in value]
    return value


def _receipt(db, op, target, state: str, evidence: dict) -> None:
    db.add(
        DeliveryReceiptRow(
            id=new_id("rcpt"),
            operation_id=op.id,
            channel=target.channel if target else "qq",
            state=state,
            action_evidence=evidence,
        )
    )


async def review_objects(
    db, target, subject: str, args: dict, *, settings: Settings, tool: str
) -> dict:
    if target.channel == "qqbot":
        from ling.capabilities.qq_official import describe_review_refs as official_refs

        return await official_refs(db, target, subject, args, box=SecretBox(settings))
    from ling.capabilities.qq_state import describe_review_refs
    from ling.kernel.qq_native_witness import READER

    return await describe_review_refs(
        db, target, subject, args, read_port=READER, box=SecretBox(settings), tool=tool
    )


async def inspect_operation(db: AsyncSession, settings: Settings, op_id: str) -> dict:
    op = await db.get(Operation, op_id)
    if not op or op.kind != KIND or op.actor_id != settings.actor_id:
        raise ScopeError("operation_not_found")
    out = public_operation(op)
    if op.state == WAIT:
        out["arguments"] = _review_args(
            json.loads(SecretBox(settings).decrypt(op.payload["sealed"]))
        )
        target = await db.get(Window, op.payload["target"])
        out["objects"] = (
            await review_objects(
                db, target, str(op.subject_id), out["arguments"], settings=settings,
                tool=op.payload["tool"],
            )
            if target
            else {}
        )
        out["can_confirm"] = bool(
            target and _permit_matches(settings, op.payload)
            and not any(str(v).startswith("不可核准") for v in out["objects"].values())
        )
    receipts = (
        await db.scalars(
            select(DeliveryReceiptRow)
            .where(DeliveryReceiptRow.operation_id == op.id)
            .order_by(DeliveryReceiptRow.observed_at, DeliveryReceiptRow.id)
        )
    ).all()
    out["receipts"] = [
        {"state": r.state, "observed_at": str(r.observed_at), **(r.action_evidence or {})}
        for r in receipts
    ]
    return out


async def current_operation_request(turn_id: str, window_id: str, subject: str) -> tuple[str, str] | None:
    """Only this private turn's actual user input can request a separate operation."""
    async with independent_session_scope() as db:
        row = (await db.execute(
            select(Message.id, Message.text).join(Window, Window.id == Message.window_id).where(
                Window.id == window_id, Window.subject_id == subject,
                Window.visibility == "subject_private", Window.archived.is_(False),
                Message.turn_id == turn_id, Message.role == "user",
                Message.retracted_at.is_(None), Message.recalled_at.is_(None),
                Message.memory_hidden_at.is_(None), Message.recovery_record_only.is_(False),
            ).order_by(Message.sequence.desc()).limit(1)
        )).one_or_none()
        return (row.id, row.text) if row and row.text.strip() else None


@dataclass(frozen=True)
class ApprovedPrivateAction:
    """Proof of the owner selection at projection. The handler rechecks it on dispatch."""

    scope: Scope
    name: str
    handler: ToolHandler
    same_window_send: bool = False

    def matches(self, name: str, window_id: str | None, turn_id: str | None, subject: str) -> bool:
        return bool(name == self.name and name in PRIVATE_WRITES and turn_id
                    and self.scope.origin == "turn:" + turn_id and window_id == self.scope.source
                    and subject == self.scope.subject)

    async def __call__(self, args: dict[str, Any]) -> str:
        return await self.handler(args)


async def project_tools(
    *, settings: Settings, source: Window, subject: str, origin: str, resolve,
    initiative: bool = False,
) -> list[tuple[ToolSpec, ToolHandler]]:
    grant = grant_data(source)
    if not grant.get("tools") or (source.tool_grants is None and not origin.startswith("turn:")):
        return []
    scope = Scope(source.actor_id, subject, source.id, origin, grant["revision"], binding(source))
    async with independent_session_scope() as db:
        try:
            target, connector, specs, permit = await _bound(db, scope, resolve, settings=settings)
            scope = replace(scope, permit=permit)
        except ScopeError:
            return []
    result: list[tuple[ToolSpec, ToolHandler]] = []
    actions = PRIVATE_ACTIONS.get(source.channel)
    paired = actions and all(k in specs and not specs[k].requires_confirmation for k in actions.writes)
    revision = digest([scope.revision, scope.source_binding, permit, getattr(connector, "_qq_observed_version", None)])
    for name, spec in specs.items():
        spec = replace(spec, binding_revision=revision)
        if target.channel == "onebot":
            spec = qq_activity.model_spec(
                spec, in_group=target.visibility == "group_scope", activity=origin.startswith("activity:")
            )
        same_window = bool(actions and name == actions.send and not spec.requires_confirmation
                           and source.id == grant.get("target_window_id")
                           and source.visibility == "subject_private" and origin.startswith("turn:"))
        if initiative and name in PRIVATE_WRITES and not same_window:
            continue
        if same_window:
            spec = replace(
                spec, description="给当前对方说的话直接写在对话正文中。"
                + ("" if initiative else "只有对方要求另行操作时，才用 independent=true 单独发送。"),
                input_schema={**spec.input_schema, "properties": {
                    **spec.input_schema["properties"],
                    **({} if initiative else {"independent": {"type": "boolean"}}),
                }},
            )
        can_pair = not initiative and paired and actions and name == actions.send
        if can_pair:
            condition = "只有对方本轮明确要求另发并立即撤回时，才" if same_window else "若决定发送后立即撤回，"
            spec = replace(spec, description=spec.description + condition + "设置 recall_after_send=true。",
                           input_schema={**spec.input_schema, "properties": {
                               **spec.input_schema["properties"], "recall_after_send": {"type": "boolean"},
                           }})

        async def handle(args, name=name, can_pair=can_pair, same_window=same_window):
            payload = dict(args)
            if same_window:
                payload.pop("independent", None)
            follow = payload.pop("recall_after_send", False) if can_pair else False
            try:
                result = await propose(settings, scope, resolve, name, payload)
            except ScopeError as exc:
                result = {"status": "denied", "reason": str(exc)}
            if actions and follow is True and result.get("status") == "succeeded":
                ref = result.get("evidence_ref")
                recall = {"status": "unknown", "reason": "missing_send_receipt"}
                if result.get("evidence_type") == actions.evidence and ref:
                    try:
                        recall = await propose(settings, scope, resolve, actions.recall, {actions.reference: ref})
                    except ScopeError as exc:
                        recall = {"status": "denied", "reason": str(exc)}
                result = {"status": recall["status"], "send": result, "recall": recall}
            return json.dumps(result, ensure_ascii=False)

        if (name in PRIVATE_WRITES and name in (grant.get("automatic") or ())
                and not spec.requires_confirmation and scope.origin.startswith("turn:")):
            # Keep the original publishing/deletion risk and the registry confirmation gate.
            # Only a matching live turn may consume the owner's standing approval.
            result.append((replace(spec, action_receipt=True, requires_confirmation=True),
                           ApprovedPrivateAction(scope, name, handle, same_window)))
            continue
        # Other protected actions only propose a review.
        advertised = (
            replace(
                spec,
                risk=ToolRisk.reversible,
                requires_confirmation=False,
                description=spec.description + "（本工具仅提交待确认提案；管理员核准后才执行。）",
            )
            if spec.requires_confirmation
            else spec
        )
        result.append((replace(advertised, action_receipt=True), handle))
    return result


def _permit(settings: Settings, source: str, target: str) -> str | None:
    """Tie an action to both windows' stop generations, including the global stop."""
    from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry

    registry = EmergencyStopRegistry(settings.data_dir / EMERGENCY_STOP_FILENAME)
    origin = registry.permit(source)
    destination = origin if source == target else registry.permit(target)
    if not origin or not destination:
        return None
    return digest([source, origin, target, destination])


def _permit_matches(settings: Settings, payload: dict) -> bool:
    return bool(payload.get("permit") and payload.get("source") and payload.get("target")
                and payload["permit"] == _permit(settings, payload["source"], payload["target"]))


async def _effective(db, settings) -> bool:
    return (
        await ConfigService(
            db,
            SecretBox(settings),
            test_mode_default=settings.test_mode,
            persona_id=settings.persona_id,
        ).effective()
    ).dialogue.tools_enabled


async def propose(settings: Settings, scope: Scope, resolve, name: str, args: dict) -> dict:
    if len(json.dumps(args, ensure_ascii=False)) > 32768:
        raise ScopeError("arguments_too_large")
    _review_args(args)
    async with independent_session_scope() as db:
        if not await _effective(db, settings):
            raise ScopeError("switch_off")
        target, _, specs, permit = await _bound(db, scope, resolve, settings=settings, lock=True)
        spec = specs.get(name)
        if spec is None or not Draft202012Validator(spec.input_schema).is_valid(args):
            raise ScopeError("not_granted_or_invalid_arguments")
        await _check_direct_target(db, scope, spec, args)
        answer = args.get("verification_answer")
        if answer:
            if not isinstance(answer, str) or not scope.origin.startswith("turn:"):
                raise ScopeError("verification_answer_requires_user_input")
            supplied = await db.scalars(
                select(Message.text).where(
                    Message.window_id == scope.source,
                    Message.turn_id == scope.origin.removeprefix("turn:"),
                    Message.role == "user",
                    Message.retracted_at.is_(None),
                    Message.recalled_at.is_(None),
                    (Message.sender_subject_id == scope.subject)
                    | Message.sender_subject_id.is_(None),
                )
            )
            if not any(answer in text for text in supplied):
                raise ScopeError("verification_answer_requires_user_input")
        activity = scope.origin.startswith("activity:")
        # Retrying a decision after a crash must recover the first operation for this step,
        # even when the next model response changes the selected tool or its arguments.
        scope_key = digest(
            [scope.actor, scope.source, scope.origin]
            if activity
            else [scope.actor, scope.subject, scope.source, scope.origin, binding(target), name, args]
        )
        # The semantic identity of a pending application ignores narrative text & callback IDs.
        group = args.get("group_id") or args.get("group_number") or args.get("group")
        apply_key = (
            digest([target.channel, target.platform_account_ref, group])
            if name == "qq_membership_apply" and group
            else ""
        )
        keys = {apply_key or scope_key}
        if activity:
            keys.add(scope_key)
        for key in sorted(keys):
            await db.execute(select(func.pg_advisory_xact_lock(int(key[:15], 16))))
        prior = await db.scalar(
            select(IdempotencyKey.result_ref).where(
                IdempotencyKey.scope == KIND, IdempotencyKey.key == scope_key
            )
        )
        if prior:
            existing = await db.get(Operation, prior)
            if existing:
                if activity and (
                    existing.subject_id != scope.subject
                    or existing.payload.get("revision") != scope.revision
                    or existing.payload.get("binding") != binding(target)
                    or existing.payload.get("tool") not in specs
                ):
                    raise ScopeError("grant_revoked")
                return public_operation(existing)
        if apply_key:
            active = await db.scalar(
                select(Operation)
                .where(
                    Operation.kind == KIND,
                    Operation.actor_id == scope.actor,
                    Operation.state.in_(ACTIVE_APPLY),
                    Operation.payload["apply_key"].as_string() == apply_key,
                )
                .limit(1)
            )
            if active and (
                active.payload.get("source") != scope.source
                or active.subject_id != scope.subject
                or (activity and active.payload.get("origin") != scope.origin)
            ):
                return {"status": "denied", "reason": "already_pending"}
            if (
                active
                and active.state == "waiting_human"
                and active.payload.get("evidence_type") in {"needs_answer", "personal_check"}
                and answer
                and active.payload.get("origin") != scope.origin
            ):
                # Deliberate new, user-supplied answer. Only a *proven pre-submit* human handoff may be superseded.
                active.state = "superseded"
                _receipt(
                    db, active, target, "superseded", {"evidence_type": "new_verified_user_input"}
                )
                active = None
            if active:
                return public_operation(active)
        box = SecretBox(settings)
        op = Operation(
            id=new_id("op"),
            actor_id=scope.actor,
            subject_id=scope.subject,
            kind=KIND,
            state=WAIT if spec.requires_confirmation else "reserved",
            payload={
                "v": 1,
                "tool": name,
                "source": scope.source,
                "origin": scope.origin,
                "revision": scope.revision,
                "target": target.id,
                "binding": binding(target),
                "permit": permit,
                "digest": digest([name, binding(target), args]),
                "apply_key": apply_key,
                "sealed": box.encrypt(json.dumps(args, ensure_ascii=False)),
            },
            detail="等待管理员核对目标和参数" if spec.requires_confirmation else "已登记，尚未派发",
        )
        if activity and target.visibility == "group_scope":
            from ling.infra.models import ActivityRow

            if name in qq_activity.PARENTS:
                activity_id, _, number = scope.origin.removeprefix("activity:").rpartition(":")
                row = await db.get(ActivityRow, activity_id)
                if row and str(row.checkpoint.get("step")) == number:
                    previous = row.checkpoint.get("observation") or {}
                    if (previous.get("evidence_ref") and previous.get("status") == "observed"
                            and await activity_receipt(db, settings, row, previous) == previous):
                        op.payload["input_page"] = previous["evidence_ref"]
        db.add_all(
            [op, IdempotencyKey(id=new_id("idem"), scope=KIND, key=scope_key, result_ref=op.id)]
        )
        await db.flush()
        if spec.requires_confirmation:
            return public_operation(op)
        op_id = op.id
        # A crash prior to the dispatch claim is recoverable. After the claim, a
        # duplicate worker only reads the existing state and can never repeat a write.
        if activity or spec.risk != ToolRisk.read_only:
            db.add(
                OutboxEvent(
                    id="qqact_" + op_id,
                    topic="qq.action.reserved",
                    payload={"operation_id": op_id, "contract": 1},
                )
            )
        if activity:
            # The activity writer still owns its checkpoint lock. Even reads are
            # dispatched by the worker, after returning the durable operation ID.
            return public_operation(op)
    return await dispatch(settings, op_id, resolve, decision="execute")


async def dispatch(
    settings: Settings,
    op_id: str,
    resolve,
    *,
    decision: str,
    expected_digest: str = "",
    operator: str = "",
) -> dict:
    from ling.capabilities.qq_catalog import execute_capability

    async with independent_session_scope() as db:
        op = await db.scalar(
            select(Operation)
            .where(
                Operation.id == op_id,
                Operation.actor_id == settings.actor_id,
                Operation.kind == KIND,
            )
            .with_for_update()
        )
        if not op:
            raise ScopeError("operation_not_found")
        p = op.payload
        if decision in {"confirm", "cancel"} and (
            not operator or not expected_digest or expected_digest != p.get("digest")
        ):
            raise ScopeError("proposal_changed")
        if op.state == "dispatching":
            return {
                **public_operation(op),
                "status": "unknown",
                "summary": "已认领，尚无终态证据；不可重发",
            }
        if op.state != (WAIT if decision in {"cancel", "confirm"} else "reserved"):
            return public_operation(op)
        if decision == "cancel":
            op.state, op.detail = "cancelled", "已在派发前取消"
            op.payload = {k: v for k, v in p.items() if k != "sealed"}
            _receipt(
                db,
                op,
                None,
                op.state,
                {"evidence_type": "operator_cancelled", "operator": operator},
            )
            await enqueue_activity_receipt(db, op)
            return public_operation(op)
        scope = Scope(op.actor_id, str(op.subject_id), p["source"], p["origin"], p["revision"],
                      source_binding=p.get("binding"), permit=p.get("permit"))
        target = None
        try:
            # Legacy proposals carry no evidence that a stop never intervened.
            if not _permit_matches(settings, p):
                raise ScopeError("emergency_stop_changed")
            if not await _effective(db, settings):
                raise ScopeError("switch_off")
            target, connector, specs, _ = await _bound(
                db, scope, resolve, settings=settings, lock=True
            )
            spec = specs.get(p["tool"])
            if (
                not spec
                or (spec.requires_confirmation and decision != "confirm")
                or binding(target) != p["binding"]
            ):
                raise ScopeError("permission_changed")
            args = json.loads(SecretBox(settings).decrypt(p["sealed"]))
            await _check_direct_target(db, scope, spec, args)
            if decision == "confirm":
                review = await review_objects(
                    db, target, str(op.subject_id), args, settings=settings, tool=p["tool"]
                )
                if any(str(v).startswith("不可核准") for v in review.values()):
                    raise ScopeError("unknown_review_target")
            if digest([p["tool"], binding(target), args]) != p[
                "digest"
            ] or not Draft202012Validator(spec.input_schema).is_valid(args):
                raise ScopeError("proposal_changed")
        except ScopeError as exc:
            op.state, op.detail = "denied", str(exc)
            op.payload = {k: v for k, v in p.items() if k != "sealed"}
            _receipt(db, op, target, op.state, {"evidence_type": "permission_recheck"})
            await enqueue_activity_receipt(db, op)
            return public_operation(op)
        op.state, op.detail = "dispatching", "已认领；尚无平台结果"
        if decision == "confirm":
            _receipt(
                db,
                op,
                target,
                "confirmed",
                {
                    "evidence_type": "operator_confirmation",
                    "digest": expected_digest,
                    "operator": operator,
                },
            )
        op.payload = {k: v for k, v in p.items() if k != "sealed"}
        channel = target.channel
        claim = action_identity(op)
        # Crash recovery is observation only. Even if the transport was never actually
        # reached, neither this watch nor an old/restarted worker may repeat dispatch.
        db.add(
            OutboxEvent(
                id="qqwatch_" + op.id,
                topic="qq.action.check_claim",
                payload={"contract": 1, "operation_id": op.id},
                state="pending",
                available_at=utcnow() + timedelta(minutes=15),
            )
        )
    # This commit marks the side-effect boundary. Never switch route/replay on lost acknowledgement.
    async def finish(report: dict) -> dict:
        async def capture(db: AsyncSession) -> str | None:
            from ling.capabilities import qq_execution, qq_state

            if p["tool"] not in qq_activity.LISTINGS:
                return None
            try:
                view = qq_execution.scope_for(connector, target, target.platform_account_ref, scope.subject)
                return await qq_activity.capture(
                    db, view, SecretBox(settings), op_id, p["tool"], report.get("data"),
                    getattr(connector, "_qq_observed_version", None), args,
                )
            except qq_state.ScopeError:
                return None  # The original observation stands even if no durable index is possible.

        keep = (channel == "onebot" and target.visibility == "group_scope"
                and scope.origin.startswith("activity:") and report.get("status") == "observed"
                and report.get("operation_id", op_id) == op_id and not report.get("evidence_ref")
                and report.get("evidence_type") == "bound_native_observation")
        return await _finish(op_id, channel, report, expected=claim, capture=capture if keep else None)

    try:
        from connectors.desktop.qq_actions import qq_execution_settings

        if not _permit_matches(settings, p):
            return await finish({
                "status": "denied", "evidence_type": "emergency_stop_changed",
                "safe_summary": "急停状态已变化，原操作未派发",
            })
        with qq_execution_settings(settings):
            result = await execute_capability(
                connector=connector,
                window=target,
                receiver=target.platform_account_ref,
                capability=p["tool"],
                args=args,
                operation_id=op_id,
                subject_id=scope.subject,
            )
        if not isinstance(result, dict):
            result = {}
    except asyncio.CancelledError:
        await asyncio.shield(
            finish({"status": "unknown", "evidence_type": "interrupted_after_dispatch"})
        )
        raise
    except Exception:
        result = {"status": "unknown", "evidence_type": "connection_or_receipt_lost"}
    out = await finish(result)
    if (
        "data" in result
        and result.get("operation_id", op_id) == op_id
        and result.get("status") == out["state"]
        and result.get("evidence_type") == out["evidence_type"]
        and result.get("evidence_ref") == out["evidence_ref"]
    ):
        out["data"] = result["data"]  # scoped to this tool call, not persisted to logs/receipts
    return out


async def check_dispatch_claim(settings: Settings, op_id: str) -> None:
    """A physically lost process cannot write its finally block. Never redrive the effect."""
    async with independent_session_scope() as db:
        op = await db.scalar(
            select(Operation)
            .where(
                Operation.id == op_id,
                Operation.kind == KIND,
                Operation.actor_id == settings.actor_id,
            )
            .with_for_update()
        )
        if not op or op.state != "dispatching":
            return
        watch = await db.get(OutboxEvent, "qqwatch_" + op_id)
        if not watch or watch.available_at > utcnow():
            return
        op.state, op.detail = "unknown", "派发已认领，仍未取得平台回执。不重发，请只读核对原操作。"
        evidence = {"evidence_type": "dispatch_claim_without_receipt"}
        op.payload = {**op.payload, **evidence}
        target = await db.get(Window, op.payload.get("target"))
        _receipt(db, op, target, op.state, evidence)


async def _finish(
    op_id: str, channel: str, result: dict, *, expected: str | None = None,
    capture: Callable[[AsyncSession], Awaitable[str | None]] | None = None,
) -> dict:
    async def record() -> dict:
        async with independent_session_scope() as db:
            report = result
            if capture and (ref := await capture(db)):
                report = {**report, "evidence_ref": ref}
            settled = await action_settlement.settle_action(
                db, op_id, channel, report, expected=expected
            )
            if settled is None:
                raise ScopeError("proposal_changed" if expected else "operation_not_found")
            return public_operation(settled.operation)

    try:
        return await record()
    except SQLAlchemyError:
        # 本地提交可能已经成功。新事务锁内核对同一份回执，绝不重新派发。
        return await record()


async def valid_device_operation(
    db: AsyncSession,
    settings: Settings,
    *,
    operation_id: str,
    window_id: str,
    tool_id: str,
    subject_id: str,
    reconciliation: bool = False,
) -> bool:
    """Companion lease/final-submit recheck using server-bound state, never model/provider metadata."""
    return await _device_operation(
        db, settings, operation_id, window_id, tool_id, subject_id, reconciliation
    ) is not None


async def _device_operation(
    db: AsyncSession, settings: Settings, operation_id: str, window_id: str, tool_id: str,
    subject_id: str, reconciliation: bool,
) -> Operation | None:
    op = await lock_action(db, operation_id)
    if (
        not op
        or op.actor_id != settings.actor_id
        or op.subject_id != subject_id
        or op.state
        not in (
            {"submitted", "unknown", "dispatching", "waiting_human"}
            if reconciliation
            else {"dispatching"}
        )
        or op.payload.get("target") != window_id
        or op.payload.get("tool") != tool_id
        or (not reconciliation and not _permit_matches(settings, op.payload))
        or not await _current_grant(db, settings, op)
    ):
        return None
    return op


async def device_action_identity(
    db: AsyncSession,
    settings: Settings,
    *,
    operation_id: str,
    window_id: str,
    tool_id: str,
    subject_id: str,
    same_window: bool,
    arguments: dict | None = None,
    application: tuple[str, str] | None = None,
) -> str | None:
    """Issue and verify the same operation identity for offer, pickup, permit and report."""
    op = await _device_operation(
        db, settings, operation_id, window_id, tool_id, subject_id, application is not None
    )
    if not op or not op.payload.get("digest"):
        return None
    if same_window and op.payload.get("source") != window_id:
        return None
    if application is not None and (
        tool_id != "qq_membership_apply"
        or op.state not in {"submitted", "unknown"}
        or op.payload.get("apply_key") != digest(["onebot", *application])
    ):
        return None
    if arguments is not None and op.payload["digest"] != digest(
        [tool_id, op.payload["binding"], arguments]
    ):
        return None
    if application is not None:
        return action_settlement.observation_identity(op)
    return action_identity(op)


async def _current_grant(db, settings, op):
    subject_id = op.subject_id
    window_id = op.payload.get("target")
    tool_id = op.payload.get("tool")
    if not subject_id or not window_id or not tool_id or not op.payload.get("source"):
        return False
    if not await action_settlement.original_application_current(db, op):
        return False
    source = await db.get(Window, op.payload.get("source"), populate_existing=True)
    target = await db.get(Window, window_id, populate_existing=True)
    if (
        not source
        or not target
        or not origin_allowed(source, target)
        or not _permit(settings, source.id, target.id)
    ):
        return False
    scope = Scope(
        op.actor_id, subject_id, source.id,
        str(op.payload.get("origin", "")), op.payload.get("revision", 0),
    )
    try:
        readers = await _source_readers(db, scope, settings)
    except ScopeError:
        return False
    if readers is not None and tool_id not in readers:
        return False
    grant = grant_data(source)
    if (
        not await _effective(db, settings)
        or grant["revision"] != op.payload.get("revision")
        or tool_id not in grant["tools"]
        or grant.get("target_window_id") != window_id
        or grant.get("binding") != binding(target)
        or grant.get("binding") != op.payload.get("binding")
    ):
        return False
    from ling.kernel.audience import AudienceSnapshot

    audience = await AudienceSnapshot.freeze(
        db, subject_id=subject_id, window_id=source.id, window_visibility=source.visibility
    )
    return audience.mode.value != "sealed"


async def activity_receipt(db, settings, row, obs):
    """Reconstruct a terminal observation without calling a connector or replaying a tool."""
    step = row.checkpoint.get("step")
    if type(step) is not int or not isinstance(obs.get("operation_id"), str):
        return None
    offered = obs.get("operation_step", step - 1)
    if type(offered) is not int or not 0 <= offered < step:
        return None
    op = await db.get(Operation, obs["operation_id"], populate_existing=True)
    if (
        not op
        or op.kind != KIND
        or op.actor_id != row.actor_id
        or row.actor_id != settings.actor_id
        or op.state not in ACTIVITY_TERMINAL
        or op.payload.get("origin") != f"activity:{row.id}:{offered}"
        or op.payload.get("tool") != obs.get("tool")
        or not _permit_matches(settings, op.payload)
        or not await _current_grant(db, settings, op)
    ):
        return None
    target = await db.get(Window, op.payload["target"])
    channels = [target.channel]
    if op.state in {"cancelled", "denied"}:
        channels.append("qq")  # cancelled before dispatch, no live connector
    receipts = await db.scalars(
        select(DeliveryReceiptRow.action_evidence).where(
            DeliveryReceiptRow.operation_id == op.id,
            DeliveryReceiptRow.state == op.state,
            DeliveryReceiptRow.channel.in_(channels),
        )
    )
    if op.state in {"succeeded", "observed"} and not op.payload.get("evidence_type"):
        return None
    if not any(
        isinstance(proof, dict)
        and all(proof.get(k) == op.payload[k] for k in ("evidence_type", "evidence_ref") if k in op.payload)
        for proof in receipts
    ):
        return None
    return {
        "operation_id": op.id,
        "operation_step": offered,
        "tool": op.payload["tool"],
        "status": op.state,
        "summary": op.detail,
        "evidence_type": op.payload.get("evidence_type"),
        "evidence_ref": op.payload.get("evidence_ref"),
    }


async def activity_listing(db, settings, row, obs, resolve) -> dict | None:
    """Resolve only the original operation's visible group items. Never repeat the remote list call."""
    from ling.capabilities import qq_execution, qq_state

    if (not resolve or obs.get("tool") not in qq_activity.LISTINGS
            or obs.get("evidence_type") != "bound_native_observation" or obs.get("status") != "observed"
            or not obs.get("evidence_ref") or await activity_receipt(db, settings, row, obs) != obs):
        return None
    op = await db.get(Operation, obs["operation_id"])
    target = await db.get(Window, op.payload["target"])
    connector = resolve(target)
    if inspect.isawaitable(connector):
        connector = await connector
    if (not connector or target.visibility != "group_scope" or target.id != op.payload["source"]
            or target.channel != "onebot" or not target.platform_account_ref):
        return None
    try:
        scope = qq_execution.scope_for(connector, target, target.platform_account_ref, op.subject_id)
        live_account = getattr(connector, "verified_recovery_receiver", None)
        if not live_account or await live_account() != target.platform_account_ref:
            return None
    except (qq_state.ScopeError, TimeoutError, ChannelError):
        return None
    return await qq_activity.reread(
        db, scope, SecretBox(settings), obs, getattr(connector, "_qq_observed_version", None),
    )


async def resume_observed_activity(settings: Settings, op_id: str) -> None:
    from sqlalchemy.dialects.postgresql import insert

    from ling.domains.activity.service import ActivityService
    from ling.infra.models import ActivityRow, utcnow

    async with independent_session_scope() as db:
        op = await db.get(Operation, op_id)
        if (
            not op
            or op.kind != KIND
            or op.actor_id != settings.actor_id
            or not str(op.payload.get("origin", "")).startswith("activity:")
        ):
            return
        activity_id, _, _ = op.payload["origin"].removeprefix("activity:").rpartition(":")
        row = await db.get(ActivityRow, activity_id, with_for_update=True)
        if (
            not row
            or row.actor_id != op.actor_id
            or row.state != "paused"
        ):
            return
        cp = dict(row.checkpoint or {})
        observation = cp.get("observation") or {}
        if (
            not isinstance(observation, dict)
            or observation.get("operation_id") != op_id
            or observation.get("status") not in ACTIVE_APPLY | {"reserved"}
        ):
            return
        observation = await activity_receipt(db, settings, row, observation)
        if not observation:
            return
        cp.update(observation=observation)
        svc = ActivityService(db, actor_id=op.actor_id)
        now = utcnow()
        await svc.transition(row.id, "running", checkpoint=cp, now=now)
        await svc.observe(
            row.id, receipt_ref=f"receipt:{op_id}:{op.state}", at=now, focus="QQ 操作",
            step=op.state, last_operation=op.detail or op.state, waiting_environment=False,
            stopping_place="已核对操作回执", resume_point="根据实际结果决定下一步",
        )
        await db.execute(
            insert(OutboxEvent)
            .values(
                id=f"step_{row.id}_{cp['step']}",
                topic="activity.intent.step",
                payload={"activity_id": row.id, "step": cp["step"]},
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
