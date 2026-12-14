"""Recheck the original conversation immediately before an external request."""

from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.infra.models import Window
from ling.kernel.visibility import is_group_visibility
from ling.settings.service import published_dialogue_policy


async def external_allowed(
    db: AsyncSession, *, actor: str, window_id: str, subject: str, revision: int,
    privacy_revision: int | None = None,
) -> bool:
    row = await db.get(Window, window_id, populate_existing=True)
    if (row is None or row.actor_id != actor or row.subject_id != subject
            or row.archived or row.recovery_owner_subject_id or is_group_visibility(row.visibility)
            or row.external_tools_paused or row.external_tools_revision != revision):
        return False
    policy = await AwarenessService(db).policy(subject)
    if policy.mode is IsolationMode.sealed or (privacy_revision is not None and policy.revision != privacy_revision):
        return False
    return (await published_dialogue_policy(db)).tools_enabled
