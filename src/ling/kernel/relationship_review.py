"""Subjective, revisable relationship notes scoped to their original audience."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import timedelta
from itertools import batched

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import Origin
from ling.domains.awareness.service import IsolationMode, PolicyView
from ling.domains.conversation.context_sources import context_sources_available
from ling.domains.persona.current import dialogue_persona
from ling.domains.relationship.concepts import REFLECTION_FORMAT
from ling.domains.relationship.concepts import Revision as Revision
from ling.domains.relationship.concepts import parse_reflection as parse_reflection
from ling.domains.relationship.service import RelationshipService
from ling.infra.memory_privacy import active_message, open_purge_exists
from ling.infra.models import (
    MemorySourceForgetMarker,
    Message,
    RelationshipEvent,
    SessionPolicyRow,
    Subject,
    Turn,
    Window,
    utcnow,
)
from ling.kernel.relationship_setting import PREFIX, Background, background
from ling.ports.config import MemoryPolicy

# Keep one compact, replaceable view. Never grow the prompt with the audit log.
MAX_SOURCES = 64


@dataclass(frozen=True)
class Reflection:
    note: str
    refs: tuple[str, ...]
    event_id: str | None = None
    group: bool = False

    def extraction(self, collective: Reflection | None = None, *, persona: str = "") -> tuple[str, dict[str, str]]:
        rules = (
            "无变化省略。可在数组中另放 " + REFLECTION_FORMAT +
            "看法只代表你的体会。用第一人称写，也可保留疑问和例外，不代替别人确认动机，不写账号。"
            "可以记住一起排过戏，戏里的身份和承诺只在戏里成立。分清谁提议、谁答应、谁改了主意。"
            "旧看法本身不算新证据。"
        )
        data = {"relationship": self.note}
        if persona:
            rules += "仅在回顾自己的体会时参考角色设定和适用条件。"
            data["角色设定"] = persona
        if collective is not None:
            rules += (
                '可另放 {"group_relationship":{"view":"我在这个群的感受"}}，结构同上。'
                "分清个人和群，不把一人看成全群。可以记下这里的聊天习惯、何时自己愿意加入，也可以不改。"
            )
            data["group_relationship"] = collective.note
        return rules, data


def message_ref(ref: str, window: Window, group_sources: frozenset[str]) -> str | None:
    if ref.startswith("message:"):
        return ref
    if window.visibility == "group_scope" and ref.startswith("shared:"):
        key = ref.removeprefix("shared:")
        if key in group_sources:
            return f"message:{key}"
    return None


async def poll_source(
    session: AsyncSession, *, window_id: str, subject_id: str, message_id: str,
) -> Message | None:
    """Resolve the same live speaker before queuing and before recording a poll event."""
    from ling.domains.memory.experience import has_forward_preview
    from ling.kernel.visibility import is_group_visibility

    window = await session.get(Window, window_id)
    if window is None or not is_group_visibility(window.visibility):
        return None
    source = await session.scalar(select(Message).where(
        Message.id == message_id, Message.window_id == window_id, Message.role == "user",
        Message.sender_subject_id == subject_id, Message.recovery_record_only.is_(False),
        active_message(),
    ).execution_options(populate_existing=True))
    if source is None or await has_forward_preview(session, window, source):
        return None
    return source


async def _proofs(db: AsyncSession, subjects: set[str]) -> dict[str, tuple[int, tuple[str, str]]]:
    """Check all contributors in one snapshot, including deletion requests in flight."""
    if not subjects:
        return {}
    rows = await db.execute(
        select(Subject.id, Subject.forget_generation, SessionPolicyRow.mode, SessionPolicyRow.revision)
        .outerjoin(SessionPolicyRow, SessionPolicyRow.subject_id == Subject.id)
        .where(Subject.id.in_(subjects), Subject.merged_into.is_(None),
               Subject.trust_level != "stranger", ~open_purge_exists(Subject.id))
    )
    result = {}
    for sid, generation, mode, revision in rows:
        # As in AwarenessService.policy, no row means per-window revision zero.
        access = PolicyView(sid, IsolationMode(mode or "per_window"), int(revision or 0))
        if access.allows_long_term_memory:
            result[sid] = (access.revision, (f"member:{sid}", f"epoch:{sid}:{access.revision}:{generation}"))
    return result


def contributors(subject_id: str, *views: Reflection | None) -> list[str]:
    people = {subject_id}
    for view in views:
        if view:
            people.update(ref.removeprefix("member:") for ref in view.refs if ref.startswith("member:"))
    return sorted(people)


def events(window: Window, subject_id: str, *, group: bool):
    # The group key is a window, never a member or the person administering the group.
    # Old exchange revisions have a real turn. A reread/clear has a task id only.
    return (
        select(RelationshipEvent)
        .outerjoin(Turn, Turn.id == RelationshipEvent.turn_id)
        .where(
            RelationshipEvent.subject_id == (window.id if group else subject_id),
            RelationshipEvent.actor_id == window.actor_id,
            RelationshipEvent.kind == ("group_view" if group else "subjective_view"),
            RelationshipEvent.origin == Origin.model_inference.value,
            or_(Turn.window_id == window.id,
                RelationshipEvent.source_event_ids[3].as_string() == f"window:{window.id}"),
        )
        .order_by(RelationshipEvent.occurred_at.desc(), RelationshipEvent.id.desc())
        .execution_options(populate_existing=True)
    )


async def evidence(
    db: AsyncSession, *, window: Window, subject_id: str, refs: tuple[str, ...],
    policy: MemoryPolicy, group_sources: frozenset[str] = frozenset(),
    local: bool = False, clearing: bool = False, hold_for_receipt: bool = False,
) -> list[Message]:
    """Local poll evidence never grants permission to include it in a public reply."""
    ids = {r.removeprefix("message:") for r in refs if r.startswith("message:")}
    if not ids:
        return []
    # MAX_SOURCES limits a query, not the lifetime of a view. Never truncate
    # inherited dependencies, even if only a few excerpts go to the model.
    query = select(Message).where(
        Message.window_id == window.id, active_message(),
        Message.recovery_record_only.is_(False),
        Message.created_at >= utcnow() - timedelta(days=policy.max_retention_days),
        ~select(MemorySourceForgetMarker.message_id).where(
            MemorySourceForgetMarker.message_id == Message.id,
        ).exists(),
        ~open_purge_exists(subject_id),
    ).execution_options(populate_existing=True)
    messages: list[Message] = []
    if hold_for_receipt:
        query = query.with_for_update(read=True, skip_locked=True)
    for batch in batched(sorted(ids), MAX_SOURCES):
        rows = list(await db.scalars(query.where(Message.id.in_(batch))))
        if len(rows) != len(batch):
            return []
        messages.extend(rows)
    messages.sort(key=lambda row: row.sequence)
    group = window.visibility == "group_scope"
    members = {r.removeprefix("member:") for r in refs if r.startswith("member:")}
    verified = await _proofs(db, members)
    if verified.keys() != members or any(not set(proof).issubset(refs) for _, proof in verified.values()):
        return []
    for msg in messages:
        if any(message_ref(ref, window, group_sources) not in refs for ref in msg.context_sources or []):
            return []
        if msg.role == "user":
            if group:
                if msg.sender_subject_id not in (members or {subject_id}):
                    return []
                if msg.id not in group_sources:
                    if not local or f"poll:{msg.id}" not in refs:
                        return []
                    from ling.kernel.onebot_group_pilot import current_worker_source

                    if not await current_worker_source(db, window, msg.id):
                        return []
            elif msg.sender_subject_id not in (None, subject_id) or window.subject_id != subject_id:
                return []
        elif msg.role != "actor" or (window.channel != "web" and msg.delivery_confirmed_at is None):
            return []
    return messages


async def current(
    db: AsyncSession, *, window: Window, subject_id: str, policy: MemoryPolicy,
    group_sources: frozenset[str] = frozenset(), persona_id: str | None = None,
    group: bool = False, local: bool = False,
) -> Reflection | None:
    if window.archived or policy.max_injected_memories <= 0:
        return None
    if window.visibility == "group_scope":
        if (not group_sources and not local) or policy.shared_events != "enabled":
            return None
    elif group or window.visibility not in {"subject_private", "window_private"} or window.subject_id != subject_id:
        return None
    access = (await _proofs(db, {subject_id})).get(subject_id)
    if not access:
        return None
    revision, proof = access
    scope: tuple[str, ...] = (
        f"audience:{window.visibility}",
        f"persona:{window.persona_id if persona_id is None else persona_id}",
        "revision:group" if group else f"revision:{revision}",
        f"window:{window.id}",
    )
    if not group:
        scope += proof
    last = await db.scalar(events(window, subject_id, group=group).limit(1))
    empty = Reflection("", scope, last.id if last else None, group)
    if not last or not last.note or last.note == "{}" or tuple(last.source_event_ids[:3]) != scope[:3]:
        return empty
    refs = tuple(last.source_event_ids)
    if not await evidence(
        db, window=window, subject_id=subject_id, refs=refs, policy=policy,
        group_sources=group_sources, local=local,
    ):
        return empty
    return Reflection(last.note, refs, last.id, group)


async def reappraisal(
    db: AsyncSession, *, window: Window, subject_id: str, view: Reflection,
    setting: Background, policy: MemoryPolicy, group_sources: frozenset[str] = frozenset(),
    local: bool = False,
) -> Reflection | None:
    """The authored background and every source must still fit this exact view."""
    if not setting.head or view.group != (window.visibility == "group_scope"):
        return None
    row = await db.get(RelationshipEvent, setting.head, populate_existing=True)
    if not row or not row.note or row.note == "{}":
        return None
    refs = tuple(row.source_event_ids)
    if refs[:6] != (
        *view.refs[:3], f"window:{window.id}", f"setting:{setting.revision}", setting.binding,
    ):
        return None
    if not await evidence(
        db, window=window, subject_id=subject_id, refs=refs, policy=policy,
        group_sources=group_sources, local=local,
    ):
        return None
    return Reflection(row.note, refs, row.id, view.group)


async def habits(
    db: AsyncSession, *, window: Window, subject_id: str, view: Reflection | None, policy: MemoryPolicy,
    group_sources: frozenset[str] = frozenset(), local: bool = False, limit: int | None = 3,
    chosen: set[str] | None = None, hold_for_receipt: bool = False,
) -> list[Reflection]:
    """Read the head of each independent habit, including tombstones before filtering.

    Callers pass the result of current() from this transaction. No independent
    lookup can widen the audience of the underlying relationship.
    """
    if not view:
        return []
    group = view.group
    event = RelationshipEvent
    key = event.source_event_ids[4].as_string()
    clear = select(func.max(event.occurred_at)).where(
        event.actor_id == window.actor_id, event.subject_id == (window.id if group else subject_id),
        event.kind == ("group_view" if group else "subjective_view"),
        event.source_event_ids[3].as_string() == f"window:{window.id}",
        event.source_event_ids[1].as_string() == view.refs[1],
        event.source_event_ids[4].as_string() == "reason:clear",
    ).scalar_subquery()
    heads = select(event.id, func.row_number().over(
        partition_by=key, order_by=(event.occurred_at.desc(), event.id.desc()),
    ).label("position")).where(
        event.actor_id == window.actor_id, event.subject_id == (window.id if group else subject_id),
        event.kind == ("group_habit" if group else "personal_habit"),
        event.origin == Origin.model_inference.value,
        event.source_event_ids[0].as_string() == view.refs[0],
        event.source_event_ids[1].as_string() == view.refs[1],
        event.source_event_ids[2].as_string() == view.refs[2],
        event.source_event_ids[3].as_string() == f"window:{window.id}",
        or_(clear.is_(None), event.occurred_at > clear),
    ).subquery()
    query = select(event).join(heads, event.id == heads.c.id).where(
        heads.c.position == 1, event.note.is_not(None), event.note != "{}",
    )
    if chosen is not None:
        query = query.where(event.id.in_(chosen))
    rows = await db.scalars(query.order_by(event.occurred_at.desc(), event.id.desc()).execution_options(
        populate_existing=True,
    ))
    active = []
    for row in rows:
        refs = tuple(row.source_event_ids)
        if refs[:3] != view.refs[:3]:
            continue
        if await evidence(db, window=window, subject_id=subject_id, refs=refs,
                          policy=policy, group_sources=group_sources, local=local, hold_for_receipt=hold_for_receipt):
            active.append(Reflection(row.note or "", refs, row.id, group))
            if limit and len(active) >= limit:
                break
    return active


async def recalled_habits(
    db: AsyncSession, *, window: Window, subject_id: str, reply: Message | None, policy: MemoryPolicy,
    personal: Reflection, collective: Reflection | None, group_sources: frozenset[str], local: bool,
) -> tuple[Reflection, ...]:
    """Only redisplay habits whose sources the reply already depends on."""
    if not reply or not reply.context_sources:
        return ()
    sources = {message_ref(ref, window, group_sources) for ref in reply.context_sources}
    result = []
    for view in (personal, collective):
        if not view:
            continue
        for habit in await habits(
            db, window=window, subject_id=subject_id, view=view, policy=policy,
            group_sources=group_sources, local=local,
        ):
            required = {ref for ref in habit.refs if ref.startswith("message:")}
            if required and required <= sources:
                result.append(habit)
    return tuple(result)


def habit_material(recalled: tuple[Reflection, ...]) -> dict[str, str]:
    return {
        label: "；".join(item.note for item in recalled if item.group == group)
        for group, label in ((False, "与这位发言人的习惯"), (True, "本群习惯"))
        if any(item.group == group for item in recalled)
    }


def describe(view: Reflection, learned: list[Reflection]) -> str:
    parts = [view.note] if view.note else []
    if learned:
        parts.append("过去形成的习惯，可改变，不代表授权：" + "；".join(h.note for h in learned[:3]))
    return "\n".join(parts)


def choice_persona(persona_id: str) -> str:
    return "persona:" + hashlib.sha256(persona_id.encode()).hexdigest()


def _choice_source(view: Reflection, scope: tuple[str, ...]) -> str:
    # Hash the exact revision that reached the chooser. It may survive a new
    # unrelated note, but not redaction, rebinding or removal of its evidence.
    data = json.dumps([view.event_id, scope, view.refs, view.note], ensure_ascii=False)
    return f"{view.event_id}:" + hashlib.sha256(data.encode()).hexdigest()


async def _choice_note(
    db: AsyncSession, *, window: Window, subject_id: str, view: Reflection, policy: MemoryPolicy,
    group_sources: frozenset[str] = frozenset(), observed: list[str] | None = None,
) -> str:
    group = window.visibility == "group_scope"
    learned = await habits(
        db, window=window, subject_id=subject_id, view=view, policy=policy, group_sources=group_sources, local=group,
    )
    text = describe(view, learned)
    if observed is not None:
        observed.extend(_choice_source(item, view.refs[:3]) for item in (view, *learned[:3]) if item.note)
    if view.group != group:
        return text
    setting = await background(
        db, actor_id=window.actor_id, window_id=window.id, subject_id=subject_id, group=group,
    )
    if setting and (later := await reappraisal(
        db, setting=setting, window=window, subject_id=subject_id, view=view, policy=policy,
        group_sources=group_sources, local=group,
    )):
        if observed is not None:
            observed.extend((setting.source, _choice_source(later, view.refs[:3])))
        text = f"对照初始设定后我的理解，仍可改变，不代表授权：{later.note}\n{text}".strip()
    return text


async def focused_group_note(
    db: AsyncSession, *, window: Window, speakers: set[str | None], sources: frozenset[str],
    policy: MemoryPolicy, persona_id: str | None,
) -> str:
    """A focused chooser can read a collective impression, never a member's private card."""
    if (not speakers or not sources or not persona_id or window.visibility != "group_scope"
            or policy.shared_events != "enabled"):
        return ""
    subjects = {sid for sid in speakers if sid}
    if len(subjects) != len(speakers) or (await _proofs(db, subjects)).keys() != subjects:
        return ""
    view = await current(
        db, window=window, subject_id=min(subjects), policy=policy, group_sources=sources,
        persona_id=persona_id, group=True, local=True,
    )
    if not view:
        return ""
    return await _choice_note(
        db, window=window, subject_id=min(subjects), view=view, policy=policy, group_sources=sources,
    )


