"""群消息的直入归属和轮询资格。

新入站已由连接器凭受信实例和事件号认领。原生浏览在调用模型前已经有 turn_id，
普通选话则先保存一条待判断的原件。两者都仍可能处于未读状态，不应再被轮询认领。
"""
from __future__ import annotations

import hashlib

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from ling.infra.models import AttentionCursorRow, Message, utcnow

_DIRECT = "group_direct:"


def eligible_for_group_poll() -> ColumnElement[bool]:
    """已归属直入的原件仍可在群历史中看到，不能再次作为发言来源。"""
    from ling.infra.group_routing import eligible

    return and_(
        eligible(), Message.turn_id.is_(None),
        or_(Message.handled_reason.is_(None), ~Message.handled_reason.startswith(_DIRECT, autoescape=True)),
    )


def direct_selection_key(client_turn_id: str) -> str:
    # 使用和 Turn 相同的可信事件键，在当前窗口内只复用尚未完成的选择。
    return _DIRECT + hashlib.sha256(client_turn_id.encode()).hexdigest()


async def pending_direct_source(
    session: AsyncSession, window_id: str, subject_id: str, key: str,
) -> str | None:
    return await session.scalar(select(Message.id).where(
        Message.window_id == window_id, Message.sender_subject_id == subject_id,
        Message.role == "user", Message.attention_state == "unseen", Message.turn_id.is_(None),
        Message.handled_reason == key,
    ).with_for_update())


async def can_reverse_wake(session: AsyncSession, window_id: str) -> bool:
    """与轮询按同一顺序先锁游标，再认领原件。已有轮询在看时保持它的归属。"""
    now = utcnow()
    await session.execute(insert(AttentionCursorRow).values(
        window_id=window_id, next_due_at=now, last_sequence=0,
    ).on_conflict_do_nothing(index_elements=[AttentionCursorRow.window_id]))
    row = await session.get(
        AttentionCursorRow, window_id, with_for_update=True, populate_existing=True,
    )
    return row is not None and (row.lease_until is None or row.lease_until <= now)
