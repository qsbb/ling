"""Resolve an audience independently of the account that received a particular message."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import (
    ConnectorConfigHead,
    ConnectorInstance,
    GroupArrival,
    GroupAssignment,
    GroupIdentity,
    GroupSource,
    MemoryPurgeTombstone,
    MemorySourceForgetMarker,
    Message,
    Window,
    utcnow,
)
from ling.infra.security import new_id

_NUMBER = re.compile("[1-9][0-9]{0,31}")


def group_address(channel: str, reference: str, receiver: str) -> tuple[str, str] | None:
    origin, sep, peer = reference.rpartition(":group:")
    if not sep or not origin or not peer or ":" in peer or len(peer) > 128 or not receiver:
        return None
    if channel == "onebot" and _NUMBER.fullmatch(peer) and _NUMBER.fullmatch(receiver):
        return "qq", peer
    if channel == "qqbot" and len(receiver) <= 128:
        return "qqbot:" + receiver, peer
    return None


def interval():
    return and_(
        GroupSource.window_id == Message.window_id, Message.sequence >= GroupSource.from_sequence,
        or_(GroupSource.through_sequence.is_(None), Message.sequence <= GroupSource.through_sequence),
    )


def retained_original():
    """A handover retires permission to act, not the group's authorized originals."""
    excluded = select(GroupSource.id).join(GroupIdentity, GroupIdentity.id == GroupSource.group_id).where(
        interval(), or_(GroupSource.excluded.is_(True), GroupIdentity.ended_at.is_not(None)),
    ).correlate(Message).exists()
    withdrawn = select(GroupArrival.id).where(
        GroupArrival.message_id == Message.id,
        or_(GroupArrival.admitted.is_(False), GroupArrival.recalled_at.is_not(None)),
    ).correlate(Message).exists()
    forgotten = select(MemorySourceForgetMarker.message_id).where(
        MemorySourceForgetMarker.message_id == Message.id,
    ).correlate(Message).exists()
    purged = select(MemoryPurgeTombstone.id).where(
        MemoryPurgeTombstone.subject_id == Message.sender_subject_id,
        MemoryPurgeTombstone.requested_at >= Message.created_at,
    ).correlate(Message).exists()
    return and_(
        Message.recovery_record_only.is_(False), Message.state == "completed",
        Message.retracted_at.is_(None), Message.memory_hidden_at.is_(None), Message.recalled_at.is_(None),
        ~excluded, ~withdrawn, ~forgotten, ~purged,
    )


def same_route():
    return and_(
        GroupSource.window_id == Window.id, Window.visibility == "group_scope",
        Window.recovery_owner_subject_id.is_(None), Window.actor_id == GroupIdentity.actor_id,
        GroupSource.reference == Window.connector_window_ref,
        GroupSource.receiver == Window.platform_account_ref,
        GroupSource.instance.is_not_distinct_from(Window.origin_instance_id),
        Window.origin_manually_bound.is_(False),
    )


def current_sources():
    return (select(GroupIdentity, GroupSource, Window).select_from(GroupSource)
            .join(GroupIdentity, GroupSource.group_id == GroupIdentity.id)
            .join(Window, GroupSource.window_id == Window.id)
            .where(same_route(), GroupIdentity.ended_at.is_(None), GroupSource.through_sequence.is_(None)))


async def current_group(
    db: AsyncSession, window_id: str, *, lock: bool = False, include_excluded: bool = False,
) -> GroupIdentity | None:
    stmt = current_sources().where(Window.id == window_id)
    if not include_excluded:
        stmt = stmt.where(GroupSource.excluded.is_(False))
    if lock:
        stmt = stmt.with_for_update(of=GroupIdentity)
    return await db.scalar(stmt.execution_options(populate_existing=True))


async def related_windows(db: AsyncSession, window_id: str, *, live: bool = False) -> set[str]:
    group = await current_group(db, window_id)
    if not group:
        return {window_id}
    stmt = current_sources().where(GroupIdentity.id == group.id, GroupSource.excluded.is_(False))
    if live:
        stmt = stmt.where(GroupSource.evidence == "native", Window.archived.is_(False))
    return set(await db.scalars(stmt.with_only_columns(Window.id)))