async def choice_notes(
    db: AsyncSession, *, actor_id: str, window_id: str, subject_id: str,
    persona_id: str | None, group_policy: MemoryPolicy | None, observed: list[str] | None = None,
) -> tuple[str, str]:
    """Return separate, bounded inputs for a local choice, never a public reply."""
    window = await db.get(Window, window_id, populate_existing=True)
    if not window or window.actor_id != actor_id:
        return "", ""
    group = window.visibility == "group_scope"
    # Only the ordinary group chooser supplies the pinned group policy. A stale
    # callback must never switch audiences if the window changed underneath it.
    if group_policy is not None:
        if not group or group_policy.shared_events != "enabled" or persona_id is None:
            return "", ""
        policy = group_policy
    elif group:
        return "", ""
    else:
        from ling.settings.service import published_memory_policy

        policy = await published_memory_policy(db)
    personal = await current(
        db, window=window, subject_id=subject_id, policy=policy, persona_id=persona_id, local=group,
    )
    if not personal:
        return "", ""
    personal_note = await _choice_note(
        db, window=window, subject_id=subject_id, view=personal, policy=policy, observed=None if group else observed,
    )
    if not group:
        from ling.domains.relationship.continuity import latest_understanding_event

        clarification = await latest_understanding_event(
            db, subject_id=subject_id, window=window, source_available=context_sources_available,
        )
        if clarification and clarification.kind == "clarification" and clarification.note:
            if observed is not None:
                observed.append(_choice_source(Reflection(
                    clarification.note, tuple(clarification.source_event_ids), clarification.id,
                ), personal.refs[:3]))
            personal_note = "本人后来的解释，优先于旧推测：" + clarification.note + "\n" + personal_note
        return personal_note, ""
    collective = await current(
        db, window=window, subject_id=subject_id, policy=policy, persona_id=persona_id, local=True, group=True,
    )
    if not collective:
        return personal_note, ""
    return personal_note, await _choice_note(db, window=window, subject_id=subject_id, view=collective, policy=policy)


