"""OneBot effect claim. A lost caller cannot turn an ambiguous send into a fresh one."""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from pydantic import TypeAdapter
from sqlalchemy import delete, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities.onebot_ipc_wire import WriteBlocked, before_write, proof, secret
from ling.config import Settings, get_settings
from ling.contracts.v1 import DeliveryReceipt, DeliveryState
from ling.infra.db import independent_session_scope
from ling.infra.models import DeliveryReceiptRow, Operation, utcnow
from ling.infra.models import OneBotEffectAttempt as Attempt
from ling.infra.security import SecretBox
from ling.ports.channel import ChannelError, ChannelErrorKind, OutboundMessage, PreSendBlocked


@dataclass(frozen=True)
class Source:
    actor: str
    subject: str | None
    kind: str
    key: str
    part: int
    generation: int = 0
    owner: str = ""
    message_id: str = ""


# The delivery service can be wrapped by the proactive pre-send probe. Passing the
# evidence through that call preserves the last authorization check on both sides.
source: ContextVar[Source | None] = ContextVar("onebot_delivery_source", default=None)


def identify(actor: str, subject: str | None, payload: dict) -> Source | None:
    kind = payload.get("source")
    key: str | None = None
    plan = str(payload.get("reply_plan") or "")
    part = int(payload.get("part_ordinal") or 0)
    if kind == "onebot.deferred_reply":
        key = payload.get("deferred_reply_id")
    elif kind == "proactive":
        key = payload.get("opportunity_id")
    elif kind == "commitment":
        key = payload.get("commitment_id")
        # Preserve the original key even for an upgraded or recovered first
        # delivery. Only an explicit change of due time creates another intent.
        if key and payload.get("rescheduled_event"):
            key = f"{key}/{payload['rescheduled_event']}"
    elif kind == "attention.tick":
        key = payload.get("attention_source_id")
        if plan == f"focus_{key}":
            kind = "focus"
    elif kind == "schedule.replan":
        key = payload.get("turn_id")
    elif plan.startswith(("focus_", "interest_")):
        kind, _, key = plan.partition("_")
    elif plan.startswith("plan_proactive_"):
        kind, key = "proactive", plan.removeprefix("plan_proactive_")
    elif plan:
        kind, key = ("manual" if payload.get("manual_window_id") else "reply"), plan
    elif payload.get("message_id"):
        kind, key = "speech", payload["message_id"]
    if not key:
        return None
    return Source(
        actor,
        subject,
        str(kind),
        key,
        part,
        int(payload.get("claim_generation") or 0),
        str(payload.get("claim_owner") or ""),
        str(payload.get("message_id") or ""),
    )


def effect_key(origin: Source, instance: str) -> str:
    # Deliberately independent of connection lifetime, revision, operation ID,
    # transport and generation of the worker lease. A key rotation must not erase a claim.
    return hashlib.sha256(
        json.dumps(
            [origin.actor, instance, origin.kind, origin.key, origin.part], separators=(",", ":")
        ).encode()
    ).hexdigest()


def _binding(settings: Settings, origin: Source, connector: Any, msg: OutboundMessage) -> str:
    intent = TypeAdapter(OutboundMessage).dump_python(msg, mode="json")
    intent.pop("operation_id")
    # The canonical source is the stored audio message, not the temporary export path.
    if origin.message_id:
        for item in intent["attachments"]:
            if item["kind"] == "audio":
                item["ref"] = origin.message_id
    return proof(
        secret(settings, "intent"),
        connector.instance_id,
        connector.configured_account_id,
        origin.subject,
        intent,
    )


def bind_attempt(
    connector: Any, msg: OutboundMessage, actor: str, subject: str | None, payload: dict
) -> None:
    """Keep the same recipient and intent proof on both sides of a lost IPC response."""
    if origin := identify(actor, subject, payload):
        payload["onebot_binding"] = _binding(get_settings(), origin, connector, msg)


def _encode_receipt(settings: Settings, receipt: DeliveryReceipt) -> str:
    return SecretBox(settings).encrypt(receipt.model_copy(update={"detail": None}).model_dump_json())


def uncertain() -> ChannelError:
    return ChannelError(ChannelErrorKind.uncertain, "已有发送尝试，结果待核对，未重复发送")


def _recover(
    row: Attempt | None, binding: str, operation: str, settings: Settings
) -> DeliveryReceipt:
    if not row or row.binding != binding:
        raise uncertain()
    if row.state == "refused":
        raise ChannelError(ChannelErrorKind.unsupported, "此前发送已被拒绝，未重复发送")
    if row.state != "confirmed" or not row.evidence:
        raise uncertain()
    try:
        receipt = DeliveryReceipt.model_validate_json(SecretBox(settings).decrypt(row.evidence))
    except Exception:
        raise uncertain() from None
    return receipt.model_copy(update={"operation_id": operation})


