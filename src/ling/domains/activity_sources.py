"""Check current source records; a materialized summary is not a grant."""

from sqlalchemy import select

from ling.domains.evidence_kinds import schedule_sources
from ling.domains.intent.self_source import source_visibility
from ling.infra.memory_privacy import active_message, open_purge_exists
from ling.infra.models import IntentRow, Message, Window, utcnow


def _msg_id(ref):
    prefix, _, value = ref.partition(":")
    return value if prefix in {"msg", "message"} else None


async def source_current(db, activity, *, now=None):
    if refs := schedule_sources(activity):
        from ling.infra.agenda_source_refs import stale_schedule_observations

        if await stale_schedule_observations(
            db, actor_id=activity.actor_id, now=now or utcnow(), segment_ids=refs,
        ):
            return False
    refs = {r for r in (activity.source_event_ids or []) if isinstance(r, str)}
    for ref in refs:
        if ref.startswith("work:"):
            from ling.domains.work.service import current
            from ling.infra.models import WorkRow

            item = await db.get(WorkRow, ref[5:])
            if not item or item.actor_id != activity.actor_id or not await current(db, item):
                return False
    intent = await db.get(IntentRow, activity.intent_id) if activity.intent_id else None
    if activity.intent_id and (not intent or intent.actor_id != activity.actor_id):
        return False
    if intent:
        if intent.window_id:
            window = await db.get(Window, intent.window_id)
            if (
                not window
                or window.archived
                or window.actor_id != activity.actor_id
                or window.subject_id != intent.subject_id
            ):
                return False
            if activity.visibility == "public" and window.visibility != "public":
                return False
        if intent.subject_id and await db.scalar(select(open_purge_exists(intent.subject_id))):
            return False
        if intent.source_kind == "self":
            bound = await source_visibility(
                db,
                actor=activity.actor_id,
                ref=intent.source_ref or "",
                window_id=intent.window_id,
                subject_id=intent.subject_id,
                kind="act",
            )
            if not bound or (activity.visibility == "public" and bound != "public"):
                return False
        if intent.source_kind == "message":
            if not _msg_id(intent.source_ref or ""):
                return False
            refs.add(intent.source_ref)
    ids = {key for ref in refs if (key := _msg_id(ref))}
    if ids:
        stmt = (
            select(Message.id)
            .join(Window, Window.id == Message.window_id)
            .where(
                Message.id.in_(ids),
                active_message(),
                Message.recovery_record_only.is_(False),
                Window.actor_id == activity.actor_id,
                Window.archived.is_(False),
                ~open_purge_exists(Window.subject_id),
            )
        )
        if intent and intent.window_id:
            stmt = stmt.where(Window.id == intent.window_id, Window.subject_id == intent.subject_id)
        elif activity.visibility == "public" or not intent:
            # Legacy activities have no independent audience identity.
            stmt = stmt.where(Window.visibility == "public")
        if set(await db.scalars(stmt)) != ids:
            return False
    return True


async def unbound(db, activity):
    """Reads with no recipient must not turn a window-bound receipt into general self lore."""
    if any(isinstance(r, str) and r.startswith("work:") for r in activity.source_event_ids or []):
        return False  # Work experiences use their own audience-scoped projection.
    if not activity.intent_id:
        return True
    intent = await db.get(IntentRow, activity.intent_id)
    return bool(intent and intent.actor_id == activity.actor_id and not intent.subject_id and not intent.window_id)
