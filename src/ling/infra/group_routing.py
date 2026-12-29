"""Serialize only the choice of receiving account. Dispatch and model work happen after commit."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import NamedTuple, Protocol

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ling.infra.group_identity import (
    Route,
    current_group,
    forget_before,
    interval,
    on_hold,
    primary,
    routes,
)
from ling.infra.models import (
    ConnectorConfigHead,
    ConnectorInstance,
    GroupArrival,
    GroupAssignment,
    GroupIdentity,
    GroupSource,
    IdempotencyKey,
    Message,
    Window,
    utcnow,
)
from ling.infra.platform_messages import FOCUSED_ACCOUNT_KEY, PLATFORM_MESSAGE_ID_SCOPE
from ling.infra.security import new_id


class ManagedReceiver(NamedTuple):
    account: str
    instance: str | None
    generation: int


class RoutingInput(Protocol):
    """Only the native addressing and time fields are used to select a route."""

    external_event_id: str
    account_ref: str | None
    received_at: datetime | None
    occurred_at: datetime | None
    reply_to: str | None
    mentions_actor: bool
    platform_mentions_complete: bool
    platform_mention_refs: list[str] | None


def _key(*items: object) -> str:
    return hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()


def event_id(window_id: str, event: str) -> str:
    return _key("group-arrival", window_id, event)


def _state(group: GroupIdentity, entries: list[Route]) -> tuple[str, str | None, dict]:
    normal = primary(group, entries)
    chosen = normal.window.id if normal and not group.paused else None
    participants = {
        r.window.id: {"instance": r.source.instance, "account": r.source.receiver,
                      "enabled": r.usable, "generation": r.generation}
        for r in entries if r.source.evidence == "native"
    }
    return _fingerprint(group, chosen, participants), chosen, participants


def _fingerprint(group: GroupIdentity, chosen: str | None, participants: dict) -> str:
    stamp = _key(chosen, participants, group.paused)
    if cutoff := (group.settings or {}).get("forgotten"):
        stamp = _key(stamp, cutoff)
    return stamp


def _only_added(group: GroupIdentity, active: GroupAssignment, chosen: str | None, participants: dict) -> bool:
    # Discovering another native window is not a handoff. Compare the entire
    # previous roster, including generations, the actual primary, pause and
    # forget boundaries. A changed or removed participant still ends the era.
    previous = active.receivers["routes"]
    return (
        previous.keys() < participants.keys()
        and active.fingerprint == _fingerprint(group, chosen, {wid: participants[wid] for wid in previous})
    )


async def assignment(
    db: AsyncSession, group: GroupIdentity, entries: list[Route], *, change: bool = False,
    at: datetime | None = None,
) -> GroupAssignment:
    """The caller holds the group lock. A reconnect with the same proof keeps the assignment."""
    stamp, chosen, participants = _state(group, entries)
    active = await db.scalar(select(GroupAssignment).where(
        GroupAssignment.group_id == group.id, GroupAssignment.ended_at.is_(None),
    ).execution_options(populate_existing=True))
    automatic = group.primary_window is None
    if active and (active.fingerprint == stamp or (not change and _only_added(group, active, chosen, participants))):
        if active.fingerprint != stamp or active.receivers.get("automatic") != automatic:
            active.receivers = {**active.receivers, "routes": participants, "automatic": automatic}
            active.fingerprint = stamp
            await db.flush()
        return active
    now = at or utcnow()
    if active:
        active.ended_at = now
        await db.flush()
    # A new mirror that has never handled an event must not create a blind
    # interval for the primary. A real handoff closes the old interval.
    boundary = now if change or (active and active.primary_window != chosen) else None
    previous = active.receivers.get("boundary") if active else None
    row = GroupAssignment(
        id=new_id("gassign"), group_id=group.id, primary_window=chosen, started_at=now, fingerprint=stamp,
        receivers={"routes": participants, "automatic": automatic,
                   "boundary": boundary.isoformat() if boundary else previous},
    )
    db.add(row)
    await db.flush()
    return row


async def _quoted_account(
    db: AsyncSession, window: Window, native_id: str, accounts: set[str],
) -> tuple[str | None, bool]:
    """Only a unique, confirmed local original may direct a reply to a bot."""
    sender = aliased(IdempotencyKey)
    found = (await db.execute(select(Message, sender.result_ref).join(
        IdempotencyKey, and_(IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE, IdempotencyKey.key == Message.id),
    ).outerjoin(sender, and_(sender.key == Message.id, sender.scope == FOCUSED_ACCOUNT_KEY)).where(
        Message.window_id == window.id, IdempotencyKey.result_ref == native_id,
    ).limit(2))).all()
    if len(found) != 1:
        return None, False
    original, account = found[0]
    if original.retracted_at or original.recalled_at or original.memory_hidden_at or original.state != "completed":
        return None, False
    if original.role == "actor":
        return (window.platform_account_ref, True) if original.delivery_confirmed_at else (None, False)
    return (account if account in accounts else None), original.role == "user"


async def _earlier_receiver(
    db: AsyncSession, group: GroupIdentity, first: Route, addresses: set[str],
    entries: list[Route], known: set[ManagedReceiver],
) -> bool:
    """An earlier named receiver can still be creating its first window.

    Never grant it an action without its own native receipt. Only defer a
    lower-ranked copy when the earlier instance is still live and current.
    """
    # One QQ number can itself be connected on two overlapping instances.
    established = {(r.source.instance, r.source.receiver) for r in entries if r.source.evidence == "native"}
    pending = {
        r.instance: r.generation for r in known
        if r.account in addresses and r.instance and not on_hold(group.settings, r.instance)
        and (r.instance, r.account) not in established and (r.instance, r.account) < first.order[:2]
    }
    if not pending:
        return False
    slot, head = ConnectorInstance, ConnectorConfigHead
    current = await db.execute(
        select(slot.instance_id, head.generation).select_from(slot)
        .outerjoin(head, and_(head.scope == slot.scope, head.instance_id == slot.instance_id))
        .where(slot.scope == "onebot", slot.instance_id.in_(pending),
               slot.enabled.is_(True), slot.deleted_at.is_(None))
    )
    return any(pending[key] == (generation or 0) for key, generation in current)


async def choose(
    db: AsyncSession, window: Window, envelope: RoutingInput, *, active: GroupAssignment,
    group: GroupIdentity, entries: list[Route], known: set[ManagedReceiver],
) -> tuple[str | None, str]:
    related = {r.account for r in known} | {entry.source.receiver for entry in entries if entry.source.evidence == "native"}
    if envelope.account_ref in related:
        return None, "associated_sender"
    if not active.primary_window:
        return None, "paused"
    boundary = active.receivers.get("boundary")
    if boundary and (not envelope.occurred_at or envelope.occurred_at.tzinfo is None
                     or envelope.occurred_at < datetime.fromisoformat(boundary)):
        return None, "before_switch"
    addresses = set(envelope.platform_mention_refs or ()) & related
    if envelope.mentions_actor and window.platform_account_ref:
        addresses.add(window.platform_account_ref)
    if not envelope.platform_mentions_complete and len(related) > 1:
        return None, "ambiguous"
    basis = "mention"
    if not addresses and envelope.reply_to:
        target, resolved = await _quoted_account(db, window, envelope.reply_to, related)
        if target:
            addresses = {target}
            basis = "reply"
        elif not resolved and len(related) > 1:
            return None, "unknown_quote"
    if addresses:
        subset = [r for r in entries if r.source.receiver in addresses and r.usable]
        if not subset:
            return None, "unavailable_target"
        first = min(subset, key=lambda r: (r.window.id != active.primary_window, r.order))
        if (basis == "mention" and first.window.id != active.primary_window
                and await _earlier_receiver(db, group, first, addresses, entries, known)):
            return None, "pending_target"
        return first.window.id, basis
    return active.primary_window, "ordinary"


async def arrive(
    db: AsyncSession, window: Window, envelope: RoutingInput, *, native_id: str | None,
    known: set[ManagedReceiver], verified_event: str | None = None,
) -> GroupArrival | None:
    """Only pass a cross-receiver key supplied by a trusted provider, never a raw OneBot message_id."""
    group = await current_group(db, window.id, lock=True, include_excluded=True)
    if not group:
        return None
    key = event_id(window.id, envelope.external_event_id)
    existing = await db.get(GroupArrival, key, populate_existing=True)
    if existing:
        return existing
    entries = await routes(db, group.id)
    own = next((item for item in entries if item.window.id == window.id), None)
    if not own:
        return None
    active = await assignment(db, group, entries)
    chosen, reason = await choose(db, window, envelope, active=active, group=group, entries=entries, known=known)
    if chosen and chosen != window.id:
        reason = "secondary"
    event = _key(group.namespace, group.external_id, verified_event) if verified_event else None
    withdrawn = None
    if event:
        priors = list(await db.scalars(select(GroupArrival).where(
            GroupArrival.group_id == group.id, GroupArrival.event_key == event,
        )))
        withdrawn = next((r.recalled_at for r in priors if r.recalled_at is not None), None)
        if any(r.admitted or r.recalled_at or r.assignment_id != active.id for r in priors):
            chosen, reason = None, "already_handled"
    before = forget_before(group, window.subject_id)
    if before and (not envelope.occurred_at or envelope.occurred_at.tzinfo is None or envelope.occurred_at <= before):
        chosen, reason = None, "forgotten"
    item = GroupArrival(
        id=key, group_id=group.id, assignment_id=active.id, window_id=window.id,
        receiver=own.source.receiver, generation=own.generation, event_key=event,
        native_id=native_id if native_id and len(native_id) <= 128 else None,
        admitted=chosen == window.id and own.usable, reason=reason, recalled_at=withdrawn,
        occurred_at=envelope.occurred_at, received_at=envelope.received_at or utcnow(),
    )
    db.add(item)
    await db.flush()
    return item


async def withdraw_copies(
    db: AsyncSession, window_id: str, originals: list[str], now: datetime,
) -> list[Message]:
    """Propagate a platform withdrawal only along a unique independently attested correspondence."""
    if len(originals) != 1:
        return []
    origin = await db.scalar(select(GroupArrival).where(
        GroupArrival.window_id == window_id, GroupArrival.message_id == originals[0],
    ))
    if not origin:
        return []
    await db.scalar(select(GroupIdentity.id).where(GroupIdentity.id == origin.group_id).with_for_update())
    origin.recalled_at = now
    if not origin.event_key:
        return []
    rows = await db.scalars(select(GroupArrival).where(
        GroupArrival.group_id == origin.group_id, GroupArrival.event_key == origin.event_key,
    ).order_by(GroupArrival.id).with_for_update())
    related = set()
    for row in rows:
        row.recalled_at = row.recalled_at or now
        if row.message_id and row.message_id != origin.message_id:
            related.add(row.message_id)
    if not related:
        return []
    return list(await db.scalars(select(Message).where(
        Message.id.in_(related), Message.retracted_at.is_(None),
    ).order_by(Message.id).with_for_update()))


def eligible():
    """An old unread may still be inspected but must not launch an action on the new account."""
    invalid = select(GroupArrival.id).join(
        GroupAssignment, GroupAssignment.id == GroupArrival.assignment_id,
    ).where(
        GroupArrival.message_id == Message.id,
        or_(GroupArrival.admitted.is_(False), GroupArrival.recalled_at.is_not(None),
            GroupAssignment.ended_at.is_not(None)),
    ).correlate(Message).exists()
    blocked = select(GroupSource.id).join(GroupIdentity, GroupIdentity.id == GroupSource.group_id).where(
        interval(), or_(GroupIdentity.paused.is_(True), GroupIdentity.ended_at.is_not(None), GroupSource.excluded.is_(True)),
    ).correlate(Message).exists()
    return and_(Message.recovery_record_only.is_(False), Message.memory_hidden_at.is_(None), ~invalid, ~blocked)


async def permitted(
    db: AsyncSession, window_id: str, *, source_id: str | None = None, turn_id: str | None = None,
    arrival_id: str | None = None, proactive: bool = False,
) -> bool:
    """Check the current receiver before each side effect. This is not used for receipt lookup."""
    group = await current_group(db, window_id, include_excluded=True)
    if group is None:
        return not arrival_id and not await db.scalar(select(GroupSource.id).where(
            GroupSource.window_id == window_id, GroupSource.through_sequence.is_(None),
        ).limit(1))
    if group.paused:
        return False
    entries = await routes(db, group.id)
    own = next((entry for entry in entries if entry.window.id == window_id), None)
    if not own or not own.usable:
        return False
    stamp, chosen, participants = _state(group, entries)
    if proactive:
        return chosen == window_id
    checks = []
    if arrival_id:
        checks.append(GroupArrival.id == arrival_id)
    if source_id:
        checks.append(GroupArrival.message_id == source_id)
    if turn_id:
        checks.append(GroupArrival.message_id.in_(select(Message.id).where(
            Message.window_id == window_id, Message.turn_id == turn_id, Message.role == "user",
        )))
    if not checks:
        return chosen == window_id
    matches = list((await db.execute(select(GroupArrival, GroupAssignment).join(
        GroupAssignment, GroupAssignment.id == GroupArrival.assignment_id,
    ).where(GroupArrival.window_id == window_id, or_(*checks)).execution_options(populate_existing=True))).all())
    if not matches:
        return not arrival_id and chosen == window_id
    return all(
        item.group_id == group.id and item.admitted and not item.recalled_at
        and not era.ended_at and (era.fingerprint == stamp or _only_added(group, era, chosen, participants))
        for item, era in matches
    )


def explanation(reason: str) -> str:
    return {
        "secondary": "已收件，由同群另一接入负责处理",
        "associated_sender": "关联账号的群发言已保留，不触发自动回复",
        "before_switch": "发生在接管前或无法确认边界，仅保留原件",
        "forgotten": "无法证实发生在本群遗忘后，不再使用",
        "paused": "本群暂停自动参与，仅保留原件",
        "ambiguous": "原生点名不完整，仅保留原件",
        "unavailable_target": "被点名的账号不可用，其他账号不代答",
        "pending_target": "优先被点名的接入尚未在本群收件，仅保留这份原件",
        "unknown_quote": "无法核对被引用的原件，仅保留这份收件",
        "already_handled": "同一群事件已有处置记录",
    }.get(reason, "这份收件只供查阅")


def effect_route(actor: str, instance: str, receiver: str, reference: str) -> str:
    return _key("onebot-group-effect", actor, instance, receiver, reference)


async def claimable_effect(db: AsyncSession, *, actor: str, instance: str, reference: str) -> bool:
    """Serialize the committed send claim with an explicit transfer. Never used for receipt queries."""
    from ling.infra.group_identity import on_hold
    from ling.infra.platform_window import split_window_ref

    parts = split_window_ref(reference)
    if not parts or parts[1] != "group":
        return True
    group = await db.scalar(select(GroupIdentity).where(
        GroupIdentity.actor_id == actor, GroupIdentity.namespace == "qq",
        GroupIdentity.external_id == parts[2], GroupIdentity.ended_at.is_(None),
    ).with_for_update(read=True).execution_options(populate_existing=True))
    return not group or not on_hold(group.settings, instance)