async def once(
    connector: Any,
    msg: OutboundMessage,
    origin: Source,
    *,
    validate: Callable[[], Awaitable[None]] | None = None,
    settings: Settings | None = None,
) -> DeliveryReceipt:
    """Commit a separate send claim before touching the network. Never retry a stale lease."""
    settings = settings or get_settings()
    instance = connector._ling_instance_key[1]
    key = effect_key(origin, instance)
    binding = _binding(settings, origin, connector, msg)
    claim = secrets.token_hex(24)
    values = dict(
        binding=binding,
        claim=claim,
        state="dispatching",
        operation_id=msg.operation_id,
        generation=getattr(connector, "_ling_config_generation", 0) or 0,
        updated_at=utcnow(),
    )
    try:
        async with independent_session_scope() as db:
            await db.execute(text("SET LOCAL lock_timeout = '250ms'"))
            if msg.is_group:
                from ling.infra.group_routing import claimable_effect, effect_route

                if not await claimable_effect(db, actor=origin.actor, instance=instance, reference=msg.window_ref):
                    previous = await db.get(Attempt, key)
                    if previous and previous.state != "not_written":
                        return _recover(previous, binding, msg.operation_id, settings)
                    raise ChannelError(ChannelErrorKind.unauthorized, "本群已停止由此接入发言")
                values["group_route"] = effect_route(
                    origin.actor, instance, getattr(connector, "configured_account_id", "") or "", msg.window_ref,
                )
            won = await db.scalar(
                insert(Attempt)
                .values(effect_key=key, **values)
                .on_conflict_do_update(
                    index_elements=[Attempt.effect_key],
                    set_=values,
                    where=(Attempt.state == "not_written") & (Attempt.binding == binding),
                )
                .returning(Attempt.claim)
            )
            if won != claim:
                return _recover(await db.get(Attempt, key), binding, msg.operation_id, settings)
    except ChannelError:
        raise
    except Exception:
        raise uncertain() from None

    async def settle(state: str, receipt: DeliveryReceipt | None = None) -> None:
        try:
            evidence = _encode_receipt(settings, receipt) if receipt else None
            async with independent_session_scope() as db:
                changed = await db.scalar(
                    update(Attempt)
                    .where(
                        Attempt.effect_key == key,
                        Attempt.claim == claim,
                        Attempt.state == "dispatching",
                    )
                    .values(state=state, evidence=evidence, updated_at=utcnow())
                    .returning(Attempt.claim)
                )
                if changed != claim:
                    raise uncertain()
        except Exception:
            raise uncertain() from None

    if validate is not None:
        try:
            await validate()
        except Exception:
            await settle("not_written")
            raise
    token = before_write.set(validate)
    try:
        receipt = await connector.send(msg)
    except WriteBlocked:
        await settle("not_written")
        raise
    except ChannelError as exc:
        await settle("unknown" if exc.kind == ChannelErrorKind.uncertain else "refused")
        raise
    except PreSendBlocked:
        # Only the proactive guard can prove this happened before entering
        # the connector. Release exactly our claim so a revised draft may run.
        if origin.kind == "proactive" and getattr(connector, "send_attempted", None) is False:
            async with independent_session_scope() as db:
                await db.execute(
                    delete(Attempt).where(
                        Attempt.effect_key == key,
                        Attempt.claim == claim,
                        Attempt.state == "dispatching",
                    )
                )
            raise
        await settle("unknown")
        raise uncertain() from None
    except Exception:
        await settle("unknown")
        raise uncertain() from None
    finally:
        before_write.reset(token)
    if receipt.state in {DeliveryState.sent, DeliveryState.delivered}:
        await settle("confirmed", receipt)
    else:
        await settle("unknown" if receipt.state == DeliveryState.uncertain else "refused")
    return receipt


async def deliver(
    connector: Any, msg: OutboundMessage, actor: str, subject: str | None, payload: dict
) -> DeliveryReceipt:
    from ling.capabilities.onebot_ipc_wire import Rejected

    origin = identify(actor, subject, payload)
    token = source.set(origin)
    try:
        if origin and not getattr(connector, "_onebot_worker", False):
            return await once(connector, msg, origin)
        if not origin and msg.is_group:
            from ling.infra.group_routing import claimable_effect

            async with independent_session_scope() as db:
                if not await claimable_effect(db, actor=actor, instance=connector._ling_instance_key[1],
                                              reference=msg.window_ref):
                    raise ChannelError(ChannelErrorKind.unauthorized, "本群已停止由此接入发言")
        return await connector.send(msg)
    except Rejected:
        raise ChannelError(ChannelErrorKind.unauthorized, "无法确认本次投递来源") from None
    finally:
        source.reset(token)


