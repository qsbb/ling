"""Check committed business evidence at the API endpoint before a worker may act."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime
from time import monotonic
from typing import Any

from pydantic import TypeAdapter
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities.onebot_ipc_effects import Source, once
from ling.capabilities.onebot_ipc_wire import Rejected, dispatch_guard, remaining, require
from ling.config import Settings
from ling.contracts.v1 import EmojiLikeAction, PokeAction
from ling.domains.identity.service import IdentityService
from ling.infra.db import independent_session_scope
from ling.infra.models import (
    CommitmentRow,
    DeferredReply,
    DeliveryReceiptRow,
    IdempotencyKey,
    Message,
    Operation,
    ProactiveDraftBinding,
    ProactiveOpportunity,
    Turn,
    Window,
    utcnow,
)
from ling.infra.platform_window import split_window_ref
from ling.infra.security import SecretBox
from ling.ports.channel import OutboundMessage, ReceiptQuery
from ling.settings.service import published_group_reply_delivery_enabled

_MESSAGE = TypeAdapter(OutboundMessage)
_SOURCE = TypeAdapter(Source)


def _expires(at: datetime) -> None:
    guard = dispatch_guard.get()
    if guard:
        dispatch_guard.set((guard[0], min(guard[1], monotonic() + (at - utcnow()).total_seconds())))


async def _verify_group_receiver(
    db: AsyncSession, window: Window, account: str, group_id: str, source_id: str,
) -> None:
    """Prove the receiving account for this one admitted event, never bind the whole window."""
    from ling.infra.models import OneBotRecoveryInput, OneBotRecoveryReceiver, OneBotRecoveryRoute
    from ling.infra.onebot_identity import account_digest
    from ling.infra.platform_messages import ONEBOT_VIEW_SOURCE_SCOPE, PLATFORM_MESSAGE_ID_SCOPE

    receiver = await db.get(OneBotRecoveryReceiver, (window.actor_id, window.origin_instance_id))
    if receiver is None or receiver.account_digest != account_digest(account):
        raise Rejected
    event = await db.scalar(
        select(OneBotRecoveryInput.platform_id)
        .join(OneBotRecoveryRoute)
        .join(Message, Message.id == OneBotRecoveryInput.message_id)
        .where(
            OneBotRecoveryRoute.actor_id == window.actor_id,
            OneBotRecoveryRoute.instance_id == window.origin_instance_id,
            OneBotRecoveryRoute.epoch == receiver.epoch,
            OneBotRecoveryRoute.group_id == group_id,
            OneBotRecoveryInput.status == "ordinary_claimed",
            Message.id == source_id,
            Message.window_id == window.id,
            Message.role == "user",
        )
    )
    if not event:
        raise Rejected
    evidence = dict((await db.execute(
        select(IdempotencyKey.scope, IdempotencyKey.result_ref).where(
            IdempotencyKey.key == source_id,
            IdempotencyKey.scope.in_((ONEBOT_VIEW_SOURCE_SCOPE, PLATFORM_MESSAGE_ID_SCOPE)),
        )
    )).tuples().all())
    require(evidence.get(PLATFORM_MESSAGE_ID_SCOPE) == event)
    require((evidence.get(ONEBOT_VIEW_SOURCE_SCOPE) or "").startswith(f"{account}:{event}:"))


async def _window(
    db: AsyncSession,
    settings: Settings,
    route: dict,
    ref: str,
    group: bool | None,
    subject: str | None,
    *, group_source: str | None = None,
) -> Window:
    from ling.kernel.access import check_access
    from ling.settings.connector_overrides import current_access_snapshot

    parts = split_window_ref(ref)
    if not parts:
        raise Rejected
    namespace, kind, account = parts
    require(namespace == route["namespace"] and account.isascii() and account.isdecimal())
    require(group is None or group is (kind == "group"))
    # Only a group send or receipt anchored to a specific incoming event
    # may use the reverse-WS pilot's deliberately unbound window.
    receiver = Window.platform_account_ref == route["account"]
    if kind == "group" and group is True and group_source:
        # A poke in an older release could create another window with the same
        # reference but no receiver. Resolve the actual input before testing
        # uniqueness. A missing or mismatched input never falls back to a peer.
        original = select(Message.window_id).where(
            Message.id == group_source,
            Message.role == "user",
            Message.sender_subject_id == subject,
        ).scalar_subquery()
        receiver = (Window.id == original) & (receiver | Window.platform_account_ref.is_(None))
    windows = list(
        await db.scalars(
            select(Window)
            .where(
                Window.actor_id == settings.actor_id,
                Window.channel == "onebot",
                Window.archived.is_(False),
                Window.contact_unavailable_reason.is_(None),
                Window.origin_status == "known",
                Window.origin_scope == "onebot",
                Window.origin_instance_id == route["instance"],
                Window.connector_window_ref == ref,
                receiver,
                Window.visibility == ("group_scope" if kind == "group" else "subject_private"),
            )
            .limit(2)
        )
    )
    require(len(windows) == 1)
    window = windows[0]
    if window.platform_account_ref is None:
        if not group_source:
            raise Rejected
        await _verify_group_receiver(db, window, route["account"], account, group_source)
    if kind == "private":
        require(subject and await IdentityService(db).owns_private_window(window, subject))
        access = await current_access_snapshot(db, settings=settings)
        require(check_access(account, mode=access.mode, allow_list=access.allow_list).allowed)
    return window


async def _deferred(
    db: AsyncSession, settings: Settings, origin: Source, window: Window, msg: OutboundMessage
) -> None:
    from ling.domains.deferred.service import input_preempted
    from ling.kernel.onebot_deferred import current_onebot_target

    job = await db.get(DeferredReply, origin.key)
    now = utcnow()
    if (
        not job
        or job.state != "claimed"
        or not job.source_message_id
        or not job.lease_until
        or not job.model_started_at
    ):
        raise Rejected
    _expires(min(job.lease_until, job.hard_deadline_at))
    require(
        job.window_id == window.id
        and job.actor_id == origin.actor
        and job.subject_id == origin.subject
        and job.lease_owner == origin.owner
        and job.claim_generation == origin.generation
        and job.lease_until
        and job.lease_until > now
        and job.chosen_due_at <= now < job.hard_deadline_at
    )
    source = await db.get(Message, job.source_message_id)
    require(
        source
        and source.turn_id == job.source_turn_id
        and source.role == "user"
        and source.sequence == job.input_sequence
        and source.sender_subject_id == job.subject_id
        and source.window_id == window.id
        and not source.retracted_at
        and not source.memory_hidden_at
    )
    target = await current_onebot_target(
        db, window_id=window.id, subject_id=origin.subject or "", settings=settings
    )
    require(target and target == job.delivery_target)
    require(not await input_preempted(db, window_id=window.id, input_sequence=job.input_sequence))
    require(
        await db.scalar(
            select(Message.id)
            .join(Turn, Message.turn_id == Turn.id)
            .where(
                Turn.client_turn_id == f"deferred:{job.id}",
                Turn.window_id == window.id,
                Message.window_id == window.id,
                Message.role == "actor",
                Message.text == msg.text,
                Message.recalled_at.is_(None),
                Message.memory_hidden_at.is_(None),
            )
            .limit(1)
        )
    )


async def _proactive(
    db: AsyncSession, settings: Settings, origin: Source, window: Window, msg: OutboundMessage,
    max_chars: int,
) -> None:
    from ling.domains.proactive.binding import target_fingerprint
    from ling.domains.proactive.service import ProactivityService
    from ling.infra.proactive_quota import ProactiveQuotaReservation
    from ling.kernel.continuity_sharing import share_decision
    from ling.kernel.proactive.dispatch import (
        PROACTIVE_DISPATCH_SCOPE,
        _bound_delivery_target_allowed_in_session,
    )
    from ling.settings.service import ConfigService
    from ling.settings.user_preferences import effective_user_timezone

    row = await db.get(ProactiveOpportunity, origin.key)
    if not row or row.state != "dispatching":
        raise Rejected
    _expires(row.expires_at)
    now = utcnow()
    binding = await db.get(ProactiveDraftBinding, row.id)
    meta = binding.snapshot or {} if binding else {}
    if row.output_modality == "text" and meta.get("turn_id"):
        from ling.capabilities.chunking import plan_parts

        parts = plan_parts(row.draft_text or "", is_group=False, max_part_chars=max_chars or None)
        require(
            origin.part == meta.get("parts_confirmed", 0) + 1
            and 1 <= origin.part <= len(parts) and msg.text == parts[origin.part - 1]
            and not msg.attachments and meta.get("parts_total", len(parts)) == len(parts)
        )
    else:
        require(origin.part == 0 and (row.output_modality == "voice" or row.draft_text == msg.text))
    require(
        row.actor_id == origin.actor
        and row.subject_id == origin.subject
        and row.expires_at > now
        and (not row.not_before or now >= row.not_before)
        and (not row.target_window_id or row.target_window_id == window.id)
        and (
            (row.output_modality == "voice" and origin.message_id and msg.attachments)
            or (row.output_modality == "text" and msg.text and not msg.attachments)
        )
    )
    require(
        await db.scalar(
            select(IdempotencyKey.id).where(
                IdempotencyKey.scope == PROACTIVE_DISPATCH_SCOPE,
                IdempotencyKey.key == row.id,
                IdempotencyKey.result_ref == "v1:in_progress",
            )
        )
    )
    quota = await db.get(ProactiveQuotaReservation, row.id)
    require(
        quota
        and quota.actor_id == origin.actor
        and quota.subject_id == origin.subject
        and (quota.state == "reserved" or (quota.state == "sent" and origin.part > 1))
    )
    config = ConfigService(
        db,
        SecretBox(settings),
        persona_id=settings.persona_id,
        test_mode_default=settings.test_mode,
    )
    policy = (await config.effective()).dialogue
    require(policy.proactive_delivery_enabled)
    zone = await effective_user_timezone(db, subject_id=row.subject_id, env=settings.user_timezone)
    gate = await ProactivityService(db, actor_id=origin.actor, policy=policy).gate(
        subject_id=row.subject_id, subject_timezone=zone, channel_can_proactive=True, now=now
    )
    require(gate.allowed and await share_decision(db, row, now=now) is None)
    if await db.get(ProactiveDraftBinding, row.id):
        require(
            await _bound_delivery_target_allowed_in_session(
                db,
                opportunity_id=row.id,
                window_id=window.id,
                config_reader=config,
                channel="onebot",
                expected_target=target_fingerprint(window),
            )
        )


async def _group(db: AsyncSession, window: Window, origin: Source, msg: OutboundMessage) -> None:
    from ling.domains.attention.focused import (
        FOCUSED_ACCOUNT_KEY,
        FOCUSED_PICKED,
        FOCUSED_SOURCE_TTL,
    )
    from ling.infra.platform_messages import PLATFORM_MESSAGE_ID_SCOPE
    from ling.kernel.onebot_group_pilot import current_worker_source

    target = await db.get(Message, origin.key)
    if target is None:
        raise Rejected
    require(
        msg.is_group
        and target.window_id == window.id
        and target.role == "user"
        and not target.retracted_at
        and not target.memory_hidden_at
        and not target.recalled_at
        and target.sender_subject_id == origin.subject
    )
    require(await published_group_reply_delivery_enabled(db))
    from ling.infra.group_routing import permitted

    require(await current_worker_source(db, window, origin.key))
    require(not target.recovery_record_only and await permitted(db, window.id, source_id=origin.key))
    if origin.kind == "focus":
        require(
            target.handled_reason == FOCUSED_PICKED
            and target.created_at + FOCUSED_SOURCE_TTL > utcnow()
        )
        _expires(target.created_at + FOCUSED_SOURCE_TTL)
        require(
            await db.scalar(
                select(IdempotencyKey.id).where(
                    IdempotencyKey.scope == "group_participation",
                    IdempotencyKey.key == origin.key,
                    IdempotencyKey.result_ref == window.id,
                )
            )
        )
    if origin.kind == "interest":
        require(
            origin.part == 1
            and not msg.text
            and not msg.attachments
            and len(msg.actions) == 1
            and isinstance(msg.actions[0], EmojiLikeAction)
            and msg.actions[0].emoji_id == "👍"
        )
    recipients = {*msg.mentions, *msg.poke_targets}
    if msg.reply_target:
        recipients.update(msg.reply_target.at_user_refs)
    for action in msg.actions:
        if isinstance(action, PokeAction):
            require(action.group_id in (None, msg.window_ref.rsplit(":", 1)[-1]))
            recipients.add(action.target_user_ref)
    if recipients:
        known = set(
            await db.scalars(
                select(IdempotencyKey.result_ref)
                .join(Message, Message.id == IdempotencyKey.key)
                .where(
                    IdempotencyKey.scope == FOCUSED_ACCOUNT_KEY,
                    Message.window_id == window.id,
                    Message.retracted_at.is_(None),
                    Message.memory_hidden_at.is_(None),
                    IdempotencyKey.result_ref.in_(recipients),
                )
            )
        )
        require(known == recipients)
    refs = {a.message_ref for a in msg.actions if isinstance(a, EmojiLikeAction)}
    if msg.reply_to:
        refs.add(msg.reply_to)
    if msg.reply_target and msg.reply_target.message_ref:
        refs.add(msg.reply_target.message_ref)
    if refs:
        verified = set(
            await db.scalars(
                select(IdempotencyKey.result_ref)
                .join(Message, Message.id == IdempotencyKey.key)
                .where(
                    IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE,
                    Message.id == origin.key
                    if origin.kind in {"interest", "focus"}
                    else Message.role == "user",
                    Message.window_id == window.id,
                    Message.retracted_at.is_(None),
                    Message.memory_hidden_at.is_(None),
                    IdempotencyKey.result_ref.in_(refs),
                )
            )
        )
        require(verified == refs)


async def _validate_send(
    db: AsyncSession,
    settings: Settings,
    connector: Any,
    route: dict,
    origin: Source,
    msg: OutboundMessage,
) -> OutboundMessage:
    from ling.domains.consent.service import ConsentService
    from ling.domains.goals.service import commitment_source_available, commitment_source_ref

    require(origin.actor == settings.actor_id and origin.key and 0 <= origin.part <= 100)
    window = await _window(
        db, settings, route, msg.window_ref, msg.is_group, origin.subject,
        group_source=origin.key if origin.kind in {"attention.tick", "focus", "interest"} else None,
    )
    caps = connector.capabilities()
    require(caps.enabled and len(msg.text) <= caps.max_text_length and not msg.media_refs)
    require(caps.supports_group if msg.is_group else caps.supports_private)
    if origin.kind in {"proactive", "commitment", "schedule.replan"}:
        require(caps.supports_proactive)
    if not msg.is_group:
        require(
            not (
                msg.reply_to or msg.reply_target or msg.mentions or msg.actions or msg.poke_targets
            )
        )
    if origin.kind == "onebot.deferred_reply":
        require(not msg.is_group and not msg.attachments and origin.part == 1)
        await _deferred(db, settings, origin, window, msg)
    elif origin.kind == "proactive":
        require(not msg.is_group)
        await _proactive(db, settings, origin, window, msg, caps.max_text_length)
    elif origin.kind == "commitment":
        cid, _, revision = origin.key.partition("/")
        row = await db.get(CommitmentRow, cid, populate_existing=True)
        if not row or row.actor_id != origin.actor:
            raise Rejected
        # The worker persists the operation before handing it to the API
        # process. A pending receipt only allows that exact operation.
        require(
            (row.state == "active" and not row.delivery_operation_id)
            or (row.state == "uncertain" and row.delivery_operation_id == msg.operation_id)
        )
        require(
            not msg.is_group
            and not msg.attachments
            and origin.part == 0
            and revision == ((row.reminder_event_id or "") if row.previous_due_at else "")
            and row.subject_id == origin.subject
            and row.text == msg.text
            and row.due_at <= utcnow()
            and (not row.window_id or row.window_id == window.id)
        )
        if commitment_source_ref(row.source_event_ids):
            require(
                await db.scalar(
                    select(CommitmentRow.id).where(
                        CommitmentRow.id == row.id, commitment_source_available()
                    )
                )
            )
            require(await ConsentService(db).is_active(row.subject_id, "proactive_contact"))
    elif origin.kind in {"focus", "interest", "attention.tick"}:
        await _group(db, window, origin, msg)
    elif origin.kind == "schedule.replan":
        require(not msg.is_group and not msg.attachments and origin.part == 0)
        require(
            await db.scalar(
                select(IdempotencyKey.id).where(
                    IdempotencyKey.scope == "replan_notice", IdempotencyKey.key == origin.key
                )
            )
        )
        require(
            await db.scalar(
                select(Message.id).where(
                    Message.id == origin.message_id,
                    Message.window_id == window.id,
                    Message.role == "actor",
                    Message.text == msg.text,
                    Message.memory_hidden_at.is_(None),
                    Message.recalled_at.is_(None),
                )
            )
        )
    elif origin.kind == "reply" and origin.key.startswith("plan_"):
        turn = origin.key.removeprefix("plan_")
        require(not msg.is_group and not msg.attachments)
        require(
            await db.scalar(
                select(Operation.id).where(
                    Operation.kind == "delivery.pending",
                    Operation.actor_id == origin.actor,
                    Operation.subject_id == origin.subject,
                    Operation.state.in_(["proposed", "running"]),
                    Operation.payload["turn_id"].as_string() == turn,
                    Operation.payload["window_ref"].as_string() == msg.window_ref,
                )
            )
        )
        require(
            await db.scalar(
                select(Message.id).where(
                    Message.turn_id == turn,
                    Message.window_id == window.id,
                    Message.role == "actor",
                    Message.memory_hidden_at.is_(None),
                    Message.recalled_at.is_(None),
                    Message.text.contains(msg.text, autoescape=True),
                )
            )
        )
    else:
        raise Rejected
    if msg.attachments:
        from ling.capabilities.voice_reply import VoiceReplyService

        require(len(msg.attachments) == 1 and origin.message_id and not msg.text)
        audio = msg.attachments[0]
        require(audio.kind == "audio" and audio.ref == "message:" + origin.message_id)
        saved = await db.get(Message, origin.message_id)
        if not saved or not saved.audio_asset_id:
            raise Rejected
        require(
            saved.window_id == window.id
            and saved.role == "actor"
            and saved.speech_state == "ready"
            and not saved.recalled_at
            and not saved.memory_hidden_at
        )
        if origin.kind == "proactive":
            binding = await db.get(ProactiveDraftBinding, origin.key)
            meta = binding.snapshot or {} if binding else {}
            if meta.get("turn_id"):
                require(saved.turn_id == meta["turn_id"] and saved.id == meta.get("message_id")
                        and saved.attempt == meta.get("turn_attempt"))
            else:
                require(saved.turn_id == "proactive_" + origin.key)
        # The worker has already acquired a lease and still holds the blob lock
        # while awaiting IPC. Re-check the persisted grant without taking its lock.
        media = VoiceReplyService(db, settings=settings).media
        asset = await media.view_for_window(
            saved.audio_asset_id, requester_actor=origin.actor, requester_window=window.id
        )
        require(await media.verify_integrity(saved.audio_asset_id) and not audio.caption)
        return replace(
            msg,
            attachments=[
                audio.model_copy(
                    update={
                        "ref": str(media._abs_path(asset)),
                        "mime_type": asset.mime_type,
                    }
                )
            ],
        )
    return msg


async def _query(settings: Settings, route: dict, operation_id: str) -> ReceiptQuery:
    from ling.capabilities.onebot_ipc_effects import identify
    from ling.infra.onebot_identity import account_digest as _account_digest

    async with independent_session_scope() as db:
        op = await db.get(Operation, operation_id)
        if (
            not op
            or op.kind != "delivery"
            or op.actor_id != route["actor"]
            or op.state != "uncertain"
        ):
            raise Rejected
        p = op.payload
        require(
            p.get("channel") == "onebot"
            and p.get("instance") == route["namespace"]
            and p.get("onebot_account") == _account_digest(route["account"])
            and p.get("target_instance_id") == route["instance"]
        )
        # Older focus/interest reactions encode the input in reply_plan.
        origin = identify(op.actor_id, op.subject_id, p) if p.get("is_group") else None
        window = await _window(
            db, settings, route, p["window_ref"], p.get("is_group"), op.subject_id,
            group_source=origin.key if origin and origin.kind in {"attention.tick", "focus", "interest"} else None,
        )
        require(p.get("attention_window_id", window.id) == window.id)
        receipt = await db.scalar(
            select(DeliveryReceiptRow)
            .where(DeliveryReceiptRow.operation_id == op.id, DeliveryReceiptRow.channel == "onebot")
            .order_by(DeliveryReceiptRow.observed_at.desc())
            .limit(1)
        )
        mid = receipt.platform_message_id if receipt else None
        return ReceiptQuery(
            operation_id=op.id,
            platform_message_id=mid,
            window_ref=p["window_ref"],
            text_digest=p.get("text_digest"),
            sent_at=op.created_at,
            is_group=p.get("is_group"),
        )


async def execute(
    settings: Settings,
    connector: Any,
    route: dict,
    kind: str,
    payload: dict,
    validate: Callable[[], Awaitable[None]],
    deadline: float,
) -> dict:
    if kind == "send":
        require(set(payload) == {"message", "source"})
        msg = _MESSAGE.validate_python(payload["message"])
        origin = _SOURCE.validate_python(payload["source"])
        require(_MESSAGE.dump_python(msg, mode="json") == payload["message"])
        require(_SOURCE.dump_python(origin, mode="json") == payload["source"])
        async with independent_session_scope() as db:
            await db.execute(text("SET LOCAL lock_timeout = '250ms'"))
            outgoing = await _validate_send(db, settings, connector, route, origin, msg)

        async def preflight() -> None:
            async with independent_session_scope() as db:
                await db.execute(text("SET LOCAL lock_timeout = '250ms'"))
                require(
                    outgoing == await _validate_send(db, settings, connector, route, origin, msg)
                )
            await validate()

        result = await once(connector, outgoing, origin, validate=preflight, settings=settings)
        return result.model_copy(update={"detail": None}).model_dump(mode="json")
    if kind == "receipt":
        require(set(payload) == {"operation"})
        query = await _query(settings, route, payload["operation"])
        await validate()
        receipt = await connector.query_receipt(query)
        return receipt.model_copy(update={"detail": None}).model_dump(mode="json")
    if kind == "tool":
        from ling.kernel.channel_actions import KIND, dispatch

        require(set(payload) == {"operation"})
        async with independent_session_scope() as db:
            op = await db.get(Operation, payload["operation"])
            if not op or op.actor_id != settings.actor_id or op.kind != KIND:
                raise Rejected
            target = await db.get(Window, op.payload["target"])
            require(
                target
                and target.trusted_instance_key == ("onebot", route["instance"])
                and target.platform_account_ref == route["account"]
            )
            target_id = op.payload["target"]
        await validate()
        await dispatch(
            settings,
            payload["operation"],
            lambda w: connector if w.id == target_id else None,
            decision="execute",
        )
        return {}
    if kind == "read":
        require(set(payload) == {"query"})
        action = {"account": "get_login_info", "version": "get_version_info"}.get(payload["query"])
        if not action:
            raise Rejected
        await validate()
        return await connector.ws_transport.call(action, {}, timeout=remaining(deadline))
    raise Rejected
