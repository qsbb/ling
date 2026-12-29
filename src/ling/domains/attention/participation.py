"""A private, optional note for the next decision in this group. Never a send plan."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.attention.exchange import SourceCheck
from ling.domains.group_audience import GroupBinding as GroupBinding
from ling.domains.group_audience import group_binding as group_binding
from ling.infra.memory_privacy import open_purge_exists
from ling.infra.models import (
    AttentionCursorRow,
    GroupIntentionRow,
    MemoryPurgeTombstone,
    MemorySourceForgetMarker,
    Message,
    SessionPolicyRow,
    Subject,
    Window,
    utcnow,
)


@dataclass(frozen=True)
class IntentionSnapshot:
    version: int = 0
    note: str | None = field(default=None, repr=False)
    scope: str | None = None
    created_at: datetime | None = None
    expires_at: datetime | None = None
    source_ids: tuple[str, ...] = ()
    available: bool = False
    binding: GroupBinding | None = field(default=None, repr=False)
    authorized: SourceCheck | None = field(default=None, repr=False, compare=False)


def _digest(values: object) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


async def source_proof(
    session: AsyncSession, window_id: str, ids: tuple[str, ...],
    authorized: SourceCheck, *, saving: bool,
) -> str | None:
    """Only the actual displayed originals may be supplied by the trusted caller.

    Include every contributor's policy and forgetting generation. Do not infer access
    from the role's choice of an addressee, or from the group ID alone.
    """
    if not ids:
        return None
    from ling.infra.memory_privacy import confirmed_stop

    query = select(
        Message.id, Message.role, Message.sender_subject_id, Message.context_sources,
        Subject.forget_generation, SessionPolicyRow.revision,
    ).outerjoin(Subject, Subject.id == Message.sender_subject_id).outerjoin(
        SessionPolicyRow, SessionPolicyRow.subject_id == Subject.id,
    ).where(
        Message.window_id == window_id, Message.id.in_(ids), Message.recovery_record_only.is_(False),
        Message.retracted_at.is_(None), Message.recalled_at.is_(None),
        Message.memory_hidden_at.is_(None), (Message.state == "completed") | confirmed_stop(),
        (Message.role == "user") | ((Message.role == "actor") & Message.delivery_confirmed_at.is_not(None)),
        Subject.merged_into.is_(None), SessionPolicyRow.mode.is_distinct_from("sealed"),
        ~open_purge_exists(Message.sender_subject_id),
        ~select(MemorySourceForgetMarker.message_id).where(
            MemorySourceForgetMarker.message_id == Message.id,
        ).exists(),
        ~select(MemoryPurgeTombstone.id).where(
            MemoryPurgeTombstone.subject_id == Message.sender_subject_id,
            MemoryPurgeTombstone.requested_at >= Message.created_at,
        ).exists(),
    ).order_by(Message.id)
    if saving:
        # The caller commits the decision before any external operation. Do not hold
        # these locks while generating. A competing withdrawal clears the note.
        query = query.with_for_update(read=True, of=Message)
    rows = (await session.execute(query)).all()
    if len(rows) != len(ids):
        return None
    sources = {f"{kind}:{mid}" for mid in ids for kind in ("message", "shared")}
    for mid, role, sender, refs, generation, _ in rows:
        if refs and not sources.issuperset(refs):
            return None
        if role == "user" and (not sender or generation is None or not await authorized(mid)):
            return None
    return _digest([tuple(row) for row in rows])


async def load_intention(
    session: AsyncSession, window: Window, *, now: datetime | None = None,
    persona_id: str | None = None, authorized: SourceCheck | None = None,
) -> IntentionSnapshot:
    """Read only inside an opened, history-authorized group. Takes no decision lock."""
    if authorized is None:
        return IntentionSnapshot()
    binding = await group_binding(session, window, persona_id)
    if not binding:
        return IntentionSnapshot()
    row = await session.get(GroupIntentionRow, window.id, populate_existing=True)
    state = IntentionSnapshot(version=row.version if row else 0, binding=binding,
                              available=True, authorized=authorized)
    if (not row or (row.binding, row.persona_id) != binding or not row.note or not row.expires_at
            or row.expires_at <= (now or utcnow())):
        return state
    ids = tuple(row.source_ids or ())
    if not row.source_proof or await source_proof(session, window.id, ids, authorized, saving=False) != row.source_proof:
        return state
    return IntentionSnapshot(
        row.version, row.note, row.scope, row.created_at, row.expires_at, ids,
        available=True, binding=binding, authorized=authorized,
    )


async def has_intention(
    session: AsyncSession, window: Window, *, authorized: SourceCheck, now: datetime,
    persona_id: str,
) -> bool:
    """A phone notification can use a valid signal, never the note or topic itself."""
    row = (await session.execute(select(
        GroupIntentionRow.binding, GroupIntentionRow.persona_id, GroupIntentionRow.source_ids, GroupIntentionRow.source_proof,
    ).where(GroupIntentionRow.window_id == window.id, GroupIntentionRow.expires_at > now,
            GroupIntentionRow.note.is_not(None)))).one_or_none()
    return bool(
        row and row.binding and row.source_proof
        and (row.binding, row.persona_id) == await group_binding(session, window, persona_id)
        and row.source_proof == await source_proof(
            session, window.id, tuple(row.source_ids or ()), authorized, saving=False,
        )
    )


_EMPTY = dict(binding=None, persona_id=None, scope=None, note=None, created_at=None, expires_at=None,
              source_proof=None, source_ids=None, decision_id=None)


async def clear_group_intentions(session: AsyncSession, windows: set[str]) -> None:
    # Version zero may already have been handed to a model before the forget.
    if windows:
        await session.execute(insert(GroupIntentionRow).values(
            [{"window_id": wid, "version": 1, **_EMPTY} for wid in sorted(windows)]
        ).on_conflict_do_update(
            index_elements=[GroupIntentionRow.window_id],
            set_={**_EMPTY, "version": GroupIntentionRow.version + 1},
        ))


async def expire_intentions(session: AsyncSession, *, now: datetime | None = None) -> None:
    """Remove expired material even when no one ever reopens this group."""
    await session.execute(update(GroupIntentionRow).where(
        GroupIntentionRow.expires_at <= (now or utcnow()),
    ).values(**_EMPTY, version=GroupIntentionRow.version + 1))


async def save_intention(
    session: AsyncSession, window: Window, *, expected: IntentionSnapshot, intention: object,
    source_ids: Iterable[str], decision_id: str | None = None, now: datetime | None = None,
    expires_at: datetime | None = None, leaving: bool = False,
) -> bool:
    """Compare and swap in the caller's decision transaction. False means stale.

    Missing or malformed *optional* updates never erase a note or suppress a valid
    outward action. Only a successful explicit revision starts a new lifetime.
    """
    from ling.domains.attention.service import FOCUS_TTL_MINUTES

    if not expected.available or not expected.binding or not expected.authorized:
        return False
    moment = now or utcnow()
    if expected.expires_at and expected.expires_at <= moment:
        return False
    raw = intention if isinstance(intention, dict) else {}
    scope = raw.get("scope", "topic")
    note = raw.get("note")
    replacing = (
        raw.get("operation") == "replace" and raw.keys() <= {"operation", "scope", "note"}
        and scope in ("topic", "window") and isinstance(note, str) and 0 < len(note.strip()) <= 160
        and "\x00" not in note and len(note.strip().splitlines()) == 1
    )
    current = await load_intention(session, window, authorized=expected.authorized, now=moment)
    if current != expected:
        return False
    # A note scoped to this visit ends on explicit departure. A topic may be
    # reconsidered on a later invitation within the original deadline.
    end_visit = leaving and (scope if replacing else expected.scope) == "window"
    if not replacing and raw != {"operation": "clear"} and not end_visit:
        return True
    values: dict[str, object] = dict(_EMPTY)
    if replacing and not end_visit and isinstance(note, str):
        ids = tuple(dict.fromkeys((*expected.source_ids, *source_ids)))
        proof = await source_proof(session, window.id, ids, expected.authorized, saving=True)
        if not proof:
            return False
        limit = moment + timedelta(minutes=FOCUS_TTL_MINUTES)
        focus = await session.scalar(select(AttentionCursorRow.focused_until).where(
            AttentionCursorRow.window_id == window.id, AttentionCursorRow.focused_until > moment,
        ))
        deadline = min(limit, focus or limit, expires_at or limit)
        if deadline <= moment:
            return False
        values.update(binding=expected.binding.proof, persona_id=expected.binding.persona_id,
                      scope=scope, note=note.strip(), source_ids=list(ids),
                      source_proof=proof, decision_id=decision_id, created_at=moment, expires_at=deadline)
    if expected.version == 0:
        created = insert(GroupIntentionRow).values(
            window_id=window.id, version=1, **values,
        ).on_conflict_do_nothing(index_elements=[GroupIntentionRow.window_id])
        return await session.scalar(created.returning(GroupIntentionRow.version)) is not None
    changed = update(GroupIntentionRow).where(
        GroupIntentionRow.window_id == window.id, GroupIntentionRow.version == expected.version,
    ).values(**values, version=expected.version + 1)
    return await session.scalar(changed.returning(GroupIntentionRow.version)) is not None
