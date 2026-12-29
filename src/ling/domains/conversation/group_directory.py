"""Read groups through each original window's ACL. A group identifier grants no access."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Sequence

from sqlalchemy import and_, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.errors import not_found
from ling.contracts.v1 import SessionRecord
from ling.domains.conversation.service import (
    RECALLED_PREVIEW_TEXT,
    ConversationService,
    _message_preview_text,
    _platform_unread,
)
from ling.infra import group_identity as groups
from ling.infra.memory_privacy import verified_archive
from ling.infra.models import (
    ActorAccount,
    ConnectorConfigHead,
    ConnectorInstance,
    GroupArrival,
    GroupIdentity,
    GroupSource,
    IdempotencyKey,
    MemoryRow,
    Message,
    Window,
)
from ling.infra.platform_messages import FOCUSED_ACCOUNT_KEY


def _current_imports(subject: str):
    return select(MemoryRow.source_window_id).where(
        MemoryRow.subject_id == subject, MemoryRow.visibility == "group_scope",
        MemoryRow.source_visibility == "group_scope", MemoryRow.import_key.is_not(None),
        MemoryRow.retracted.is_(False), MemoryRow.archived_at.is_(None), MemoryRow.superseded_by.is_(None),
        verified_archive(subject),
    ).correlate(None)


def _authorized(subject: str):
    return and_(
        groups.same_route(), Window.subject_id == subject,
        Window.archived.is_(False), GroupSource.excluded.is_(False),
        or_(GroupSource.evidence != "import", GroupSource.window_id.in_(_current_imports(subject))),
    )


def _messages(subject: str, *, collapse: bool = True, speakers: Sequence[str] | None = None):
    base = (select(Message, GroupSource).select_from(GroupSource)
            .join(GroupIdentity, GroupIdentity.id == GroupSource.group_id)
            .join(Window, Window.id == GroupSource.window_id)
            .join(Message, groups.interval())
            .where(_authorized(subject), Message.memory_hidden_at.is_(None)))
    if speakers is not None:
        # The dossier refers to the platform account that spoke, including
        # after a merge or split. Neither a window holder nor a name identifies it.
        base = base.join(IdempotencyKey, and_(
            IdempotencyKey.scope == FOCUSED_ACCOUNT_KEY, IdempotencyKey.key == Message.id,
        )).join(ActorAccount, and_(
            ActorAccount.connector_instance == func.split_part(GroupSource.reference, ":", 1),
            ActorAccount.external_account_id == IdempotencyKey.result_ref,
        )).where(
            ActorAccount.id.in_(speakers), Message.role == "user",
            Message.recalled_at.is_(None), Message.retracted_at.is_(None),
        )
    if not collapse:
        return base
    # Rank only originals visible to this operator. The admitted original wins,
    # but an inaccessible copy must neither hide nor disclose a visible one.
    ranked = base.join(GroupArrival, and_(
        GroupArrival.message_id == Message.id, GroupArrival.group_id == GroupSource.group_id,
    )).where(GroupArrival.event_key.is_not(None)).with_only_columns(
        Message.id.label("mid"),
        func.row_number().over(
            partition_by=(GroupArrival.group_id, GroupArrival.event_key),
            order_by=(GroupArrival.admitted.desc(), GroupArrival.received_at, GroupArrival.id),
        ).label("ordinal"),
    ).subquery()
    return base.where(Message.id.not_in(select(ranked.c.mid).where(ranked.c.ordinal > 1)))


async def speaker_groups(
    db: AsyncSession, *, subject: str, actor: str, accounts: Sequence[str],
) -> dict[str, list[dict[str, str]]]:
    """Load all the current dossier page's shortcuts in one query, without message text."""
    links: dict[str, list[dict[str, str]]] = defaultdict(list)
    if not accounts:
        return links
    matches = _messages(subject, collapse=False, speakers=accounts).where(
        GroupIdentity.actor_id == actor, GroupIdentity.ended_at.is_(None),
    ).with_only_columns(
        ActorAccount.id.label("speaker"), GroupIdentity.id.label("gid"), Window.id.label("original"),
    ).distinct().subquery()
    # A correction can detach the tail of a source while keeping its earlier
    # speech. Open the group via a current visible window, not a detached one.
    anchor = func.coalesce(func.min(Window.id).filter(Window.id == matches.c.original), func.min(Window.id))
    stmt = groups.current_sources().join(matches, matches.c.gid == GroupIdentity.id).where(
        _authorized(subject),
    ).with_only_columns(
        matches.c.speaker, GroupIdentity.id, GroupIdentity.external_id, anchor,
    ).group_by(matches.c.speaker, GroupIdentity.id, GroupIdentity.external_id).order_by(
        GroupIdentity.external_id, GroupIdentity.id,
    )
    for account, gid, number, window in await db.execute(stmt):
        links[account].append({"group_id": gid, "number": number, "window_id": window})
    return links


