"""Small version fences around a single foreground decision, without reading chat text."""

from dataclasses import replace

from ling.domains.persona.service import PersonaIdSnapshot, PersonaService
from ling.domains.presence.availability import attention as attention
from ling.domains.work.service import digest
from ling.kernel import life_persona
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
    material = life_persona.project(persona)
    return material, digest([cfg.persona_id, persona.revision if persona else None, life_persona.render(material)])


def priority_context(*, policy, config, persona, focus, permit):
    # Preference is a single decision. Only actual actions may move ActivityForeground.
    return digest([policy, config, persona, focus, permit])