async def attach(
    db: AsyncSession, w: Window, *, native: bool, generation: int | None = None,
) -> GroupIdentity | None:
    """Called only by a proven live route or a reviewed native archive, never a form title."""
    ref, account = w.connector_window_ref or "", w.platform_account_ref or ""
    address = group_address(w.channel, ref, account)
    if (not address or w.visibility != "group_scope" or not w.platform_identity
            or w.origin_manually_bound or w.recovery_owner_subject_id
            or (native and not w.trusted_instance_key)):
        return None
    namespace, group_id = address
    current = await db.scalar(select(GroupSource).where(
        GroupSource.window_id == w.id, GroupSource.through_sequence.is_(None),
    ).execution_options(populate_existing=True))
    if current:
        existing = await db.get(GroupIdentity, current.group_id, populate_existing=True)
        if (not existing or (existing.actor_id, existing.namespace, existing.external_id) !=
                (w.actor_id, namespace, group_id) or current.excluded or current.receiver != account
                or current.reference != ref):
            return None
        if existing.ended_at is None and (
            not native or current.evidence == "native" and current.instance == w.origin_instance_id
        ):
            return existing
    # Concurrent native and imported first observations resolve to the same row.
    await db.execute(insert(GroupIdentity).values(
        id=new_id("grp"), actor_id=w.actor_id, namespace=namespace, external_id=group_id,
    ).on_conflict_do_nothing(
        index_elements=[GroupIdentity.actor_id, GroupIdentity.namespace, GroupIdentity.external_id],
        index_where=GroupIdentity.ended_at.is_(None),
    ))
    group = (await db.scalars(select(GroupIdentity).where(
        GroupIdentity.actor_id == w.actor_id, GroupIdentity.namespace == namespace,
        GroupIdentity.external_id == group_id, GroupIdentity.ended_at.is_(None),
    ).with_for_update().execution_options(populate_existing=True))).one()
    current = await db.scalar(select(GroupSource).where(
        GroupSource.window_id == w.id, GroupSource.through_sequence.is_(None),
    ).with_for_update().execution_options(populate_existing=True))
    now = utcnow()
    start = 0
    if native and generation is None and w.trusted_instance_key:
        head = await db.get(ConnectorConfigHead, w.trusted_instance_key)
        generation = head.generation if head else 0
    if current and current.group_id == group.id:
        if current.excluded or current.receiver != account or current.reference != ref:
            return None
        if native and current.evidence == "import":
            current.instance, current.generation, current.evidence = w.origin_instance_id, generation, "native"
            group.revision += 1
            await db.flush()
        return group
    if current:
        if not native or current.excluded:
            return None
        await db.scalar(select(Window.id).where(Window.id == w.id).with_for_update())
        latest = await db.scalar(select(func.max(Message.sequence)).where(Message.window_id == w.id))
        current.through_sequence = max(current.from_sequence, latest or 0)
        current.valid_to = now
        start = current.through_sequence + 1
        await db.flush()
    db.add(GroupSource(
        id=new_id("gsrc"), group_id=group.id, window_id=w.id, receiver=account, reference=ref,
        instance=w.origin_instance_id, evidence="native" if native else "import", generation=generation,
        from_sequence=start, valid_from=now if current else w.created_at,
    ))
    group.revision += 1
    await db.flush()
    return group


@dataclass(frozen=True)
class Route:
    source: GroupSource
    window: Window
    enabled: bool
    generation: int | None
    held: bool = False
    incumbent: bool = False

    @property
    def usable(self) -> bool:
        return self.available and not self.held

    @property
    def available(self) -> bool:
        return bool(
            self.enabled and not self.window.archived and self.window.trusted_instance_key
            and not self.window.contact_unavailable and not self.window.onebot_receive_only and not self.source.excluded
            and self.source.evidence == "native" and not self.window.historical_parent_id
            and self.source.through_sequence is None
        )

    @property
    def order(self) -> tuple[str, str, str]:
        return self.source.instance or "", self.source.receiver, self.window.id


def automatic_reader():
    """Retain a working automatic choice as more receivers first become visible."""
    return select(GroupAssignment.id).where(
        GroupAssignment.group_id == GroupSource.group_id,
        GroupAssignment.primary_window == GroupSource.window_id,
        GroupAssignment.ended_at.is_(None),
        GroupAssignment.receivers["automatic"].as_boolean().is_(True),
    ).correlate(GroupSource).exists()


async def routes(db: AsyncSession, group: str, *, visible_to: str | None = None, history: bool = False) -> list[Route]:
    slot = ConnectorInstance
    head = ConnectorConfigHead
    query = (select(GroupSource, Window, slot.enabled, slot.deleted_at, head.generation,
                    GroupIdentity.settings, automatic_reader())
             .select_from(GroupSource).join(GroupIdentity, GroupIdentity.id == GroupSource.group_id)
             .join(Window, Window.id == GroupSource.window_id)
             .outerjoin(slot, and_(slot.scope == Window.channel, slot.instance_id == GroupSource.instance))
             .outerjoin(head, and_(head.scope == Window.channel, head.instance_id == GroupSource.instance))
             .where(GroupSource.group_id == group, same_route()))
    if visible_to is not None:
        query = query.where(Window.subject_id == visible_to)
    if not history:
        query = query.where(GroupSource.through_sequence.is_(None))
    rows = await db.execute(query.order_by(GroupSource.instance, GroupSource.receiver, Window.id, GroupSource.from_sequence)
                            .execution_options(populate_existing=True))
    return [Route(s, w, bool(enabled and not deleted), gen, on_hold(settings, s.instance), incumbent)
            for s, w, enabled, deleted, gen, settings, incumbent in rows]


