"""Retire follow-ups and return the same source selection for pending contact."""

from sqlalchemy import Select, and_, case, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ling.infra.models import ActivityRow, IntentRow


async def withdraw_followups(
    session: AsyncSession, *, subject_id: str, window_id: str, message_id: str,
) -> Select[tuple[str]]:
    # 跟进可能直接引用原消息，也可能引用由消息发起的活动。
    refs_for_message = (f"msg:{message_id}", f"message:{message_id}")
    parent = aliased(IntentRow)
    activities = select("activity:" + ActivityRow.id).join(parent, ActivityRow.intent_id == parent.id).where(
        parent.subject_id == subject_id, parent.window_id == window_id, parent.source_kind == "message",
        parent.source_ref.in_(refs_for_message),
    )
    linked = (
        IntentRow.subject_id == subject_id, IntentRow.window_id == window_id,
        IntentRow.kind == "reach_out", or_(
            and_(IntentRow.source_kind == "message", IntentRow.source_ref.in_(refs_for_message)),
            and_(IntentRow.source_kind == "activity", IntentRow.source_ref.in_(activities)),
        ),
    )
    await session.execute(update(IntentRow).where(*linked).values(
        goal="来源已遗忘", rationale=None,
        state=case((IntentRow.state == "open", "dropped"), else_=IntentRow.state),
    ))
    return select("intent:" + IntentRow.id).where(*linked)