def _sort():
    # Sequence breaks ties exclusively inside the same original route.
    return (func.coalesce(Message.platform_event_at, Message.created_at),
            Message.window_id, Message.sequence, Message.id)


async def grouped(
    db: AsyncSession, subject: str, records: list[SessionRecord], windows: Sequence[Window],
) -> list[SessionRecord]:
    ids = [w.id for w in windows if w.visibility == "group_scope" and w.channel in {"onebot", "qqbot"}]
    if not ids:
        return records
    by_id = {r.session_id: r for r in records}
    slot = ConnectorInstance
    head = ConnectorConfigHead
    rows = await db.execute(
        groups.current_sources().add_columns(slot.enabled, slot.deleted_at, head.generation, groups.automatic_reader())
        .outerjoin(slot, and_(Window.channel == slot.scope, GroupSource.instance == slot.instance_id))
        .outerjoin(head, and_(head.scope == Window.channel, head.instance_id == GroupSource.instance))
        .where(Window.id.in_(ids), _authorized(subject))
    )
    identities = {}
    members: dict[str, list[groups.Route]] = defaultdict(list)
    for group, source, window, enabled, deleted, generation, incumbent in rows:
        identities[group.id] = group
        members[group.id].append(groups.Route(
            source, window, bool(enabled and not deleted), generation, groups.on_hold(group.settings, source.instance),
            incumbent,
        ))
    if not members:
        return records
    active_ids = {r.window.id for sources in members.values() for r in sources if r.usable}
    from ling.infra.group_routing import eligible

    stmt = _messages(subject).where(GroupSource.group_id.in_(members.keys())).with_only_columns(
        Message.id.label("mid"), GroupSource.group_id.label("gid"),
        func.row_number().over(partition_by=GroupSource.group_id, order_by=[k.desc() for k in _sort()]).label("rank"),
        func.count().over(partition_by=GroupSource.group_id).label("total"),
        func.count().filter(_platform_unread(), eligible(), Window.id.in_(active_ids)).over(
            partition_by=GroupSource.group_id,
        ).label("unread"),
    ).subquery()
    latest = {gid: (message, total, unread) for gid, message, total, unread in await db.execute(
        select(stmt.c.gid, Message, stmt.c.total, stmt.c.unread)
        .join(Message, Message.id == stmt.c.mid).where(stmt.c.rank == 1)
    )}
    positions = {r.session_id: i for i, r in enumerate(records)}
    hidden: set[str] = set()
    for gid, routes in members.items():
        group = identities[gid]
        first = min(routes, key=lambda r: positions[r.window.id]).window.id
        chosen = groups.primary(group, routes)
        selected = by_id[chosen.window.id if chosen else first]
        updates = {
            "group_id": gid, "group_revision": group.revision, "group_paused": group.paused,
            "group_source_count": len(routes), "pinned": by_id[first].pinned,
            "message_count": 0, "unread_count": 0, "last_message_at": None,
            "last_message_preview": None, "last_message_role": None,
        }
        if gid in latest:
            last, total, unread = latest[gid]
            updates.update({
                "message_count": total, "unread_count": unread,
                "last_message_at": last.platform_event_at or last.created_at,
                "last_message_preview": _message_preview_text(last, recalled_text=RECALLED_PREVIEW_TEXT) or None,
                "last_message_role": last.role,
            })
        by_id[first] = selected.model_copy(update=updates)
        hidden.update(r.window.id for r in routes if r.window.id != first)
    return [by_id[r.session_id] for r in records if r.session_id not in hidden]


