"""AudienceSnapshot：本轮冻结的受众快照 + 统一取数出口。

核心约束：

> "把'模型能读到，但不能说出'当成了可执行的隐私边界。这条边界守不住。
> 中性摘要仍然携带事实……确定性的做法是在检索、排序和组装提示**之前**
> 用代码核验来源、owner、身份绑定、目标受众、授权版本、有效期和撤回状态；
> 无权内容根本不进入该轮模型输入。"

本模块就是那个"唯一出口"。所有会进入模型输入的内容
（长期记忆、情节、意识条目、交接胶囊）都必须经过它的 `allows_*` 判定。

设计要点：
- **冻结**：一轮开始时创建，本轮中途的授权/模式变更不影响已开始的轮次
- **交集**：可用范围 = 模式 ∩ 授权 ∩ 受众 ∩ 来源（不是任一层级的继承）
- **来源核对**：群聊内容只能在本群用；别的群、私聊事实一律不进入
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import SQLColumnExpression, false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from ling.contracts.v1 import Visibility
from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.domains.consent.service import ConsentService
from ling.domains.group_origins import approved_origins
from ling.domains.private_continuity import Bounds, limits
from ling.domains.visibility import readable_visibilities
from ling.infra.memory_privacy import open_purge_exists
from ling.infra.models import MemoryEpisode, MemoryRow, SessionPolicyRow, Window

# 群聊里允许出现的来源可见范围。**只有本群**的 group_scope 与 public。
_GROUP_ALLOWED_SOURCES = {"group_scope", "public"}
# 私聊里允许出现的来源可见范围。群里说的话默认不进私聊。
_PRIVATE_ALLOWED_SOURCES = {"subject_private", "window_private", "public"}
# 记录可以比原件更窄。任一侧限窗或限群时，都要能核实是同一个窗口。
_WINDOW_SCOPES = frozenset({"window_private", "group_scope"})


def allows_current_state(mode: str, *, purge_open: bool) -> bool:
    """选择与表达都不能把跨窗口的即时感受带进完全隔离或正在清理的会话。"""
    return not purge_open and mode in {IsolationMode.per_window, IsolationMode.continuous}


async def choice_state_visible(
    session: AsyncSession, *, actor_id: str, window_id: str, subject_id: str | None,
) -> bool:
    # 选择时还没有正文的受众快照。用已确认的说话人检查隔离设置。
    # 没有说话人时只核对窗口范围，不据此推断群成员的身份或关系。
    audience = subject_id or Window.subject_id
    query = select(SessionPolicyRow.mode, open_purge_exists(audience)).select_from(Window).outerjoin(
        SessionPolicyRow, SessionPolicyRow.subject_id == audience,
    ).where(
        Window.id == window_id, Window.actor_id == actor_id, Window.archived.is_(False),
        Window.recovery_owner_subject_id.is_(None),
    )
    if subject_id:
        query = query.where(or_(Window.visibility == "group_scope", Window.subject_id == subject_id))
    row = (await session.execute(query)).one_or_none()
    if row is None:
        return False
    mode, purge_open = row
    return allows_current_state(mode if mode is not None else IsolationMode.per_window, purge_open=purge_open)


@dataclass(frozen=True)
class AudienceSnapshot:
    """本轮冻结的受众快照。构造后不可变，避免轮次中途被改。"""

    subject_id: str
    window_id: str
    window_visibility: str
    mode: IsolationMode
    revision: int
    cross_device_granted: bool
    frozen_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    whole_group_source_ids: frozenset[str] = frozenset()
    private: Bounds | None = None
    group_origins: tuple[tuple[str, frozenset[str]], ...] = ()

    @property
    def group_windows(self) -> frozenset[str]:
        return frozenset((self.window_id, *(w for w, _ in self.group_origins)))

    @property
    def is_group(self) -> bool:
        return self.window_visibility == "group_scope"

    # ---------------------------------------------------------- 各来源的准入

    def allows_long_term_memory(self) -> bool:
        """sealed 模式不读任何长期记忆。"""
        return self.mode is not IsolationMode.sealed

    def allows_awareness(self) -> bool:
        return self.mode is IsolationMode.continuous

    def allows_handoff_capsule(self) -> bool:
        """sealed 不读胶囊（否则模式说明与实际行为不一致）。"""
        return self.mode is not IsolationMode.sealed and not self.is_group

    def memory_row_visible(self, row: MemoryRow) -> bool:
        return (not self.private or self.private.visible(row)) and self._source_allowed(
            row.visibility, row.source_visibility, row.source_window_id, row.source_message_id,
        )

    def episode_visible(self, episode: MemoryEpisode) -> bool:
        return (not self.private or episode.window_id == self.window_id) and self._source_allowed(
            episode.visibility, episode.source_visibility, episode.window_id, episode.source_message_id,
        )

    def memory_row_predicate(self) -> ColumnElement[bool]:
        predicate = self._source_predicate(
            MemoryRow.visibility, MemoryRow.source_visibility, MemoryRow.source_window_id, MemoryRow.source_message_id,
        )
        return predicate & self.private.predicate() if self.private else predicate

    def episode_predicate(self) -> ColumnElement[bool]:
        predicate = self._source_predicate(
            MemoryEpisode.visibility, MemoryEpisode.source_visibility, MemoryEpisode.window_id,
            MemoryEpisode.source_message_id,
        )
        return predicate & (MemoryEpisode.window_id == self.window_id) if self.private else predicate

    def _source_predicate(
        self, visibility: SQLColumnExpression[str], source: SQLColumnExpression[str],
        window_id: SQLColumnExpression[str | None], message_id: SQLColumnExpression[str | None],
    ) -> ColumnElement[bool]:
        """在查询限量前取记录与来源受众的交集，逐条复核见 _source_allowed。"""
        if not self.allows_long_term_memory():
            return false()
        eligible = visibility.in_(self._allowed_visibilities()) & source.in_(self._allowed_sources())
        scoped = visibility.in_(_WINDOW_SCOPES) | source.in_(_WINDOW_SCOPES)
        same_window = window_id == self.window_id if self._has_window() else false()
        if self.is_group and self.group_origins:
            for origin, mids in self.group_origins:
                qualified = (source == "group_scope") & message_id.in_(mids)
                same_window = (same_window & ~message_id.in_(mids)) | (qualified & (window_id == origin))
        eligible = eligible & or_(~scoped, same_window)
        if not self.is_group:
            return eligible
        # 群聊原件仍需本轮的可读凭据，公开原件只受记录本身的范围约束。
        return eligible & or_(
            source != "group_scope", message_id.is_not(None) & message_id.in_(self.whole_group_source_ids),
        )

    def _source_allowed(
        self, visibility: str, source: str, window_id: str | None, message_id: str | None,
    ) -> bool:
        if not self.allows_long_term_memory() or visibility not in self._allowed_visibilities():
            return False
        if source not in self._allowed_sources():
            return False
        scoped = visibility in _WINDOW_SCOPES or source in _WINDOW_SCOPES
        expected = self.window_id
        if self.is_group and message_id:
            expected = next((w for w, members in self.group_origins if message_id in members), expected)
            if expected != self.window_id and source != "group_scope":
                return False
        if scoped and (not self._has_window() or window_id != expected):
            return False
        return source != "group_scope" or (
            message_id is not None and message_id in self.whole_group_source_ids
        )

    def _has_window(self) -> bool:
        return bool(self.window_id and self.window_id.strip())

    def _allowed_visibilities(self) -> set[str]:
        # 委托到唯一权威实现，避免规则漂移
        return {
            v.value
            for v in readable_visibilities(
                is_group=self.is_group,
                cross_device_granted=self.cross_device_granted,
            )
        }

    def _allowed_sources(self) -> set[str]:
        return _GROUP_ALLOWED_SOURCES if self.is_group else _PRIVATE_ALLOWED_SOURCES

    # ---------------------------------------------------------- 创建

    @classmethod
    async def freeze(
        cls,
        session: AsyncSession,
        *,
        subject_id: str,
        window_id: str,
        window_visibility: str,
        whole_group_source_ids: frozenset[str] = frozenset(),
    ) -> AudienceSnapshot:
        policy = await AwarenessService(session).policy(subject_id)
        consent = ConsentService(session)
        cross_device = await consent.is_active(subject_id, "memory.cross_device")
        mapped = {}
        if window_visibility == "group_scope" and whole_group_source_ids:
            # Current originals stay local in isolated mode. Strip out foreign
            # IDs even when the endpoints were separated after model selection.
            from ling.infra.group_identity import retained_original
            from ling.infra.models import Message

            if policy.mode is IsolationMode.continuous:
                mapped = await approved_origins(session, window_id, whole_group_source_ids)
            local_ids = await session.scalars(select(Message.id).where(
                Message.id.in_(whole_group_source_ids), Message.window_id == window_id,
                retained_original(),
            ))
            whole_group_source_ids = frozenset(local_ids).union(*mapped.values())
        return cls(
            subject_id=subject_id,
            window_id=window_id,
            window_visibility=window_visibility,
            mode=policy.mode,
            revision=policy.revision,
            cross_device_granted=cross_device,
            whole_group_source_ids=whole_group_source_ids, group_origins=tuple(mapped.items()),
            private=await limits(session, subject_id, window_id) if window_visibility == "subject_private" else None,
        )

    def describe(self) -> dict[str, object]:
        return {
            "mode": self.mode.value,
            "revision": self.revision,
            "window_visibility": self.window_visibility,
            "is_group": self.is_group,
            "long_term_memory": self.allows_long_term_memory(),
            "awareness": self.allows_awareness(),
            "handoff_capsule": self.allows_handoff_capsule(),
            "cross_device": self.cross_device_granted,
        }


def visibility_set(snapshot: AudienceSnapshot) -> set[Visibility]:
    """把快照翻译成契约层的可见范围集合（供 recall 使用）。"""
    return readable_visibilities(
        is_group=snapshot.is_group,
        cross_device_granted=snapshot.cross_device_granted,
    )


__all__ = ["AudienceSnapshot", "readable_visibilities", "visibility_set"]