def on_hold(settings: dict | None, instance: str | None) -> bool:
    """A transfer only retires the selected receiver in this specific group."""
    return instance in (settings or {}).get("held_instances", [])


def primary(group: GroupIdentity, sources: list[Route]) -> Route | None:
    available = [r for r in sources if r.usable]
    return min(available, key=lambda r: (
        r.window.id != group.primary_window, not r.incumbent, r.order,
    ), default=None)


def _slice(source: GroupSource, start: int, end: int | None, begin: datetime, stop: datetime | None) -> GroupSource:
    return GroupSource(
        id=new_id("gsrc"), group_id=source.group_id, window_id=source.window_id,
        receiver=source.receiver, instance=source.instance, reference=source.reference, evidence=source.evidence,
        generation=source.generation, excluded=source.excluded,
        from_sequence=start, through_sequence=end, valid_from=begin, valid_to=stop,
    )


async def correct(
    db: AsyncSession, group: GroupIdentity, source_id: str, *, excluded: bool,
    start: int | None, end: int | None, subject: str,
) -> bool:
    """Split a version-locked source at actual message boundaries, never move a message."""
    origin = await db.scalar(select(GroupSource).join(Window, Window.id == GroupSource.window_id).where(
        GroupSource.id == source_id, GroupSource.group_id == group.id, Window.subject_id == subject,
    ).with_for_update(of=GroupSource))
    if not origin:
        return False
    first = origin.from_sequence if start is None else start
    last = origin.through_sequence if end is None else end
    if (first < origin.from_sequence or (last is not None and last < first)
            or (origin.through_sequence is not None and (last is None or last > origin.through_sequence))):
        return False
    if excluded == origin.excluded:
        return True
    if first == origin.from_sequence and last == origin.through_sequence:
        origin.excluded = excluded
    else:
        bounds = {seq: at for seq, at in await db.execute(select(Message.sequence, Message.created_at).where(
            Message.window_id == origin.window_id, Message.sequence.in_([first, last]),
        ))}
        if (first != origin.from_sequence and first not in bounds) or (last is not None and last not in bounds):
            return False
        parts = []
        begin = bounds.get(first, origin.valid_from)
        stop = bounds.get(last, origin.valid_to) if last is not None else origin.valid_to
        if first > origin.from_sequence:
            parts.append(_slice(origin, origin.from_sequence, first - 1, origin.valid_from, begin))
        middle = _slice(origin, first, last, begin, stop)
        middle.excluded = excluded
        parts.append(middle)
        if last is not None and last != origin.through_sequence:
            parts.append(_slice(origin, last + 1, origin.through_sequence, stop or utcnow(), origin.valid_to))
        await db.delete(origin)
        await db.flush()
        db.add_all(parts)
    group.revision += 1
    await db.flush()
    return True


def forget_before(group: GroupIdentity, owner: str) -> datetime | None:
    marker = (group.settings or {}).get("forgotten", {}).get(owner)
    return datetime.fromisoformat(marker["before"]) if marker else None


def forget_through(group: GroupIdentity, owner: str, before: datetime) -> int:
    """The per-holder cutoff survives source correction, new accounts and window deletion."""
    settings = dict(group.settings or {})
    markers = dict(settings.get("forgotten") or {})
    generation = (markers.get(owner) or {}).get("generation", 0) + 1
    markers[owner] = {"before": before.isoformat(), "generation": generation}
    group.settings = {**settings, "forgotten": markers}
    group.revision += 1
    return generation


async def archive_cutoffs(
    db: AsyncSession, actor_id: str, owner: str, peers: set[str] | None = None, *, final: bool = False,
) -> dict[str, datetime]:
    """Read once per file. Serialize the last check only with the affected groups."""
    query = select(GroupIdentity).where(
        GroupIdentity.actor_id == actor_id, GroupIdentity.namespace == "qq", GroupIdentity.ended_at.is_(None),
    )
    if peers is not None:
        query = query.where(GroupIdentity.external_id.in_(peers))
    if final:
        query = query.order_by(GroupIdentity.id).with_for_update(read=True)
    else:
        query = query.where(GroupIdentity.settings["forgotten"][owner].is_not(None))
    return {group.external_id: before
            for group in await db.scalars(query.execution_options(populate_existing=True))
            if (before := forget_before(group, owner)) is not None}