async def directory(
    db: AsyncSession, *, subject: str, group_id: str, actor: str, edit: bool = False,
) -> tuple[GroupIdentity, list[groups.Route]]:
    stmt = select(GroupIdentity).where(GroupIdentity.id == group_id, GroupIdentity.actor_id == actor)
    group = await db.scalar((stmt.with_for_update() if edit else stmt).execution_options(populate_existing=True))
    if not group:
        raise not_found("未找到此群")
    routes = await groups.routes(db, group.id, visible_to=subject, history=True)
    imports = {r.window.id for r in routes if r.source.evidence == "import"}
    accepted = set(await db.scalars(_current_imports(subject))) if imports else set()
    visible = [r for r in routes if not r.window.archived and (r.window.id not in imports or r.window.id in accepted)]
    if not visible:
        raise not_found("未找到此群")
    return group, visible


async def timeline(
    conversation: ConversationService, *, group_id: str, subject: str, actor: str, operator: bool,
    limit: int, before: str | None, search: str, source: str | None, speaker: str | None = None,
) -> dict:
    db = conversation.session
    group, routes = await directory(db, subject=subject, group_id=group_id, actor=actor)
    scope = [subject, group.id, group.revision, operator, search, source,
             sorted(r.source.id for r in routes if not r.source.excluded)]
    if speaker is not None:
        scope.append(speaker)
    prefix = hashlib.sha256(json.dumps(scope).encode()).hexdigest()[:32] + "."
    base = _messages(subject, collapse=not source, speakers=[speaker] if speaker is not None else None).where(
        GroupSource.group_id == group_id, GroupIdentity.actor_id == actor,
    )
    if source:
        base = base.where(GroupSource.window_id == source)
    keys = _sort()
    stmt = base
    if before:
        if not before.startswith(prefix):
            raise not_found("群来源或筛选条件已变化，请重新读取第一页")
        position = (await db.execute(
            base.with_only_columns(*keys).where(Message.id == before[len(prefix):]),
        )).one_or_none()
        if not position:
            raise not_found("此页的群来源已变化，请刷新")
        stmt = stmt.where(tuple_(*keys) < tuple(position))
    if search:
        stmt = stmt.where(Message.retracted_at.is_(None), Message.recalled_at.is_(None),
                          Message.text.icontains(search, autoescape=True))
    found = list(await db.execute(stmt.order_by(*(k.desc() for k in keys)).limit(limit + 1)))
    if not found and not await db.scalar(select(GroupSource.id).join(
        GroupIdentity, GroupIdentity.id == GroupSource.group_id,
    ).join(Window, Window.id == GroupSource.window_id).where(
        GroupSource.group_id == group_id, GroupIdentity.actor_id == actor, _authorized(subject),
    ).limit(1)):
        raise not_found("未找到此群")
    selected = found[:limit]
    buckets: dict[str, list[Message]] = defaultdict(list)
    quoted = set()
    for row, _ in selected:
        buckets[row.window_id].append(row)
        if row.reply_to_message_id:
            quoted.add(row.reply_to_message_id)
    allowed = set(await db.scalars(base.with_only_columns(Message.id).where(Message.id.in_(quoted)))) if quoted else set()
    views = {}
    for window_id, messages in buckets.items():
        hydrated = await conversation._hydrate_message_views(window_id, messages, viewer_subject_id=subject)
        for view in hydrated:
            item = view.to_contract(operator=operator).model_dump()
            if view.retracted_at or view.recalled_at:
                item.update(text=RECALLED_PREVIEW_TEXT, audio_asset_id=None, attachments=[], reactions=[],
                            reply_preview=None, reply_to_message_id=None)
            if item.get("reply_to_message_id") not in allowed:
                item.update(reply_preview=None, reply_to_message_id=None)
            views[view.message_id] = item
    return {
        "messages": [{
            **views[m.id], "window_id": m.window_id, "source_id": s.id, "receiver": s.receiver,
            "occurred_at": m.platform_event_at or m.created_at,
            "delivery_confirmed_at": m.delivery_confirmed_at,
            "received_at": m.platform_received_at or m.created_at, "record_only": m.recovery_record_only,
            "history_only": m.recovery_record_only and m.handled_reason == "onebot_history",
        } for m, s in reversed(selected)],
        "revision": group.revision,
        "next_before": prefix + selected[-1][0].id if len(found) > limit else None,
    }