async def choice_sources_current(
    db: AsyncSession, *, actor_id: str, subject_id: str | None, window_id: str | None,
    sources: tuple[str, ...] | list[str], hold_for_receipt: bool = False,
) -> bool:
    """Verify the materials of a private choice without adding anything read since."""
    if not sources:
        return True
    if not subject_id or not window_id or not all(isinstance(ref, str) for ref in sources):
        return False
    # The local writer already holds the window. Do not wait for an editor
    # holding the subject in the opposite lock order.
    if hold_for_receipt and not await db.scalar(select(Subject.id).where(
        Subject.id == subject_id,
    ).with_for_update(read=True, skip_locked=True)):
        return False
    window = await db.get(Window, window_id, populate_existing=True)
    if (not window or window.actor_id != actor_id or window.subject_id != subject_id or window.archived
            or window.visibility != "subject_private" or window.recovery_owner_subject_id):
        return False
    settings = {ref for ref in sources if ref.startswith(PREFIX)}
    if settings:
        setting = await background(db, actor_id=actor_id, window_id=window_id, subject_id=subject_id, group=False)
        if not setting or settings != {setting.source}:
            return False
    # A valid session override may differ from the persona saved at window creation.
    persona, policy = await dialogue_persona(db, window.id)
    roles = {ref for ref in sources if ref.startswith("persona:")}
    if roles and roles != {choice_persona(persona)}:
        return False
    notes = set(sources) - settings - roles
    if not notes:
        return True

    access = (await _proofs(db, {subject_id})).get(subject_id)
    if not access:
        return False
    scope = (f"audience:{window.visibility}", f"persona:{persona}", f"revision:{access[0]}")
    event = RelationshipEvent
    query = select(event).where(
        event.id.in_([ref.partition(":")[0] for ref in notes]), event.actor_id == actor_id,
        event.subject_id == subject_id, event.note.is_not(None), event.note != "{}",
    ).execution_options(populate_existing=True)
    if hold_for_receipt:
        query = query.with_for_update(read=True, skip_locked=True)
    learned: set[str] = set()
    for row in await db.scalars(query):
        refs = tuple(row.source_event_ids)
        stamp = _choice_source(Reflection(row.note or "", refs, row.id), scope)
        if stamp not in notes:
            return False
        notes.remove(stamp)
        if row.kind == "personal_habit":
            learned.add(row.id)
            continue
        if row.kind == "clarification":
            from ling.domains.relationship.continuity import latest_understanding_event

            last = await latest_understanding_event(
                db, subject_id=subject_id, window=window, source_available=context_sources_available,
            )
            if not last or last.id != row.id:
                return False
        elif row.kind in ("subjective_view", "personal_reappraisal"):
            # New exchanges can extend the same understanding. An explicit
            # withdrawal supersedes the earlier versions even after a new one.
            if row.kind == "subjective_view" and await db.scalar(events(window, subject_id, group=False).where(
                event.source_event_ids[1].as_string() == scope[1], event.note == "{}",
                event.occurred_at >= row.occurred_at,
            ).limit(1)):
                return False
            if row.kind == "personal_reappraisal" and not settings:
                return False
            if refs[:3] != scope:
                return False
        else:
            return False
        if not await evidence(
            db, window=window, subject_id=subject_id, refs=refs, policy=policy, hold_for_receipt=hold_for_receipt,
        ):
            return False
    if learned:
        # Filter only after deriving each head. New habits must not push a
        # still-current source out of an older choice's display limit.
        active = await habits(
            db, window=window, subject_id=subject_id, view=Reflection("", scope), policy=policy,
            chosen=learned, hold_for_receipt=hold_for_receipt,
        )
        if learned != {item.event_id for item in active}:
            return False
    return not notes


