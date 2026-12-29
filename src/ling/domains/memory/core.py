"""核心记忆按标签保存，每轮按受众、优先级和可用上下文选取。"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory.purge import has_open_purge
from ling.domains.memory.service import MemoryService, active_source
from ling.domains.private_continuity import Bounds, digest
from ling.infra.memory_privacy import open_purge_exists
from ling.infra.models import CoreMemoryRow, MemoryRow, Subject, utcnow
from ling.infra.security import new_id
from ling.ports.config import MemoryPolicy

# 注入时的字符预算（约等于 token），避免核心块吃掉太多上下文
DEFAULT_CHAR_BUDGET = 800


@dataclass
class CoreMemoryView:
    core_id: str
    label: str
    text: str
    priority: int
    origin_kind: str
    scope: str
    active: bool
    source_memory_id: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


def _pin_source(now: datetime, *, corrected_by: str | None = None):
    return and_(
        MemoryRow.kind == "assertion",
        MemoryRow.origin == "user_statement",
        MemoryRow.visibility == "subject_private",
        MemoryRow.source_visibility == "subject_private",
        MemoryRow.fact_phase == "current",
        MemoryRow.retracted.is_(False) if corrected_by is None else and_(
            MemoryRow.retracted.is_(True), MemoryRow.superseded_by == corrected_by,
        ),
        MemoryRow.archived_at.is_(None),
        or_(MemoryRow.valid_from.is_(None), MemoryRow.valid_from <= now),
        or_(MemoryRow.valid_until.is_(None), MemoryRow.valid_until > now),
        active_source(MemoryRow),
    )


class CoreMemoryService:
    """核心记忆的唯一写入方。"""

    def __init__(self, session: AsyncSession, *, policy: MemoryPolicy | None = None) -> None:
        self._session = session
        self._retention = MemoryService(session, policy=policy)

    async def upsert(
        self,
        *,
        subject_id: str,
        label: str,
        text: str,
        priority: int = 100,
        origin_kind: str = "manual",
        scope: str = "private",
    ) -> CoreMemoryView:
        """写入或更新一条核心记忆（同 label 覆盖）。

        同 label 覆盖而不是新增：避免"关于边界记了十条互相矛盾"。
        这正是 某同类实现 强调的"单值属性改口接修订关系"的简化版——
        核心记忆数量少、由人管理，直接覆盖并能看到最新值即可。
        """
        label = label.strip()
        if len(label) > 64:
            raise ValueError("核心记忆标签最多 64 字")
        text = text.strip()
        if not label or not text:
            raise ValueError("核心记忆的 label 与 text 都不能为空")
        if scope not in {"private", "group", "global"}:
            raise ValueError(f"未知作用域: {scope}")
        await self._session.execute(select(Subject.id).where(Subject.id == subject_id).with_for_update())

        row = (
            await self._session.execute(
                select(CoreMemoryRow).where(
                    CoreMemoryRow.subject_id == subject_id,
                    CoreMemoryRow.label == label,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            row = CoreMemoryRow(
                id=new_id("core"),
                subject_id=subject_id,
                label=label,
                text=text,
                priority=priority,
                origin_kind=origin_kind,
                scope=scope,
                active=True,
            )
            self._session.add(row)
        else:
            if row.source_memory_id is not None:
                raise ValueError("请在原记忆中纠正这条固定记忆")
            row.text = text
            row.priority = priority
            row.scope = scope
            row.active = True
            row.updated_at = utcnow()
        await self._session.flush()
        return self._view(row)

    async def set_pin(self, subject_id: str, memory_id: str, pinned: bool) -> bool:
        await self._session.execute(select(Subject.id).where(Subject.id == subject_id).with_for_update())
        if await has_open_purge(self._session, subject_id=subject_id):
            return False
        pin = await self._session.scalar(select(CoreMemoryRow).where(
            CoreMemoryRow.subject_id == subject_id, CoreMemoryRow.source_memory_id == memory_id,
        ))
        if not pinned:
            if pin is not None:
                await self._session.delete(pin)
                return True
            return False
        now = utcnow()
        source = await self._session.scalar(select(MemoryRow).where(
            MemoryRow.id == memory_id, MemoryRow.subject_id == subject_id, _pin_source(now),
            self._retention._retained_memory(now),
        ).with_for_update())
        if source is None:
            return False
        if pin is None:
            core_id = new_id("core")
            self._session.add(CoreMemoryRow(
                id=core_id, subject_id=subject_id, label=core_id, text="",
                priority=100, origin_kind="derived", scope="private", active=True,
                source_memory_id=memory_id,
            ))
        else:
            pin.active = True
        await self._session.flush()
        return True

    async def follow_correction(self, subject_id: str, old_id: str, new_id: str) -> None:
        """Move an existing, usable private pin under the correction's subject lock.

        The old row was retracted in this transaction. Accept only that exact
        replacement and check the other source and lifetime gates on both rows.
        Never create or reactivate a pin just because somebody edited a memory.
        """
        pin = await self._session.scalar(select(CoreMemoryRow).where(
            CoreMemoryRow.subject_id == subject_id, CoreMemoryRow.source_memory_id == old_id,
            CoreMemoryRow.active.is_(True), CoreMemoryRow.scope == "private",
            CoreMemoryRow.origin_kind == "derived",
        ).with_for_update())
        if pin is None:
            return
        now = utcnow()
        eligible = set(await self._session.scalars(select(MemoryRow.id).where(
            MemoryRow.subject_id == subject_id, MemoryRow.id.in_((old_id, new_id)),
            self._retention._retained_memory(now),
            or_(
                and_(MemoryRow.id == old_id, _pin_source(now, corrected_by=new_id)),
                and_(MemoryRow.id == new_id, MemoryRow.supersedes == old_id, _pin_source(now)),
            ),
        )))
        if eligible == {old_id, new_id}:
            pin.source_memory_id = new_id
        else:
            pin.active = False
        pin.updated_at = now
        await self._session.flush()

    async def list_active(
        self, subject_id: str, *, limit: int | None = None, is_group: bool = False
    ) -> list[CoreMemoryView]:
        """管理页读取全部有效记录，渲染时先过滤受众，再取够本轮使用的记录。

        清理进行中返回空：核心记忆是**每轮常驻**的注入块，比检索更容易泄漏。
        用户在后台点了"删除"之后，下一轮回复里还会照常出现"她怕黑"——
        那比检索命中更难解释。
        """
        return [item async for item in self._active(subject_id, limit=limit, is_group=is_group)]

    async def _active(
        self, subject_id: str, *, limit: int | None = None, is_group: bool = False,
        access: Bounds | None = None,
    ) -> AsyncGenerator[CoreMemoryView]:
        # An empty pin list is common. Probe just the index before planning
        # the full source check. Recheck purge status in the actual read.
        active = (CoreMemoryRow.subject_id == subject_id, CoreMemoryRow.active.is_(True))
        if await self._session.scalar(select(CoreMemoryRow.id).where(*active).limit(1)) is None:
            return
        now = utcnow()
        stmt = (
            select(CoreMemoryRow, MemoryRow)
            .outerjoin(MemoryRow, MemoryRow.id == CoreMemoryRow.source_memory_id)
            .where(
                *active, ~open_purge_exists(subject_id),
                or_(
                    CoreMemoryRow.source_memory_id.is_(None),
                    and_(
                        MemoryRow.subject_id == subject_id, _pin_source(now), self._retention._retained_memory(now),
                    ),
                ),
            )
            .order_by(CoreMemoryRow.priority, CoreMemoryRow.label)
        )
        if is_group:
            stmt = stmt.where(CoreMemoryRow.scope.in_(("group", "global")))
        elif access:
            stmt = stmt.where(or_(
                (CoreMemoryRow.scope == "global") & CoreMemoryRow.source_memory_id.is_(None),
                CoreMemoryRow.source_memory_id.is_not(None) & access.predicate(),
            )).execution_options(populate_existing=True)
        if limit is not None:
            stmt = stmt.limit(limit)
        # Stream candidates in priority order. A page of long entries must not
        # hide the first short one, nor require materializing every pinned text.
        rows = await self._session.stream(stmt)
        try:
            async for row, source in rows:
                yield self._view(row, source)
        finally:
            await rows.close()

    async def render(
        self, *, subject_id: str, is_group: bool = False, budget: int = DEFAULT_CHAR_BUDGET,
        access: Bounds | None = None, receipts: set[str] | None = None,
    ) -> str:
        """渲染成可注入的文本块。

        群聊里 ``scope=private`` 的核心记忆**不注入**：群里不该出现
        "用户怕黑""用户在吃抗抑郁药"这类私聊才该说的内容。
        """
        lines: list[str] = []
        async with aclosing(self._active(subject_id, is_group=is_group, access=access)) as items:
            async for item in items:
                if budget < len("- [] "):
                    break
                line = f"- [{item.label}] {item.text}"
                if len(line) <= budget:
                    lines.append(line)
                    # Global owner-authored text is not a derived private
                    # source and must not invalidate an unrelated local reply.
                    if receipts is not None and access and item.source_memory_id:
                        receipts.add("private_core:" + digest(
                            access.receipt, item.core_id, item.source_memory_id, item.updated_at, item.scope, line,
                        ))
                    budget -= len(line)
        if not lines:
            return ""
        return (
            "和对方相处时记住这些：\n"
            + "\n".join(lines)
        )

    async def deactivate(self, core_id: str, subject_id: str) -> bool:
        await self._session.execute(select(Subject.id).where(Subject.id == subject_id).with_for_update())
        row = await self._session.get(CoreMemoryRow, core_id)
        if row is None or row.subject_id != subject_id:
            return False
        row.active = False
        row.updated_at = utcnow()
        await self._session.flush()
        return True

    @staticmethod
    def _view(row: CoreMemoryRow, source: MemoryRow | None = None) -> CoreMemoryView:
        return CoreMemoryView(
            core_id=row.id,
            label="固定记忆" if source is not None else row.label,
            text=source.text if source is not None else row.text,
            priority=int(row.priority or 100),
            origin_kind=row.origin_kind,
            scope=row.scope,
            active=bool(row.active),
            source_memory_id=row.source_memory_id,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


__all__ = ["DEFAULT_CHAR_BUDGET", "CoreMemoryService", "CoreMemoryView"]
