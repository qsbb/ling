"""Small version fences around a single foreground decision, without reading chat text."""

from dataclasses import replace
from datetime import timedelta

from sqlalchemy import select

from ling.domains.persona.service import PersonaIdSnapshot, PersonaService
from ling.domains.work.service import digest
from ling.infra.coordination import DANGLING_TURN_MINUTES
from ling.infra.models import ActivityForeground, Turn, Window
from ling.kernel.independent_activity import _life_persona
from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry


def same_work_settings(started, current) -> bool:
    """Publishing log verbosity alone does not change a model input or permission."""
    if started.revision == current.revision:
        return True
    return started == replace(
        current, revision=started.revision, log_access_denials=started.log_access_denials,
    )


def permit(settings, w=None):
    return EmergencyStopRegistry(settings.data_dir / EMERGENCY_STOP_FILENAME).permit(
        w.window_id if w and w.window_id else "global"
    )


async def persona_view(db, cfg):
    persona = await PersonaService(db).get_or_none(PersonaIdSnapshot(cfg.persona_id))
    material = _life_persona(persona)
    return material, digest([cfg.persona_id, persona.revision if persona else None, material])


async def attention(db, actor, now):
    from ling.domains.presence.body import rest

    state = await rest(db, actor, now)
    if state.occupied:
        return None
    turns = (
        select(Turn.id).join(Window, Window.id == Turn.window_id).where(Window.actor_id == actor)
    )
    if await db.scalar(
        turns.where(
            Turn.state.in_(("pending", "streaming", "stopping")),
            Turn.updated_at >= now - timedelta(minutes=DANGLING_TURN_MINUTES),
        ).limit(1)
    ):
        return None
    focus = await db.get(ActivityForeground, actor)
    latest = await db.scalar(turns.order_by(Turn.created_at.desc(), Turn.id).limit(1))
    return digest([latest, focus.receipt_ref if focus else None, state.generation])


def priority_context(*, policy, config, persona, focus, permit):
    # Preference is a single decision. Only actual actions may move ActivityForeground.
    return digest([policy, config, persona, focus, permit])