async def record(
    db: AsyncSession, *, window: Window, subject_id: str, group: bool, task_id: str,
    note: str, refs: tuple[str, ...],
) -> bool:
    kind = "group_view" if group else "subjective_view"
    data = json.loads(note)
    if note == "{}" and "reason:clear" in refs:
        await db.execute(update(RelationshipEvent).where(
            RelationshipEvent.actor_id == window.actor_id,
            RelationshipEvent.subject_id == (window.id if group else subject_id),
            RelationshipEvent.kind == ("group_reappraisal" if group else "personal_reappraisal"),
            RelationshipEvent.source_event_ids[1].as_string() == refs[1],
            RelationshipEvent.source_event_ids[3].as_string() == f"window:{window.id}",
        ).values(note=None))
    if "habit" in data and "change" in data:
        # The index contains no user text. Source erasure can redact a head
        # without resurrecting the previous version of that same habit.
        digest = hashlib.sha256(data["habit"].strip().encode()).hexdigest()
        kind = "group_habit" if group else "personal_habit"
        refs = (*refs[:4], f"habit:{digest}", *refs[4:])
        # All writers hold the window lock. Compare the underlying turns,
        # not worker completion time. A later withdrawal is a head too.
        created = await db.scalar(select(Turn.created_at).where(Turn.id == task_id, Turn.window_id == window.id))
        if created is None:
            return False
        superseded = await db.scalar(select(RelationshipEvent.id).join(
            Turn, Turn.id == RelationshipEvent.turn_id,
        ).where(
            RelationshipEvent.actor_id == window.actor_id,
            RelationshipEvent.subject_id == (window.id if group else subject_id),
            RelationshipEvent.kind == kind, Turn.window_id == window.id,
            RelationshipEvent.source_event_ids[1].as_string() == refs[1],
            RelationshipEvent.source_event_ids[2].as_string() == refs[2],
            RelationshipEvent.source_event_ids[4].as_string() == refs[4], Turn.created_at >= created,
        ).limit(1))
        if superseded:
            return False
        if "view" not in data:
            note = "{}"
    await RelationshipService(db, actor_id=window.actor_id).record_event(
        subject_id=window.id if group else subject_id,
        kind=kind,
        origin=Origin.model_inference, weight=0.0, source_event_ids=list(refs),
        note=note, turn_id=task_id, apply_to_projection=False,
    )
    return True


