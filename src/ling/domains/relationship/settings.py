"""Author context belongs to a person or a receiving group, never a member of that group."""

from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.group_audience import group_address as address
from ling.domains.group_audience import group_receiver_version
from ling.infra.models import ConnectorInstance, RelationshipEvent, RelationshipSetting, Window


async def retire_reappraisals(session: AsyncSession, setting: RelationshipSetting) -> None:
    """Retire only interpretations that read this version of this starting point."""
    await session.execute(update(RelationshipEvent).where(
        RelationshipEvent.actor_id == setting.actor_id,
        RelationshipEvent.subject_id == (setting.window_id or setting.subject_id),
        RelationshipEvent.kind == ("group_reappraisal" if setting.window_id else "personal_reappraisal"),
        RelationshipEvent.source_event_ids[4].as_string() == f"setting:{setting.revision}",
    ).values(note=None))


def group_windows(actor_id: str):
    return select(Window, ConnectorInstance.display_name).join(
        ConnectorInstance, (Window.origin_scope == ConnectorInstance.scope)
        & (Window.origin_instance_id == ConnectorInstance.instance_id),
    ).where(
        Window.actor_id == actor_id, Window.visibility == "group_scope",
        Window.channel.in_(("onebot", "qqbot")), Window.archived.is_(False),
        Window.origin_status == "known", Window.origin_scope == Window.channel,
        Window.connector_window_ref != "", ConnectorInstance.deleted_at.is_(None),
    )


def matches_group(row: RelationshipSetting, window: Window, receiver: str | None) -> bool:
    return (
        row.window_id == window.id and receiver is not None and row.account_ref == receiver
        and (row.actor_id, row.channel, row.instance_id, row.group_ref) == address(window)
    )


async def current_setting(
    session: AsyncSession, actor_id: str, *, subject_id: str | None = None, window: Window | None = None,
) -> RelationshipSetting | None:
    if (window is None) == (subject_id is None):
        raise ValueError("缺少唯一的关系对象")
    row = await session.scalar(select(RelationshipSetting).where(
        RelationshipSetting.actor_id == actor_id,
        RelationshipSetting.window_id == window.id if window else RelationshipSetting.subject_id == subject_id,
    ).execution_options(populate_existing=True))
    if row and window and not matches_group(row, window, await group_receiver_version(session, window)):
        return None
    return row
