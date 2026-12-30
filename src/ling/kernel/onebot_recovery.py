"""Opt-in OneBot recovery. The complete route in this phase is receive-only."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

if TYPE_CHECKING:
    from ling.kernel.onebot_fresh_reply import BoundPeer

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.orm import aliased

from ling.capabilities.channels import connector_for_instance
from ling.config import Settings
from ling.contracts.v1 import InteractionEnvelope, Modality, RecallEvent, TurnState, new_id
from ling.infra.db import session_scope
from ling.infra.models import (
    IdempotencyKey,
    Message,
    OneBotRecoveryInput,
    OneBotRecoveryReceiver,
    OneBotRecoveryRoute,
    User,
    Window,
    utcnow,
)
from ling.infra.onebot_identity import account_digest as _account_digest
from ling.kernel import onebot_group_pilot as gp
from ling.kernel.access import check_access
from ling.kernel.onebot_intake import admits, agreement, enabled_instances, peers
from ling.kernel.visibility import group_id_from_window_ref
from ling.settings.connector_overrides import current_access_snapshot

logger = logging.getLogger(__name__)

# Pending bodies cannot wait indefinitely for a configuration repair.
_PENDING_TTL = timedelta(hours=24)
_MAX_TEXT = 24_000
MODE = "receive_only"


async def require_archive_acl_schema(conn: AsyncConnection) -> None:
    """Fail production startup before intake on an unprotected schema, even with the flag off."""
    safe = await conn.scalar(text("""
        SELECT count(*) = 3
        FROM pg_constraint
        WHERE contype = 'c' AND convalidated AND (
            (conrelid = to_regclass('windows') AND conname = 'ck_windows_recovery_acl')
            OR (conrelid = to_regclass('users') AND conname = 'ck_users_no_archive_subject')
            OR (conrelid = to_regclass('subjects') AND conname = 'ck_subjects_no_archive_subject')
        )
    """))
    if not safe:
        raise RuntimeError("OneBot recovery archive requires Alembic revision 0115_recovery_archive_acl or newer")


GroupMode = Literal["ordinary", "receive_only", "paused_bound"]


def group_mode(*, enabled: bool, bound: bool) -> GroupMode:
    # Turning off intake/projection is not authority to send from an account
    # previously used for a quarantined route or to reuse unknown legacy history.
    if enabled:
        return "receive_only"
    return "paused_bound" if bound else "ordinary"


def group_event_kind(payload: Mapping[str, Any], *, resumed_group: bool = False) -> str | None:
    """Identify live group messages and context inputs subject to the intake fence."""
    if resumed_group:
        return "resume"
    kind = payload.get("post_type")
    if kind == "message" and payload.get("message_type") == "group":
        return "message"
    if kind == "notice" and payload.get("notice_type") == "group_recall":
        return "recall"
    if (kind == "notice" and payload.get("notice_type") == "notify"
            and payload.get("sub_type") == "poke" and payload.get("group_id")):
        return "poke"
    if kind == "notice" and payload.get("group_id"):
        from ling.kernel.onebot_notices import notice_kind

        if notice_kind(payload):
            return "notice"
    return None


async def bound_group_guard(app: Any, connector: Any, trusted: tuple[str, str] | None,
                            kind: str | None) -> dict[str, Any] | None:
    """Refuse unsafe fallback *before* normalizing/storing ids or entering Bridge.

    This is only an admission fence, not authorization to send, and it does not
    retroactively cancel ordinary work already admitted before a cutover.
    A durable positive binding must still fence another process after restart.
    No negative cache: a cache miss cannot outlive an owner's bind.
    """
    if kind is None or getattr(connector, "connector_id", None) != "onebot":
        return None
    settings = app.state.settings
    configured = enabled_instances(app)
    # Internal old ASR jobs might lack a stable instance key. A locally published
    # identity may be used to *refuse* a fallback, never to authorize capture.
    published = getattr(connector, "_ling_instance_key", None)
    if published is not None and trusted is not None and published != trusted:
        return {"accepted": False, "recovery": "unknown", "status": "rejected",
                "reason": "source_unverified"}
    key = trusted or published
    if key is None and getattr(app.state, "onebot_connector", None) is connector:
        key = ("onebot", "default")
    if key is not None and (key[0] != "onebot" or not key[1]):
        return {"accepted": False, "recovery": "unknown", "status": "rejected",
                "reason": "source_unverified"}
    locked = getattr(settings, "onebot_intake_locked", ())
    if locked and (key is None or key[1] in locked):
        return {"accepted": False, "recovery": "paused_bound", "status": "rejected",
                "reason": "bound_group_intake_paused"}
    if key is not None and key[1] in configured:
        if trusted is not None and kind in {"message", "recall"}:
            return None  # signed/epoch-bound durable receive() owns this branch
        return {"accepted": False, "recovery": MODE, "status": "rejected",
                "reason": "recovery_not_live"}
    try:
        if key is None:
            # Unknown old resume has no right to pick one of several bindings.
            if configured:
                return {"accepted": False, "recovery": "unknown", "status": "rejected",
                        "reason": "source_unverified"}
            async with session_scope() as db:
                bound = await db.scalar(select(OneBotRecoveryReceiver.epoch).where(
                    OneBotRecoveryReceiver.actor_id == settings.actor_id).limit(1)) is not None
        else:
            bound = await capture_receiver_epoch(settings.actor_id, key[1]) is not None
    except Exception as exc:
        logger.warning("OneBot group mode read failed type=%s", type(exc).__name__)
        return {"accepted": False, "recovery": "unknown", "status": "not_saved",
                "reason": "storage_unavailable"}
    if bound:
        if key is not None and kind in {"message", "recall"}:
            try:
                async with session_scope() as db:
                    await db.execute(update(OneBotRecoveryReceiver).where(
                        OneBotRecoveryReceiver.actor_id == settings.actor_id,
                        OneBotRecoveryReceiver.instance_id == key[1],
                    ).values(paused_at=utcnow(), paused_count=OneBotRecoveryReceiver.paused_count + 1))
            except Exception as exc:
                logger.warning("群接收暂停计数不可用 type=%s", type(exc).__name__)
        # Paused traffic never reaches normal message diagnostics. Do not log
        # sender, group, message contents or platform identifiers here.
        if kind == "message":
            logger.warning(
                "OneBot 群消息接收已暂停，未入库。请核对已绑定实例的群消息恢复配置。",
                extra={"event_name": "bound_group_intake_paused"},
            )
        return {"accepted": False, "recovery": "paused_bound", "status": "rejected",
                "reason": "bound_group_intake_paused"}
    return None


def applies(settings: Settings, connector: Any, trusted: tuple[str, str] | None,
            payload: Mapping[str, Any], *, enabled: frozenset[str] | None = None) -> bool:
    return (getattr(connector, "connector_id", None) == "onebot"
            and trusted is not None and trusted[0] == "onebot"
            and trusted[1] in (enabled if enabled is not None else getattr(settings, "onebot_recovery_instances", ()))
            and group_event_kind(payload) in {"message", "recall"})


def _stable_id(value: object, *, signed: bool = False) -> str | None:
    if type(value) not in {str, int}:
        return None
    result = str(value)
    digits = result[1:] if signed and result.startswith("-") else result
    return result if len(result) <= 32 and digits.isascii() and digits.isdecimal() else None


async def _lock_receiver(session: AsyncSession, actor_id: str, instance_id: str) -> None:
    # Serialize admission, owner rebind, revoke and projection for this stream.
    # No await of a model/platform within this transaction. A crash releases the lock.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"onebot-recovery:{actor_id}:{instance_id}"},
    )


async def _active_owner(session: AsyncSession, subject_id: str) -> bool:
    owner = await session.scalar(select(User.id).where(
        User.subject_id == subject_id, User.role == "owner", User.disabled.is_(False)
    ).limit(1))
    return owner is not None


async def bind_receiver(app: Any, connector: Any, instance_id: str, *,
                        owner_subject_id: str, expected_epoch: int,
                        rotate_generation: bool = False) -> tuple[int | None, str]:
    # Do not accept an account identifier supplied by the owner UI or by an event.
    settings = app.state.settings
    if instance_id not in enabled_instances(app):
        return None, "recovery_not_enabled"
    verify = getattr(connector, "verified_recovery_receiver", None)
    account = _stable_id(await verify(refresh=True)) if callable(verify) else None
    if not account or getattr(connector, "_ling_runtime_active", True) is False:
        return None, "receiver_unverified"
    async with session_scope() as db:
        await _lock_receiver(db, settings.actor_id, instance_id)
        if not await _active_owner(db, owner_subject_id):
            return None, "owner_unavailable"
        if getattr(connector, "_ling_runtime_active", True) is False:
            return None, "receiver_unverified"
        key = (settings.actor_id, instance_id)
        row = await db.get(OneBotRecoveryReceiver, key)
        accounts_match = row is not None and row.account_digest == _account_digest(account)
        if row is not None and row.owner_subject_id != owner_subject_id:
            return None, "binding_not_found"
        if expected_epoch != (row.epoch if row is not None else 0):
            return None, "binding_epoch_changed"
        if row is None:
            row = OneBotRecoveryReceiver(
                actor_id=settings.actor_id, instance_id=instance_id,
                owner_subject_id=owner_subject_id, account_digest=_account_digest(account),
                epoch=1, updated_at=utcnow(),
            )
            db.add(row)
        elif not accounts_match or rotate_generation:
            old_route_ids = select(OneBotRecoveryRoute.id).where(
                OneBotRecoveryRoute.actor_id == settings.actor_id,
                OneBotRecoveryRoute.instance_id == instance_id,
                OneBotRecoveryRoute.epoch == row.epoch,
            )
            await db.execute(update(OneBotRecoveryInput).where(
                OneBotRecoveryInput.route_id.in_(old_route_ids),
                OneBotRecoveryInput.status == "saved",
            ).values(ciphertext=None, status="discarded", reason="retired_receiver_epoch"))
            if row.intake_enabled is not None:
                row.intake_revision += 1
                row.intake_since = None
                row.intake_live = False
            row.account_digest = _account_digest(account)
            row.epoch += 1
            row.updated_at = utcnow()
        await db.flush()
        return row.epoch, MODE


async def _observable(db: AsyncSession, settings: Settings, sender: str, group_id: str) -> bool:
    policy = await current_access_snapshot(db, settings=settings)
    return check_access(sender, mode=policy.mode, allow_list=policy.allow_list,
                        group_id=group_id, allow_groups=policy.allow_groups).observable


def _result(status: str, *, accepted: bool = False, **kwargs: Any) -> dict[str, Any]:
    return {"accepted": accepted, "recovery": MODE, "status": status,
            "reply_attempted": False, **kwargs}


async def capture_receiver_epoch(actor_id: str, instance_id: str) -> int | None:
    async with session_scope() as db:
        return await db.scalar(select(OneBotRecoveryReceiver.epoch).where(
            OneBotRecoveryReceiver.actor_id == actor_id,
            OneBotRecoveryReceiver.instance_id == instance_id,
        ))


async def receive(app: Any, connector: Any, instance_id: str, payload: dict,
                  envelope: InteractionEnvelope | RecallEvent, *, verified_transport: bool,
                  connection_epoch: int | None = None, pilot: gp.Pilot | None = None,
                  recovery_peer: BoundPeer | None = None) -> dict[str, Any]:
    """Persist a verified group message or recall: do not enqueue model/tool work."""
    if not verified_transport:
        return _result("rejected", reason="transport_unverified")
    settings = app.state.settings
    if instance_id not in enabled_instances(app):
        return _result("rejected", reason="recovery_not_enabled")
    payload_id = _stable_id(payload.get("self_id"))
    group = _stable_id(payload.get("group_id"))
    if not payload_id or not group or group_id_from_window_ref(envelope.window_ref) != group:
        return _result("rejected", reason="source_invalid")
    recall = isinstance(envelope, RecallEvent)
    platform_id = _stable_id(payload.get("message_id"), signed=True)
    if isinstance(envelope, RecallEvent) and (not platform_id or envelope.platform_message_id != platform_id):
        return _result("rejected", reason="recall_invalid")
    if not recall and payload.get("message_id") is not None and platform_id is None:
        return _result("rejected", reason="message_id_invalid")
    sender = _stable_id(envelope.account_ref) if isinstance(envelope, InteractionEnvelope) else None
    if not recall and (not sender or sender == payload_id):
        return _result("rejected", reason="access_denied")
    # Capture the epoch before any asynchronous API identity probe. If the account
    # switches away and back in the interim, the event must not cross the fence.
    try:
        capture_epoch = await capture_receiver_epoch(settings.actor_id, instance_id)
    except Exception as exc:
        logger.warning("OneBot recovery binding read failed type=%s", type(exc).__name__)
        return _result("not_saved", reason="storage_unavailable")
    if capture_epoch is None or (connection_epoch is not None and connection_epoch != capture_epoch):
        return _result("rejected", reason="receiver_not_bound")
    verify = getattr(connector, "verified_recovery_receiver", None)
    account = (pilot.account if pilot is not None and pilot.current() else
               _stable_id(await verify()) if callable(verify) else None)
    if not account:
        return _result("not_saved", reason="receiver_unverified")
    if account != payload_id or getattr(connector, "_ling_runtime_active", True) is False:
        return _result("rejected", reason="receiver_mismatch")

    plain = None
    if isinstance(envelope, InteractionEnvelope):
        display = envelope.display_text or "".join(
            part.text or "" for part in envelope.parts if part.modality == Modality.text
        )
        if not display.strip():
            display = "[附件：此接收模式不提取媒体]" if envelope.media_refs else "[群消息无文字]"
        if len(display) > _MAX_TEXT:
            return _result("rejected", reason="message_too_large")
        # Only normalized display text and sender for permission replay. Do not put
        # raw payloads, vendor media URLs/tokens or configuration in this envelope.
        plain = json.dumps({"sender": sender, "body": display}, ensure_ascii=False)

    try:
        async with session_scope() as db:
            await _lock_receiver(db, settings.actor_id, instance_id)
            bound = await db.get(OneBotRecoveryReceiver, (settings.actor_id, instance_id))
            if (bound is None or bound.epoch != capture_epoch or bound.account_digest != _account_digest(account)
                    or not await _active_owner(db, bound.owner_subject_id)
                    or getattr(connector, "_ling_runtime_active", True) is False):
                return _result("rejected", reason="receiver_not_bound")
            if bound.intake_enabled and bound.intake_since and not agreement(
                await peers(db, bound.actor_id), settings, bound,
            ).ready:
                # A heartbeat can expire between API polls. End this interval even
                # if the worker returns before the next poll, so a retry stays old.
                bound.intake_since = None
            if not admits(app, bound):
                bound.paused_count += 1
                bound.paused_at = utcnow()
                return _result("rejected", reason="bound_group_intake_paused")
            if sender is not None and not await _observable(db, settings, sender, group):
                return _result("rejected", reason="access_denied")
            live = admits(app, bound, live=True)
            if not recall and bound.intake_since is not None:
                # OneBot stamps whole seconds. Never replay an older input as a fresh decision.
                stamp = payload.get("time")
                if type(stamp) is not int or stamp <= int(bound.intake_since.timestamp()):
                    return _result("rejected", reason="before_intake")
            if not live:
                pilot = None
            route = await db.scalar(select(OneBotRecoveryRoute).where(
                OneBotRecoveryRoute.actor_id == settings.actor_id,
                OneBotRecoveryRoute.instance_id == instance_id,
                OneBotRecoveryRoute.epoch == bound.epoch,
                OneBotRecoveryRoute.group_id == group,
            ))
            if route is None:
                route = OneBotRecoveryRoute(id=new_id("qroute"), actor_id=settings.actor_id,
                                            instance_id=instance_id, epoch=bound.epoch, group_id=group)
                db.add(route)
                await db.flush()
            # Shared route arbitration covers earlier epochs and legacy numeric spellings;
            # an ordinary claim is never derived from "the new window was empty".
            if platform_id is not None:
                prior_query = select(OneBotRecoveryInput).join(OneBotRecoveryRoute).where(
                    OneBotRecoveryRoute.actor_id == settings.actor_id,
                    OneBotRecoveryRoute.instance_id == instance_id,
                    OneBotRecoveryRoute.group_id == group,
                    OneBotRecoveryInput.platform_id.in_(gp.spellings(platform_id)),
                )
                if recall or pilot is None:
                    # Existing capture-only behavior in other groups/epochs.
                    prior_query = prior_query.where(OneBotRecoveryInput.route_id == route.id)
                priors = list((await db.scalars(prior_query)).all())
            else:
                priors = []
            if priors:
                result = {}
                for prior in priors:
                    if recall and prior.status == "ordinary_claimed":
                        from ling.domains.conversation.service import ConversationService

                        await ConversationService(db, actor_id=settings.actor_id).retract_message(
                            window_ref=pilot.target if pilot is not None else f"{connector.instance_id}:group:{group}",
                            platform_message_id=str(int(platform_id)),  # type: ignore[arg-type]
                            trusted_instance_key=("onebot", instance_id),
                        )
                    result = await _record(db, app, route, prior, envelope, account, platform_id, plain)
            elif (pilot is not None and pilot.current() and platform_id is not None
                    and isinstance(envelope, InteractionEnvelope)):
                result = await gp.reserve(db, route, envelope, pilot, platform_id)
            else:
                result = await _record(db, app, route, None, envelope, account, platform_id, plain)
    except Exception as exc:
        # No raw SQL parameters, provider error, sender, group or body in this log.
        logger.warning("OneBot recovery could not commit type=%s", type(exc).__name__)
        return _result("not_saved", reason="storage_unavailable")
    # Receipt already committed. Never reach this fixture from projection/replay
    # or in a production app, even if a test helper is accidentally installed.
    if (live and settings.env == "test" and settings.test_mode and connection_epoch is not None
            and isinstance(envelope, InteractionEnvelope)
            and getattr(app.state, "_onebot_fresh_group_fixture", None) is not None):
        from ling.kernel.onebot_fresh_fixture import after_fresh_receipt

        await after_fresh_receipt(app, connector, instance_id, payload, envelope, account=account,
                                  group=group, connection_epoch=connection_epoch, result=result)
    # Recovery ACK and projection are separate from any fresh reply. Only
    # the first live, committed receipt can offer the in-memory fresh text.
    if (live and pilot is None and recovery_peer is not None and connection_epoch is not None
            and isinstance(envelope, InteractionEnvelope) and sender and settings.onebot_fresh_mention_route):
        from ling.kernel.onebot_fresh_reply import offer

        offer(app, connector, recovery_peer, instance_id, account, group, connection_epoch,
              payload, envelope, result)
    return result



def _source_labels(app: Any, route: OneBotRecoveryRoute, account: str, sender: str | None,
                   platform_id: str | None) -> dict[str, str | None]:
    # Called only after receive() has matched the connector proof to the locked binding.
    # Namespace every identifier: an equal integer in two roles is not an identity link.
    def tag(kind: str, *ids: str) -> str:
        data = json.dumps([route.actor_id, route.instance_id, kind, account, *ids],
                          ensure_ascii=True, separators=(",", ":")).encode()
        return app.state.secret_box.onebot_source_label(data)

    return {"platform": "onebot", "instance": route.instance_id,
            "connected_account": tag("account"), "sender": tag("sender", sender) if sender else None,
            "room": tag("room", route.group_id),
            "platform_message": tag("message", route.group_id, platform_id) if platform_id else None}



async def _record(db: AsyncSession, app: Any, route: OneBotRecoveryRoute,
                  prior: OneBotRecoveryInput | None, envelope: InteractionEnvelope | RecallEvent,
                  account: str, platform_id: str | None, plain: str | None) -> dict[str, Any]:
    is_recall = isinstance(envelope, RecallEvent)
    if prior is not None:
        if is_recall and prior.status != "withdrawn":
            prior.status = "withdrawn"
            prior.reason = "platform_recall"
            prior.ciphertext = None
            if prior.message_id is not None:
                message = await db.get(Message, prior.message_id)
                if message is not None:
                    message.text = ""
                    message.retracted_after_seen = False
                    message.retracted_at = utcnow()
        return _result(prior.status, accepted=True, duplicate=True, event_id=prior.id)
    legacy = False
    if platform_id is not None and not is_recall:
        legacy = bool(await db.scalar(select(IdempotencyKey.id).where(
            IdempotencyKey.scope == f"connector:onebot:{route.instance_id}",
            IdempotencyKey.key == f"{account}:{platform_id}",
        )))
    # A legacy key does not prove a saved message or receipt. Do not replay it or
    # manufacture a match to legacy history when the source cannot be proven.
    row = OneBotRecoveryInput(
        id=new_id("qrecv"), route_id=route.id, platform_id=platform_id,
        source_labels=_source_labels(app, route, account,
                                     envelope.account_ref if isinstance(envelope, InteractionEnvelope) else None,
                                     platform_id),
        occurred_at=envelope.occurred_at, received_at=utcnow(),
        status="withdrawn" if is_recall else "legacy_unconfirmed" if legacy else "saved",
        reason="platform_recall" if is_recall else "legacy_claim_unverified" if legacy else
        "missing_platform_id" if platform_id is None else None,
        ciphertext=app.state.secret_box.encrypt(plain) if plain is not None and not legacy else None,
        mentions_actor=envelope.mentions_actor if isinstance(envelope, InteractionEnvelope) else None,
    )
    db.add(row)
    await db.flush()
    return _result(row.status, accepted=True, event_id=row.id, stable_id=platform_id is not None)


_PROJECTION_ERRORS = {"payload_unavailable", "window_mismatch"}


class _BlockedHead(NamedTuple):
    ordinal: int


def _pause(row: OneBotRecoveryInput, reason: str) -> _BlockedHead:
    # The same receipt can carry a fresh decision or delivery outcome. Never
    # overwrite it with a temporary archive error.
    if row.reason is None or row.reason in _PROJECTION_ERRORS or row.reason == "missing_platform_id":
        row.reason = reason
    return _BlockedHead(row.ordinal)


async def _project_one(db: AsyncSession, app: Any, instance_id: str, *,
                       proved_epoch: int, account_digest: str | None,
                       after: int, wrap: bool) -> bool | _BlockedHead:
    settings = app.state.settings
    await _lock_receiver(db, settings.actor_id, instance_id)
    bound = await db.get(OneBotRecoveryReceiver, (settings.actor_id, instance_id))
    if bound is None or bound.epoch != proved_epoch or not admits(app, bound):
        return False
    pending = (
        select(OneBotRecoveryInput, OneBotRecoveryRoute)
        .join(OneBotRecoveryRoute, OneBotRecoveryInput.route_id == OneBotRecoveryRoute.id)
        .where(OneBotRecoveryRoute.actor_id == settings.actor_id,
               OneBotRecoveryRoute.instance_id == instance_id, OneBotRecoveryInput.status == "saved")
        .order_by(OneBotRecoveryInput.ordinal).limit(1)
        .with_for_update(of=OneBotRecoveryInput)
    )
    eligible = pending
    if after:
        # Skip whole routes with an earlier pending head, never a single body.
        # Re-evaluate under the receiver lock: another drainer or a recall may
        # already have removed that head. No queue claim survives this transaction.
        earlier = aliased(OneBotRecoveryInput)
        eligible = pending.where(~select(earlier.ordinal).where(
            earlier.route_id == OneBotRecoveryRoute.id,
            earlier.status == "saved", earlier.ordinal <= after,
        ).exists())
    chosen = (await db.execute(eligible)).first()
    if chosen is None and wrap:
        chosen = (await db.execute(pending)).first()
    if chosen is None:
        return False
    row, route = chosen
    if route.epoch != bound.epoch or not await _active_owner(db, bound.owner_subject_id):
        return _discard(row, "receiver_changed")
    if row.received_at < utcnow() - _PENDING_TTL:
        return _discard(row, "retention_elapsed")
    if account_digest is None or account_digest != bound.account_digest:
        # Temporary login/config mismatch is not permission to attach old messages.
        return False
    if row.ciphertext is None:
        return _discard(row, "payload_unavailable")
    try:
        body = json.loads(app.state.secret_box.decrypt(row.ciphertext))
        sender, display = body["sender"], body["body"]
        if not isinstance(sender, str) or not isinstance(display, str):
            raise ValueError("invalid recovery payload")
    except Exception:
        # A rolling key change can be temporary. Do not silently destroy accepted
        # content before TTL; let the operator restore the old key or wait for expiry.
        return _pause(row, "payload_unavailable")
    if not await _observable(db, app.state.settings, sender, route.group_id):
        return _discard(row, "access_revoked")
    return await _attach_projection(db, settings, bound, route, row, display)


def _discard(row: OneBotRecoveryInput, reason: str) -> bool:
    row.status = "discarded"
    row.reason = reason
    row.ciphertext = None
    return True


async def _attach_projection(db: AsyncSession, settings: Settings, bound: OneBotRecoveryReceiver,
                             route: OneBotRecoveryRoute, row: OneBotRecoveryInput, display: str) -> bool | _BlockedHead:
    window = await db.get(Window, route.window_id, with_for_update=True) if route.window_id else None
    if window is not None and (
        window.actor_id != route.actor_id
        or window.recovery_owner_subject_id != bound.owner_subject_id
        or not (window.connector_window_ref or "").startswith(f"recovery/{route.id}/")
    ):
        return _pause(row, "window_mismatch")
    if window is None or window.archived:
        window_id = new_id("win")
        window = Window(
            id=window_id, actor_id=settings.actor_id, persona_id=settings.persona_id,
            subject_id=f"qrecwin:{window_id}", recovery_owner_subject_id=bound.owner_subject_id,
            title=f"QQ 群 {route.group_id} · 仅接收",
            display_name_override=f"QQ 群 {route.group_id} · 仅接收",
            channel="onebot", visibility="admin_only", origin_status="unknown",
            # Deliberately NOT a valid protocol reference. Legacy lookup never finds
            # this window by group, title or an account generation.
            connector_window_ref=f"recovery/{route.id}/{row.id}",
        )
        db.add(window)
        await db.flush()
        route.window_id = window.id
    # A receive-only message never becomes unseen, a prompt input, or a turn. The
    # stopped state also excludes it from existing history selection on binary rollback.
    sequence = await db.scalar(select(Message.sequence).where(Message.window_id == window.id)
                               .order_by(Message.sequence.desc()).limit(1))
    message = Message(
        id=new_id("msg"), window_id=window.id, role="user", state=TurnState.stopped.value,
        sequence=(sequence or 0) + 1, text=display, recovery_record_only=True,
        created_at=row.occurred_at or row.received_at,
    )
    db.add(message)
    await db.flush()
    row.message_id = message.id
    row.status = "projected"
    row.ciphertext = None
    if row.reason in _PROJECTION_ERRORS:
        row.reason = "missing_platform_id" if row.platform_id is None else None
    window.message_count = int(window.message_count or 0) + 1
    window.last_message_at = row.received_at
    window.updated_at = utcnow()
    return True


async def drain(app: Any, *, max_per_instance: int = 16,
                instance_only: str | None = None, only_epoch: int | None = None) -> int:
    """Atomic bounded projection: no abandoned claim, and no network operation."""
    count = 0
    settings = app.state.settings
    # One scheduling hint per receiver, never an authorization or acknowledgement.
    # Without it a full batch of blocked groups would starve the next group forever.
    if not hasattr(app.state, "onebot_projection_resume"):
        app.state.onebot_projection_resume = {}
    resume: dict[str, tuple[int, int]] = app.state.onebot_projection_resume
    for instance_id in sorted(enabled_instances(app)):
        if instance_only is not None and instance_id != instance_only:
            continue
        async with session_scope() as db:
            pending_epoch = await db.scalar(select(OneBotRecoveryReceiver.epoch)
                .join(OneBotRecoveryRoute,
                      (OneBotRecoveryRoute.actor_id == OneBotRecoveryReceiver.actor_id)
                      & (OneBotRecoveryRoute.instance_id == OneBotRecoveryReceiver.instance_id))
                .join(OneBotRecoveryInput, OneBotRecoveryInput.route_id == OneBotRecoveryRoute.id)
                .where(OneBotRecoveryReceiver.actor_id == settings.actor_id,
                       OneBotRecoveryReceiver.instance_id == instance_id,
                       OneBotRecoveryInput.status == "saved").limit(1))
        if pending_epoch is None or (only_epoch is not None and pending_epoch != only_epoch):
            continue
        connector = connector_for_instance(app, "onebot", instance_id)
        verify = getattr(connector, "verified_recovery_receiver", None)
        account = _stable_id(await verify()) if callable(verify) else None
        if connector is None or getattr(connector, "_ling_runtime_active", True) is False:
            account = None
        epoch, after = resume.pop(instance_id, (0, 0))
        if epoch != pending_epoch:
            after = 0
        for index in range(max_per_instance):
            if connector is not None and getattr(connector, "_ling_runtime_active", True) is False:
                break
            async with session_scope() as db:
                outcome = await _project_one(
                    db, app, instance_id, proved_epoch=pending_epoch,
                    account_digest=_account_digest(account) if account else None,
                    after=after, wrap=bool(after and index == 0),
                )
            if isinstance(outcome, _BlockedHead):
                after = outcome.ordinal
                if index + 1 == max_per_instance:
                    resume[instance_id] = (pending_epoch, after)
            elif outcome:
                count += 1
            else:
                break
    return count


async def worker_loop(app: Any) -> None:
    while True:
        try:
            count = await drain(app)
        except Exception as exc:
            logger.warning("OneBot recovery projection paused type=%s", type(exc).__name__)
            count = 0
        await asyncio.sleep(0.2 if count else 1.0)