def authored_receipt(*, include_speech: bool = False):
    """A delivered action can start a review, but its words cannot support it.

    A past quote also calls for an input-only reading. Only replies based
    on an actual authored setting can trigger a comparison with that setting.
    """
    from ling.domains.conversation.context_sources import delivered_reply

    pattern = "(^|,)(relationship_setting|speech_origin):" if include_speech else "(^|,)relationship_setting:"
    return delivered_reply() & Message.memory_hidden_at.is_(None) & (
        func.array_to_string(Message.context_sources, ",").op("~")(pattern)
    )


async def revise(
    db: AsyncSession, *, subject_id: str, window: Window, source: Message, reply: Message,
    previous: Reflection, note: str, policy: MemoryPolicy,
    group_sources: frozenset[str] = frozenset(), persona_id: str | None = None,
    poll: bool = False, other: Reflection | None = None,
    additional_sources: tuple[str, ...] = (), recalled: tuple[Reflection, ...] = (),
    input_only: bool = False,
) -> bool:
    """Publish under the subject and window locks. Never rebind the poll original."""
    turn_id = reply.turn_id
    if not turn_id or note == (previous.note or "{}"):
        return False
    if poll:
        from ling.domains.attention.exchange import poll_reply_source

        if await poll_reply_source(db, turn_id=turn_id) != source.id:
            return False
    elif source.turn_id != turn_id:
        return False
    await db.refresh(window, with_for_update=True)
    # A delayed outbox row may start after a clear, even after another fresh edition.
    # Check the source time, not when the worker finally received the row.
    if await db.scalar(events(window, subject_id, group=previous.group).where(
        RelationshipEvent.note == "{}", RelationshipEvent.occurred_at >= source.created_at,
    ).limit(1)):
        return False
    if previous != await current(
        db, window=window, subject_id=subject_id, policy=policy, group_sources=group_sources,
        persona_id=persona_id, group=previous.group, local=poll,
    ):
        return False
    if input_only and not await db.scalar(select(Message.id).where(
        Message.id == reply.id, Message.window_id == window.id, Message.turn_id == turn_id,
        authored_receipt(include_speech=True),
    )):
        return False
    context = []
    for ref in (() if input_only else reply.context_sources or []):
        original = message_ref(ref, window, group_sources)
        if original is None:
            return False
        context.append(original)
    access = (await _proofs(db, {subject_id})).get(subject_id)
    if not access:
        return False
    _, proof = access
    # Both optional outputs from one prompt inherit all of that prompt's evidence.
    sources = [f"message:{source.id}"]
    if not input_only:
        sources.append(f"message:{reply.id}")
    sources.extend(f"message:{key}" for key in additional_sources)
    if poll and source.id not in group_sources:
        sources.append(f"poll:{source.id}")
    inherited = [
        r for view in (previous, other, *recalled) if view and view.note for r in view.refs[3:]
        if r.startswith(("message:", "member:", "epoch:", "poll:"))
    ]
    base = (*previous.refs[:3], f"window:{window.id}", *proof)
    refs = tuple(dict.fromkeys((*base, *inherited, *sources, *context)))
    material = await evidence(
        db, window=window, subject_id=subject_id, refs=refs, policy=policy,
        group_sources=group_sources, local=poll, clearing=note == "{}",
    )
    # Inheriting a group's proofs can include many people. Require the specific
    # original, not merely any one of those members, to have spoken this time.
    original_source = next((msg for msg in material if msg.id == source.id and msg.role == "user"), None)
    if not original_source or (not input_only and not any(
        msg.id == reply.id and msg.role == "actor" for msg in material
    )):
        return False
    if window.visibility == "group_scope" and original_source.sender_subject_id != subject_id:
        return False
    if note == "{}":
        refs = (*base, *sources[:2])
    return await record(
        db, window=window, subject_id=subject_id, group=previous.group,
        note=note, task_id=turn_id, refs=refs,
    )