def can_query(connector: Any, payload: dict) -> bool:
    from ling.infra.onebot_identity import account_digest as _account_digest
    from ling.infra.platform_window import split_window_ref

    account = connector.configured_account_id
    parts = split_window_ref(payload.get("window_ref") or "")
    return bool(
        payload.get("channel") == "onebot"
        and parts
        and parts[0] == payload.get("instance") == connector.instance_id
        and (payload.get("is_group") is None or payload["is_group"] is (parts[1] == "group"))
        and payload.get("target_instance_id") == connector._ling_instance_key[1]
        and account
        and _account_digest(account) == payload.get("onebot_account")
    )


async def matching_attempt(db: AsyncSession, operation: Operation) -> Attempt | None:
    """Only the original operation may settle a claim, even for an identical retry."""
    p = operation.payload
    origin = identify(operation.actor_id, operation.subject_id, p)
    if not origin or not p.get("onebot_binding") or not p.get("target_instance_id"):
        return None
    rows = list(await db.scalars(
        select(Attempt).where(Attempt.operation_id == operation.id).limit(2)
    ))
    if len(rows) != 1:
        return None
    attempt = rows[0]
    if (attempt.effect_key != effect_key(origin, p["target_instance_id"])
            or attempt.binding != p["onebot_binding"]):
        return None
    return attempt


def confirmed_receipt(attempt: Attempt | None) -> DeliveryReceipt | None:
    if not attempt or attempt.state != "confirmed" or not attempt.evidence:
        return None
    try:
        receipt = DeliveryReceipt.model_validate_json(SecretBox(get_settings()).decrypt(attempt.evidence))
    except Exception:
        return None
    if (receipt.operation_id != attempt.operation_id or receipt.channel != "onebot"
            or receipt.state not in {DeliveryState.sent, DeliveryState.delivered}
            or not receipt.platform_message_id):
        return None
    return receipt


async def check_evidence(
    db: AsyncSession,
    operation: Operation,
    receipt: DeliveryReceipt,
    last: DeliveryReceiptRow | None,
    *,
    attempt: Attempt | None,
    from_claim: bool,
) -> DeliveryReceipt:
    """One history message cannot confirm two sends, even across concurrent workers."""
    from connectors.onebot.connector import (
        HISTORY_MATCH_AFTER_SECONDS,
        HISTORY_MATCH_BEFORE_SECONDS,
    )

    if receipt.state not in {DeliveryState.sent, DeliveryState.delivered}:
        return receipt
    previous_id = last.platform_message_id if last else None
    blocked = receipt.model_copy(
        update={
            "state": DeliveryState.uncertain,
            "platform_message_id": previous_id,
            "detail": "平台记录无法唯一对应这次发送",
        }
    )
    platform_id = receipt.platform_message_id
    p = operation.payload
    if (
        receipt.operation_id != operation.id
        or receipt.channel != "onebot"
        or not platform_id
        or (previous_id and previous_id != platform_id)
    ):
        return blocked
    # Hold only the final evidence decision to commit. Never wait on the network under this lock.
    guard = json.dumps([operation.actor_id, p["instance"], p["window_ref"], platform_id])
    if not await db.scalar(
        text("SELECT pg_try_advisory_xact_lock(hashtextextended(:guard, 0))"),
        {"guard": "onebot:receipt:" + guard},
    ):
        return blocked
    peers = select(Operation.id).where(
        Operation.actor_id == operation.actor_id,
        Operation.id != operation.id,
        Operation.kind == "delivery",
        Operation.payload["channel"].as_string() == "onebot",
        Operation.payload["instance"].as_string() == p["instance"],
        Operation.payload["window_ref"].as_string() == p["window_ref"],
    )
    if await db.scalar(
        peers.join(DeliveryReceiptRow, DeliveryReceiptRow.operation_id == Operation.id)
        .where(
            DeliveryReceiptRow.channel == "onebot",
            DeliveryReceiptRow.platform_message_id == platform_id,
        )
        .limit(1)
    ):
        return blocked
    if not previous_id and not from_claim:
        if not p.get("text_digest"):
            return blocked
        # [sent - before, sent + after] overlaps any peer whose start differs by <= before + after.
        distance = timedelta(seconds=HISTORY_MATCH_AFTER_SECONDS + HISTORY_MATCH_BEFORE_SECONDS)
        if await db.scalar(
            peers.where(
                Operation.state.in_(("uncertain", "running")),
                Operation.payload["text_digest"].as_string() == p["text_digest"],
                Operation.created_at.between(
                    operation.created_at - distance, operation.created_at + distance
                ),
            ).limit(1)
        ):
            return blocked
    # Commit a unique platform match with the operation. Never replace a live
    # sender's claim or release a claim whose outcome remains uncertain.
    if attempt is not None and attempt.state == "unknown":
        await db.execute(
            update(Attempt)
            .where(
                Attempt.effect_key == attempt.effect_key,
                Attempt.operation_id == operation.id,
                Attempt.claim == attempt.claim,
                Attempt.binding == attempt.binding,
                Attempt.state == "unknown",
            )
            .values(state="confirmed", evidence=_encode_receipt(get_settings(), receipt))
        )
    return receipt