def prior_view_ref(view: Reflection) -> str:
    digest = hashlib.sha256(json.dumps([view.note, view.refs]).encode()).hexdigest()
    return f"group_view:{view.event_id}:{digest}"


async def prior_group_views(
    session: AsyncSession, *, window: Window, subject_id: str, policy: MemoryPolicy,
    origins: tuple[tuple[str, frozenset[str]], ...], persona_id: str | None = None,
) -> list[Reflection]:
    """A verified earlier perspective is context, never the new account's write head."""
    if not origins or window.visibility != "group_scope" or policy.shared_events != "enabled":
        return []
    from ling.domains.group_audience import group_binding
    from ling.infra.group_identity import current_group

    group = await current_group(session, window.id)
    binding = await group_binding(session, window, persona_id)
    if not group or not binding:
        return []
    # A newer local view, withdrawal or clear wins. Never uncover its predecessor.
    if await session.scalar(events(window, subject_id, group=True).limit(1)):
        return []
    targets = {row.id: row for row in await session.scalars(select(Window).where(
        Window.id.in_([wid for wid, _ in origins]), Window.actor_id == window.actor_id,
        Window.subject_id == window.subject_id, Window.visibility == "group_scope",
    ))}
    result = []
    for wid, ids in sorted(origins):
        old = targets.get(wid)
        if not old or not ids:
            continue
        view = await current(
            session, window=old, subject_id=subject_id, policy=policy, group=True,
            group_sources=ids, persona_id=binding.persona_id,
        )
        if not view or not view.note or not view.event_id:
            continue
        messages = {r.removeprefix("message:") for r in view.refs if r.startswith("message:")}
        if not messages or not messages.issubset(ids):
            continue
        event = await session.get(RelationshipEvent, view.event_id, populate_existing=True)
        if event and event.target_group_id == group.id and event.note == view.note:
            result.append(view)
    return result
