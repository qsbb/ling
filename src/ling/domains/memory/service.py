"""Memory 域：分层记忆、证据、检索、纠正与遗忘。

唯一写入方。分层（设计文档 §6.2）：
- Episode：具体互动的证据化摘要
- Assertion：偏好、稳定事实、知识（带置信度与有效期）
- Procedure：技能经验

硬规则：
1. 检索**先**按 owner + visibility + 有效期 + 撤回状态过滤，**再**排序相关性。
2. 每条记忆必须有 ``source_event_ids``；模型推断不能当事实。
3. 用户纠正生成 supersede/retract，立即让派生内容失效。
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

from sqlalchemy import ColumnElement, and_, case, delete, func, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import MemoryProposal, Origin, TurnState, Visibility
from ling.domains.conversation.service import completed_actor_message
from ling.domains.goals.service import (
    COMMITMENT_MEMORY_STATUS,
    commitment_due_local,
    commitment_memory_state,
    commitment_source_available,
)
from ling.domains.knowledge.service import PROCEDURE_SOURCE_SLOT
from ling.domains.lexical import bm25_scores as _bm25_scores  # noqa: F401 - existing service import
from ling.domains.memory import recall as recall_engine
from ling.domains.memory.compaction import COMPACTION_PREFIX, dissolve_compactions, restore_members
from ling.domains.memory.evidence import (
    HISTORY_QUERY_MARKERS,
    bounded_excerpt,
    classify_usage,
    render_evidence,
    wants_history,
)
from ling.domains.memory.evidence import (
    _is_historical as _is_historical,
)
from ling.domains.memory.evidence import (
    overlapping_evidence as overlapping_evidence,
)
from ling.domains.memory.purge import has_open_purge as has_open_purge
from ling.domains.memory.recall import (
    _CURRENT_FACT_CANDIDATE_LIMIT,
    _KEYWORD_QUERY_TERMS,
    MAX_LAZY_EMBEDS,
    MemoryHit,
    RecallResult,
    _cosine,
    _recency_factor,
    _rerank_batch,
    _topic_tokens,
)
from ling.domains.memory.recall import (
    RECALL_CANDIDATE_LIMIT as RECALL_CANDIDATE_LIMIT,
)
from ling.domains.memory.recall import (
    RELATIVE_SCORE_FLOOR as RELATIVE_SCORE_FLOOR,
)
from ling.domains.memory.recall import (
    RERANK_TOP_N as RERANK_TOP_N,
)
from ling.domains.memory.recall import (
    RRF_K as RRF_K,
)
from ling.domains.memory.recall import (
    RawSignals as RawSignals,
)
from ling.domains.memory.recall import (
    RecallDiagnostics as RecallDiagnostics,
)
from ling.domains.memory.recall import (
    RecallPathCounts as RecallPathCounts,
)
from ling.domains.memory.recall import (
    _rank_map as _rank_map,
)
from ling.domains.memory_sources import (
    ACTOR_IMPRESSION_SLOT,
    active_source,
    effective_retention_days,
)
from ling.domains.memory_sources import SEDIMENT_SLOT as SEDIMENT_SLOT
from ling.infra.models import (
    MEMORY_PREFERENCE_VALUE_SLOTS,
    CommitmentRow,
    ConsentRule,
    CoreMemoryRow,
    MemoryEmbeddingRow,
    MemoryEpisode,
    MemoryRetrievalLog,
    MemoryRow,
    Message,
    Subject,
    Turn,
    Window,
    utcnow,
)
from ling.infra.security import new_id
from ling.ops.diagnostics import new_ref, record, scope
from ling.ports.config import EffectiveConfig, MemoryPolicy

logger = logging.getLogger("ling.domains.memory")

MAX_RETENTION_DAYS = 3650

# "没有重排模型 → rerank_top_n 不生效"这句话每个进程只喊一次
# （MemoryService 每轮都会构造，不限次会被这句日志淹没）。
_RERANK_INACTIVE_WARNED = False


EPISODE_ARCHIVE_DAYS = 180


def retained_assertion(max_days: int, now: datetime) -> ColumnElement[bool]:
    days = func.greatest(1, func.least(func.coalesce(MemoryRow.retention_days, max_days), max_days))
    return func.extract("epoch", MemoryRow.created_at) > now.timestamp() - days * 86400


def embedding_source(
    model: type[MemoryRow] | type[MemoryEpisode], policy: MemoryPolicy, now: datetime,
) -> ColumnElement[bool]:
    live = and_(model.archived_at.is_(None), active_source(model))
    retained = retained_assertion(max(1, int(policy.max_retention_days)), now)
    if model is MemoryRow:
        return and_(live, MemoryRow.retracted.is_(False), retained)
    # Episodes age independently. Keep evidence for an assertion that still references it.
    referenced = select(MemoryRow.id).where(
        MemoryRow.turn_id == MemoryEpisode.turn_id, MemoryRow.subject_id == MemoryEpisode.subject_id,
        MemoryRow.archived_at.is_(None), MemoryRow.retracted.is_(False), retained,
    ).exists()
    return and_(live, or_(MemoryEpisode.occurred_at >= now - timedelta(days=EPISODE_ARCHIVE_DAYS), referenced))


async def current_embedding_ids(
    session: AsyncSession, rows: list[MemoryRow | MemoryEpisode],
) -> set[str]:
    """Check the latest retention policy, original text and source, including after HTTP waits."""
    from ling.domains.memory.purge import open_purge_subjects
    from ling.settings.service import published_memory_policy

    owners = sorted({row.subject_id for row in rows})
    purging = await open_purge_subjects(session, subject_ids=owners)
    policy = await published_memory_policy(session)
    now = datetime.now(UTC)
    eligible: set[str] = set()
    for model, content in ((MemoryRow, MemoryRow.text), (MemoryEpisode, MemoryEpisode.summary)):
        candidates = {
            row.id: (row.subject_id, row.text if isinstance(row, MemoryRow) else row.summary)
            for row in rows if isinstance(row, model) and row.subject_id not in purging
        }
        if not candidates:
            continue
        query = select(model.id, model.subject_id, content).where(
            model.id.in_(candidates), embedding_source(model, policy, now),
        )
        eligible.update(
            memory_id for memory_id, owner, current_text in (await session.execute(query)).all()
            if candidates[memory_id] == (owner, current_text)
        )
    return eligible


async def store_embeddings(
    session: AsyncSession, *, model_id: str,
    rows: list[MemoryRow | MemoryEpisode], vectors: list[list[float]],
) -> dict[str, list[float]]:
    """Recheck the authoritative source after the asynchronous model call."""
    from sqlalchemy.dialects.postgresql import insert

    from ling.infra.models import MemoryEmbeddingRow

    if not rows or not vectors:
        return {}
    owners = sorted({row.subject_id for row in rows})
    await session.execute(
        select(Subject.id).where(Subject.id.in_(owners)).order_by(Subject.id).with_for_update()
    )
    eligible = await current_embedding_ids(session, rows)
    accepted = {
        row.id: vec for row, vec in zip(rows, vectors, strict=False) if row.id in eligible
    }
    if accepted:
        await session.execute(insert(MemoryEmbeddingRow).values([
            {"memory_id": memory_id, "model_id": model_id, "dim": len(vec), "vector": vec}
            for memory_id, vec in accepted.items()
        ]).on_conflict_do_nothing())
    return accepted


class MemoryAudience(Protocol):
    @property
    def subject_id(self) -> str: ...

    @property
    def window_id(self) -> str: ...

    @property
    def window_visibility(self) -> str: ...

    @property
    def is_group(self) -> bool: ...

    def allows_long_term_memory(self) -> bool: ...
    @property
    def whole_group_source_ids(self) -> frozenset[str]: ...

    def memory_row_visible(self, row: MemoryRow) -> bool: ...
    def episode_visible(self, episode: MemoryEpisode) -> bool: ...
    def memory_row_predicate(self) -> ColumnElement[bool]: ...
    def episode_predicate(self) -> ColumnElement[bool]: ...

    @classmethod
    async def freeze(
        cls, session: AsyncSession, *, subject_id: str, window_id: str, window_visibility: str,
        whole_group_source_ids: frozenset[str] = frozenset(),
    ) -> MemoryAudience: ...


_SUMMARY_PREFIX = {
    "name": "用户的名字",
    "likes": "用户喜欢",
    "dislikes": "用户不喜欢",
    "lives_in": "用户住在",
    "works_at": "用户在",
    "has_pet": "用户养了",
    "family": "用户的家人",
    "birthday": "用户的生日",
    "health": "用户的健康情况",
    "habit": "用户的习惯",
    "ongoing_project": "用户在做",
    "important_date": "用户的重要日子",
    "boundary": "用户的边界",
}


def _summary_text(slot: str, values: list[str]) -> str:
    prefix = _SUMMARY_PREFIX.get(slot, "用户提到")
    return f"{prefix}：{'、'.join(values)}"


# 单值槽位：同一主体在同一受众和来源范围内同时只能有一个有效值。
# 住址、名字、职业、生日这类改了就是改了；不关闭旧值的话，
# 「我住杭州」和「我住苏州」会同时有效，模型可能挑旧的回答
# （"改口后仍按旧事实回答"这类问题）。
# 多值槽位（likes / dislikes / habit / has_pet）**绝不**互相取代。
SINGLE_VALUE_SLOTS = {
    "name",
    "lives_in",
    "works_at",
    "birthday",
    "health",
}


def is_single_value(slot: str | None) -> bool:
    return str(slot or "") in SINGLE_VALUE_SLOTS


def _derivation_refs(row: MemoryRow) -> list[str]:
    """Keep older turn-only sources traceable when a derived row has no turn."""
    refs = list(row.source_event_ids or [])
    if row.turn_id and not row.source_message_id and f"turn:{row.turn_id}" not in refs:
        refs.append(f"turn:{row.turn_id}")
    return refs


def _fact_requires_window(visibility: str, source_visibility: str) -> bool:
    local = {Visibility.window_private, Visibility.group_scope}
    return visibility in local or source_visibility in local


def _explicit_preference_target(value: str | None, text: str) -> bool:
    """Require a literal old value next to an explicit replacement marker."""
    if not value or not text:
        return False
    escaped = re.escape(value)
    return re.search(
        rf"""(?:不是|不再喜欢|不喜欢)\s*["“「『]?{escaped}"""
        r"""["”」』]?(?=$|\s|[，。；、：！？,.;!?]|而是|改成|换成|那条|那句|不对)"""
        rf"""|(?:^|[，。；、：！？,.;!?\s"“「『]|刚才|上次|之前|把){escaped}"""
        r"""["”」』]?\s*(?:那条|那句)?\s*(?:不对|说错了|记错了|改成|换成)""",
        text,
    ) is not None


def account_memory_filter(
    subject_id: str, source_accounts: list[str], previous: str | None,
    claimed: tuple[tuple[str, datetime, datetime], ...],
):
    """The preview and the write must agree even after revocation or a second claim."""
    return and_(
        MemoryRow.subject_id != subject_id,
        or_(MemoryRow.source_account.in_(source_accounts), *(
            and_(MemoryRow.subject_id == previous, MemoryRow.source_account == account,
                 MemoryRow.created_at.between(begin, end), MemoryRow.import_key.is_(None))
            for account, begin, end in claimed
        )),
    )


async def restore_account_memories(
    session: AsyncSession, *, subject_id: str, source_accounts: list[str],
    previous: str | None = None, claimed: tuple[tuple[str, datetime, datetime], ...] = (),
) -> int:
    """Return memories and their proven object links in the identity split transaction."""
    if not source_accounts and not claimed:
        return 0
    from ling.domains.memory.entities import EntityService

    moved_ids = list(await session.scalars(
        update(MemoryRow).where(
            account_memory_filter(subject_id, source_accounts, previous, claimed),
        ).values(subject_id=subject_id).returning(MemoryRow.id)
    ))
    await EntityService(session).rehome_memory_objects(subject_id=subject_id, memory_ids=moved_ids)
    return len(moved_ids)


async def remember_completed_activity(
    session: AsyncSession, *, actor_id: str, activity_id: str,
) -> bool:
    """Keep receipt checks, source visibility and experience deduplication in the timeline."""
    from .self_timeline import SelfTimelineService

    timeline = SelfTimelineService(session, actor_id=actor_id)
    return await timeline.record_completed_activity(activity_id) is not None


class MemoryService:
    def __init__(
        self,
        session: AsyncSession,
        *,
        embedder: object | None = None,
        reranker: object | None = None,
        policy: MemoryPolicy | None = None,
        config: EffectiveConfig | None = None,
        secret_reader: Callable[[str], str | None] | None = None,
        release_for_inference: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._session = session
        # Only a dedicated recall session may split its own transaction.
        self._release_for_inference = release_for_inference
        # 记忆策略来自已发布配置的 memory 段。不传时用默认值，
        # 因此未配置时行为与抽取常量之前完全一致。
        #
        # **调用方必须传**：生产里由 ContextCompiler（`kernel/context.py`）与
        # worker 的 memory.extract / memory.archive 从已发布修订构造后传入。
        # 不传只该发生在测试与一次性脚本里。
        self._policy = policy or MemoryPolicy()
        # 语义能力可选：未配置时检索退回 BM25+RRF（字面路径），功能不残缺。
        # 参照实现也是"语义路径默认关闭，明确配置后才启用"。
        #
        # ``config`` 是已发布配置快照：有了它，`build_embedding` 才会先看
        # 网页绑定（memory.embed / memory.rerank），没绑定才退回环境变量。
        # 不传 = 只看环境变量——那正是"设置页绑了也不生效"的旧行为，所以
        # 凡是会走到检索的调用方都必须传（见 `kernel/context.py`）。
        if embedder is None or reranker is None:
            from ling.domains.memory.providers import build_embedding, build_reranker

            embedder = embedder or build_embedding(config, secret_reader=secret_reader)
            reranker = reranker or build_reranker(config, secret_reader=secret_reader)
        self._embedder = embedder
        self._reranker = reranker
        if reranker is None:
            self._warn_rerank_inactive()

    def _warn_rerank_inactive(self) -> None:
        """没有重排模型时，``rerank_top_n`` 是**没有效果**的策略项。

        不能假装它生效：本进程每个轮次都会构造 MemoryService，所以只在
        每个进程里喊一次（模块级标志），否则日志会被这句话淹没。
        """
        global _RERANK_INACTIVE_WARNED
        if _RERANK_INACTIVE_WARNED:
            return
        _RERANK_INACTIVE_WARNED = True
        logger.info(
            "未配置重排模型（设置页绑定 memory.rerank，或环境变量 LING_RERANK_API_KEY）："
            "策略 rerank_top_n=%s 不生效，检索按字面/向量两路融合排序",
            self._policy.rerank_top_n,
        )

    @property
    def policy(self) -> MemoryPolicy:
        """本实例实际使用的策略（便于测试与排障断言"生产到底传了什么"）。"""
        return self._policy

    # ------------------------------------------------------ 保留期（写入/判定）

    def write_retention_days(self) -> int:
        """新写入的行该盖多少天保留期：**写的时候策略是多少就盖多少**。

        这是 ``max_retention_days`` 与行级 ``retention_days`` 冲突的裁决
        （见 ``docs/SETTINGS-TAXONOMY.md`` ④）：

        - 行级 ``retention_days`` 是写入时的**快照 + 更短请求**，不是权威；
        - 策略 ``max_retention_days`` 是**硬上限**，读写两侧都用
          ``min(行值, 上限)`` 裁决；
        - 因此：调小上限立即对所有行生效（隐私安全的方向）；调大上限只对
          **之后写入**的记忆生效，已有行不被改写（旧行保留期是审计事实）。

        旧实现里行默认 365、策略默认 3650，两个默认值互相打架：设置成 3650
        永远不会生效，等于对用户说了假话。
        """
        return max(1, int(self._policy.max_retention_days))

    def effective_retention_days(self, row: object) -> int:
        """一条存量记录的**实际**保留天数 = min(行内值, 策略上限)。"""
        return effective_retention_days(row, max_retention_days=self.write_retention_days())

    # ---------------------------------------------------------- 写入

    async def propose(
        self,
        proposal: MemoryProposal,
        *,
        subject_id: str,
        source_window_id: str | None = None,
        source_account: str | None = None,
        source_message_id: str | None = None,
        source_visibility: str = "subject_private",
        turn_id: str | None = None,
        slot: str | None = None,
        value: str | None = None,
        fact_operation: Literal["assert", "change", "correct", "historical"] = "change",
        occurred_at: datetime | None = None,
        previous_message_id: str | None = None,
    ) -> str | None:
        """接受一条记忆候选。无证据或来源是模型推测时拒绝写入长期记忆。"""
        if not proposal.source_event_ids:
            return None
        if proposal.origin is Origin.model_inference:
            # 模型推测可以进 Episode 的草稿区，但不能作为可检索事实
            return None
        if slot and (turn_id or is_single_value(slot)):
            # The subject lock serializes changes, repeated claims and concurrent correction.
            await self._session.execute(
                select(Subject.id).where(Subject.id == subject_id).with_for_update()
            )
        phase = "historical" if fact_operation == "historical" else "current"
        preference_slot = slot in MEMORY_PREFERENCE_VALUE_SLOTS
        if preference_slot:
            value = (value or "").strip() or None
        if turn_id and slot:
            lookup = select(MemoryRow).where(
                MemoryRow.turn_id == turn_id, MemoryRow.slot == slot, MemoryRow.fact_phase == phase,
            )
            if preference_slot:
                # Match the database's normalized structured value, including
                # the legacy no-value lane. Replay finds archived/retracted
                # rows, too: an old source must never resurrect a preference.
                lookup = lookup.where(func.coalesce(func.trim(MemoryRow.value), "") == (value or ""))
            existing = await self._session.scalar(lookup)
            if existing is not None:
                if is_single_value(slot):
                    # 同轮同槽只足以判重。只有同一原件、同一范围才可复用原记录。
                    if (
                        existing.subject_id != subject_id or existing.kind != proposal.kind
                        or existing.origin != proposal.origin.value
                        or existing.visibility != proposal.visibility.value
                        or existing.source_visibility != source_visibility
                        or existing.source_window_id != source_window_id
                        or existing.source_message_id != source_message_id
                        or existing.source_account != source_account
                        or existing.source_event_ids != proposal.source_event_ids
                        or (
                            _fact_requires_window(proposal.visibility.value, source_visibility)
                            and not (source_window_id or "").strip()
                        )
                    ):
                        return None
                    # 首次写入的值决定事实。重试只能刷新同值措辞。
                    if existing.value != (value or None):
                        return existing.id
                replacement = proposal.text.strip()
                if (
                    existing.subject_id == subject_id
                    and existing.source_message_id is None and source_message_id is None
                    and not existing.retracted and existing.archived_at is None
                    and existing.text != replacement
                ):
                    existing.text = replacement
                    await self._session.execute(
                        delete(MemoryEmbeddingRow).where(MemoryEmbeddingRow.memory_id == existing.id)
                    )
                return existing.id

        recorded_at = utcnow()
        effective_at = occurred_at or recorded_at
        new_id_value = new_id("mem")
        valid_until = proposal.valid_until
        previous: list[MemoryRow] = []
        following: MemoryRow | None = None
        if slot and is_single_value(slot) and proposal.kind == "assertion" and phase == "current":
            previous, following = await self._fact_neighbors(
                subject_id=subject_id, slot=slot, effective_at=effective_at,
                source_window_id=source_window_id, source_visibility=source_visibility,
                visibility=proposal.visibility.value,
            )
        if slot == "likes" and proposal.kind == "assertion" and source_message_id is not None and phase == "current":
            previous, following = await self._preference_neighbors(
                subject_id=subject_id,
                source_window_id=source_window_id,
                source_visibility=source_visibility,
                visibility=proposal.visibility.value,
                source_message_id=source_message_id,
                previous_message_id=previous_message_id,
                operation=fact_operation,
                value=value,
                effective_at=effective_at,
            )
        if following is not None:
            following_at = following.valid_from or following.created_at
            valid_until = min(valid_until, following_at) if valid_until else following_at
        retroactive_correction = bool(
            following is not None and following.fact_operation == "correct"
            and (following.value or following.text).strip() != (value or proposal.text).strip()
        )
        if following is not None and not following.supersedes:
            following.supersedes = new_id_value
        if fact_operation == "historical":
            valid_until = min(valid_until, effective_at) if valid_until else effective_at
        different = [
            item for item in previous
            if (item.value or item.text).strip() != (value or proposal.text).strip()
        ]
        if fact_operation in {"change", "correct"}:
            for item in different:
                item.superseded_by = new_id_value
                if fact_operation == "correct":
                    item.retracted = True
                    item.retracted_at = recorded_at
                    item.retract_reason = "user_correction"
                else:
                    item.valid_until = effective_at
        row = MemoryRow(
            id=new_id_value,
            subject_id=subject_id,
            kind=proposal.kind,
            text=proposal.text.strip(),
            origin=proposal.origin.value,
            visibility=proposal.visibility.value,
            confidence=proposal.confidence,
            source_event_ids=list(proposal.source_event_ids),
            valid_from=None if fact_operation == "historical" else effective_at,
            valid_until=valid_until,
            supersedes=different[0].id if different and fact_operation in {"change", "correct"} else None,
            superseded_by=following.id if following is not None else None,
            consent_revision=0,
            retracted=retroactive_correction,
            retracted_at=recorded_at if retroactive_correction else None,
            retract_reason="user_correction" if retroactive_correction else None,
            source_window_id=source_window_id,
            source_account=source_account,
            source_message_id=source_message_id,
            source_visibility=source_visibility,
            turn_id=turn_id,
            slot=slot,
            fact_phase=phase,
            fact_operation=fact_operation,
            value=(value or None),
            # 保留期**在写入时按当时的已发布策略盖章**。不盖的话，
            # 列默认值 365 会把策略默认 3650 永远压住（设置里的 3650
            # 曾经完全不生效），而调小上限又依赖读侧 min() 才能救命。
            retention_days=self.write_retention_days(),
        )
        self._session.add(row)
        await self._session.flush()
        return row.id

    async def already_proposed(self, *, turn_id: str, slot: str) -> bool:
        """这一槽位是否已有同 (turn_id, slot) 的记忆。

        给**邻居域**用的公开问询接口：媒体沉降要知道"这条证据沉降过没有"，
        但它不该自己查 `memories` 表（ADR-0001：跨域读投影可以，改别人的表
        不行）。让记忆域自己回答，所有权才留在本域。

        这是槽位存在性查询，不区分偏好的值或事实阶段。当前调用者只用于
        固定的媒体沉降槽位；多值偏好的重试必须走 propose() 的完整键。
        """
        found = (
            await self._session.execute(
                select(MemoryRow.id)
                .where(MemoryRow.turn_id == turn_id, MemoryRow.slot == slot)
                .limit(1)
            )
        ).first()
        return found is not None

    async def record_episode(
        self,
        *,
        subject_id: str,
        window_id: str,
        summary: str,
        source_event_ids: list[str],
        source_message_id: str | None = None,
        previous_message_id: str | None = None,
        origin: Origin = Origin.user_statement,
        visibility: Visibility = Visibility.subject_private,
        occurred_at: datetime | None = None,
        source_visibility: str | None = None,
        turn_id: str | None = None,
        idempotent: bool = True,
    ) -> str:
        """写一条情节记忆。必须有来源事件。"""
        if not source_event_ids:
            raise ValueError("Episode 必须有 source_event_ids（经历有来源）")
        if idempotent and turn_id:
            # worker 至少一次处理：同一轮重试时直接返回既有情节，
            # 不重复写、也不抛异常（注意：靠数据库唯一约束兜底，
            # 但要先把"已存在"翻译成正常返回）。
            existing = (
                await self._session.execute(
                    select(MemoryEpisode).where(MemoryEpisode.turn_id == turn_id)
                )
            ).scalar_one_or_none()
            if existing is not None:
                return existing.id
        row = MemoryEpisode(
            id=new_id("ep"),
            subject_id=subject_id,
            window_id=window_id,
            summary=bounded_excerpt(summary.strip(), 4000),
            origin=origin.value,
            visibility=visibility.value,
            source_event_ids=list(source_event_ids),
            source_message_id=source_message_id,
            previous_message_id=previous_message_id,
            occurred_at=occurred_at or utcnow(),
            consent_revision=0,
            source_visibility=source_visibility or visibility.value,
            turn_id=turn_id,
        )
        self._session.add(row)
        await self._session.flush()
        return row.id

    # ---------------------------------------------------------- 检索

    async def recall(
        self,
        *,
        subject_id: str,
        query: str,
        visibility_allow: set[Visibility],
        limit: int = 8,
        now: datetime | None = None,
        trace_window_id: str | None = None,
        source_filter: Callable[[MemoryRow | MemoryEpisode], bool] | None = None,
        include_history: bool = False,
        audience: MemoryAudience | None = None,
        fact_slot: str | None = None,
        record_log: bool = True,
        include_merged_subjects: bool = True,
    ) -> RecallResult:
        """Retrieve visible evidence, optionally without updating the vector cache or log."""
        with scope(call_id=new_ref(), owner_only=True), nullcontext() if record_log else self._session.no_autoflush:
            result = await recall_engine.recall(
                self, subject_id=subject_id, query=query, visibility_allow=visibility_allow,
                limit=limit, now=now, trace_window_id=trace_window_id, source_filter=source_filter,
                include_history=include_history, audience=audience, fact_slot=fact_slot,
                record_log=record_log, include_merged_subjects=include_merged_subjects,
            )
            record("memory", "recall", "succeeded", stage="retrieve" if record_log else "preview",
                   code="" if result.hits else "no_hits", count=len(result.hits))
            return result

    async def _slot_facts(
        self,
        slot: str,
        *,
        subjects: set[str],
        allowed: set[str],
        now: datetime,
        audience: MemoryAudience | None,
        source_filter: Callable[[MemoryRow | MemoryEpisode], bool] | None,
        past: bool,
    ) -> list[MemoryRow]:
        """Find sourced facts without letting current and closed intervals compete."""
        if audience is not None and not audience.allows_long_term_memory():
            return []
        scoped = select(MemoryRow).where(
            MemoryRow.subject_id.in_(subjects),
            MemoryRow.kind == "assertion",
            MemoryRow.visibility.in_(allowed),
            recall_engine.audience_predicate(MemoryRow, audience),
        )
        if audience is not None and self.policy.records_on_request:
            scoped = scoped.where(or_(
                MemoryRow.source_message_id.is_(None), MemoryRow.source_window_id == audience.window_id,
            ))

        if past and audience is not None:
            # A cross-device grant for current facts does not expose old messages.
            scoped = scoped.where(or_(
                MemoryRow.source_window_id.is_(None), MemoryRow.source_window_id == audience.window_id,
            ))
        # Older corrections did not copy the slot. Follow reciprocal correction
        # links within the same subject and audience, including multiple edits.
        links = scoped.with_only_columns(MemoryRow.id, MemoryRow.subject_id, MemoryRow.superseded_by)
        lineage = links.where(MemoryRow.slot == slot).cte("fact_lineage", recursive=True)
        lineage = lineage.union(
            links.join(
                lineage,
                (MemoryRow.id == lineage.c.superseded_by)
                & (MemoryRow.subject_id == lineage.c.subject_id)
                & (MemoryRow.supersedes == lineage.c.id),
            ).where(MemoryRow.slot.is_(None))
        )
        candidates = await self._session.scalars(
            scoped.where(
                MemoryRow.id.in_(select(lineage.c.id)),
                MemoryRow.retracted.is_(False),
                MemoryRow.archived_at.is_(None),
                MemoryRow.source_event_ids[0].as_string().is_not(None),
                active_source(MemoryRow),
                or_(MemoryRow.valid_from.is_(None), MemoryRow.valid_from <= now),
                MemoryRow.valid_until <= now if past else or_(
                    MemoryRow.valid_until.is_(None), MemoryRow.valid_until > now,
                ),
                self._retained_memory(now),
            ).order_by(
                MemoryRow.origin == Origin.model_inference.value,
                *([MemoryRow.valid_until.desc()] if past else []),
                func.coalesce(MemoryRow.valid_from, MemoryRow.created_at).desc(),
                MemoryRow.created_at.desc(),
                MemoryRow.id.asc(),
            ).limit(_CURRENT_FACT_CANDIDATE_LIMIT)
        )
        deleted = self._session.deleted
        eligible = [
            row for row in candidates
            if recall_engine.visible_to_audience(row, audience, subjects=subjects, allowed=allowed, deleted=deleted)
            and (source_filter is None or source_filter(row))
        ]
        if past or slot in {"has_pet", "ongoing_project"}:
            return eligible
        if not eligible or not eligible[0].source_message_id:
            return eligible[:1]
        distinct = {
            (row.value or row.text).strip(): row for row in eligible if row.source_message_id
        }
        return list(distinct.values())

    async def recall_plans(
        self, query: str, *, actor_id: str, subject_id: str, window_id: str, limit: int,
    ) -> list[MemoryHit]:
        if self.policy.records_on_request:
            from ling.domains.memory.gist_plans import requested_plans

            return await requested_plans(
                self._session, query, actor_id=actor_id, subject=subject_id, window=window_id,
                limit=min(limit, self.policy.max_injected_memories), retention_days=self.policy.max_retention_days,
            )
        if not re.search(r"计划|打算|答应|承诺|约定|待办|到期|做完|要做|完成|\\b(?:plan|promise)\\b", query, re.I):
            return []
        terms = sorted(_topic_tokens(query), key=lambda term: (-len(term), term))[:_KEYWORD_QUERY_TERMS]
        if not terms:
            return []
        conditions = [CommitmentRow.text.icontains(term, autoescape=True) for term in terms]
        relevance: ColumnElement[int] = literal(0)
        for condition in conditions:
            relevance += case((condition, 1), else_=0)
        now = utcnow()
        rows = await self._session.scalars(select(CommitmentRow).where(
            CommitmentRow.actor_id == actor_id,
            CommitmentRow.subject_id == subject_id,
            CommitmentRow.window_id == window_id,
            commitment_source_available(),
            or_(*conditions),
        ).order_by(relevance.desc(), CommitmentRow.created_at.desc(), CommitmentRow.id).limit(limit))
        return [
            MemoryHit(
                memory_id=row.id, kind="plan", origin=Origin.external_observation,
                text=f"{row.text}（{COMMITMENT_MEMORY_STATUS[commitment_memory_state(row, now)]}，"
                     f"期限 {commitment_due_local(row).isoformat(timespec='minutes')}）",
                visibility=Visibility.window_private, confidence=1.0, score=0.0, valid_until=None,
                source_event_ids=[*row.source_event_ids, f"commitment:{row.id}"],
                source_window_id=row.window_id,
            )
            for row in rows
        ]

    async def _finish_recall(
        self, result: RecallResult, query: str, trace_window_id: str | None,
    ) -> RecallResult:
        if trace_window_id:
            self._session.add(
                MemoryRetrievalLog(
                    id=new_id("mlog"),
                    window_id=trace_window_id,
                    query=query[:500],
                    hit_ids=[h.memory_id for h in result.hits],
                    filtered_out=result.filtered_out,
                    strategy=result.strategy,
                )
            )
            await self._session.flush()
        return result

    async def read_source(
        self, hit: MemoryHit, *, audience: MemoryAudience, context_sources: set[str] | None = None,
    ) -> list[dict[str, str | bool]]:
        """Look up the retained original for a hit already shown this turn."""
        from ling.domains.memory.purge import open_purge_subjects

        # A source token may outlive the policy that issued it. Protected reads
        # go through the explicit, single-message verification path instead.
        if self.policy.records_on_request or self.policy.max_injected_memories <= 0:
            return []
        if not hit.turn_id or (not audience.is_group and hit.source_window_id != audience.window_id):
            return []
        window = await self._session.get(Window, audience.window_id)
        if window is None or window.visibility != audience.window_visibility:
            return []
        if not audience.is_group and window.subject_id != audience.subject_id:
            return []
        audience = await audience.freeze(
            self._session, subject_id=audience.subject_id,
            window_id=window.id, window_visibility=window.visibility,
            whole_group_source_ids=audience.whole_group_source_ids,
        )
        if audience.is_group and hit.source_window_id != window.id:
            if not hit.source_window_id or hit.source_window_id not in getattr(audience, "group_windows", ()):
                return []
            original = await self._session.get(Window, hit.source_window_id)
            if original is None or original.archived or original.visibility != "group_scope":
                return []
            window = original
        if not audience.allows_long_term_memory() or await open_purge_subjects(
            self._session, subject_ids=[audience.subject_id]
        ):
            return []

        now = utcnow()
        assertion: MemoryRow | None = None
        if hit.kind == "episode":
            episode = await self._session.get(MemoryEpisode, hit.memory_id)
            if (
                episode is None or episode.subject_id != audience.subject_id
                or episode.turn_id != hit.turn_id or episode.window_id != window.id
                or episode.archived_at is not None or self._episode_retention_expired(episode, now)
                or not audience.episode_visible(episode)
                or f"turn:{hit.turn_id}" not in (episode.source_event_ids or [])
            ):
                return []
        else:
            assertion = await self._session.get(MemoryRow, hit.memory_id)
            if (
                assertion is None or assertion.subject_id != audience.subject_id
                or assertion.turn_id != hit.turn_id or assertion.source_window_id != window.id
                or assertion.retracted or assertion.archived_at is not None
                or self._retention_expired(assertion, now) or not audience.memory_row_visible(assertion)
                or (
                    assertion.origin != Origin.user_statement.value
                    and assertion.slot != ACTOR_IMPRESSION_SLOT
                )
                or f"turn:{hit.turn_id}" not in (assertion.source_event_ids or [])
            ):
                return []

        turn = await self._session.get(Turn, hit.turn_id)
        if turn is None or turn.window_id != window.id or turn.state != TurnState.completed.value:
            return []
        actor_source = completed_actor_message(group_sources=audience.whole_group_source_ids)
        speakers = [Message.role == "user"]
        if hit.kind == "impression" and assertion is not None:
            speakers = [and_(Message.id == assertion.value, actor_source)]
        elif hit.kind == "episode":
            if not audience.is_group:
                from ling.domains.memory.experience import actor_delivered

                actor_source = actor_source & actor_delivered(window)
            speakers.append(actor_source)
        stmt = select(Message).where(
            Message.window_id == window.id,
            Message.turn_id == turn.id,
            Message.state == TurnState.completed.value,
            Message.retracted_at.is_(None),
            Message.memory_hidden_at.is_(None),
            Message.recalled_at.is_(None),
            Message.text != "",
            or_(*speakers),
        )
        if audience.is_group:
            stmt = stmt.where(
                Message.id.in_(audience.whole_group_source_ids),
                or_(Message.role == "actor", Message.sender_subject_id == audience.subject_id),
            )
        rows = (await self._session.scalars(stmt.order_by(Message.sequence).limit(2))).all()
        if context_sources is not None:
            source_kind = "shared" if audience.is_group else "message"
            for row in rows:
                context_sources.add(f"{source_kind}:{row.id}")
                context_sources.update(row.context_sources or ())
        return [
            {
                "speaker": "用户" if row.role == "user" else "Ling",
                "text": row.text[:240],
                "truncated": len(row.text) > 240,
            }
            for row in rows
        ]

    # ---------------------------------------------------------- 纠正与遗忘

    async def retract(
        self, memory_id: str, *, reason: str, superseded_by: str | None = None,
        subject_id: str | None = None,
    ) -> bool:
        """撤回一条记忆。立即失效（检索会跳过），保留证据链。"""
        if subject_id is None:
            row = await self._session.get(MemoryRow, memory_id, with_for_update=True, populate_existing=True)
        else:
            await self._session.execute(select(Subject.id).where(Subject.id == subject_id).with_for_update())
            row = await self._session.scalar(select(MemoryRow).where(
                MemoryRow.id == memory_id, MemoryRow.subject_id == subject_id,
                or_(MemoryRow.import_key.is_(None), active_source(MemoryRow)),
            ).with_for_update().execution_options(populate_existing=True))
        if row is None:
            return False
        if row.archived_at and row.superseded_by:
            await dissolve_compactions(self._session, subject_id=row.subject_id, changed=[row.id])
        row.retracted = True
        row.retract_reason = reason[:500]
        row.superseded_by = superseded_by
        row.retracted_at = utcnow()
        if row.import_key:
            from ling.domains.memory.archive_gists import invalidate

            await invalidate(self._session, [row.id])
        await self._session.flush()
        return True

    async def supersede(
        self, old_id: str, new_text: str, *, reason: str, subject_id: str | None = None,
        correction_message_id: str | None = None,
    ) -> str | None:
        """用户纠正：旧记忆失效，新记忆建立 supersede 链。"""
        from ling.domains.memory.astrbot_import import lock_archive_account
        from ling.domains.memory.core import CoreMemoryService
        from ling.domains.memory.graph import project_correction

        anchor = (await self._session.execute(select(
            MemoryRow.subject_id, MemoryRow.import_key, MemoryRow.import_source,
        ).where(MemoryRow.id == old_id))).one_or_none()
        if anchor is None or (subject_id is not None and anchor.subject_id != subject_id):
            return None
        await self._session.execute(select(Subject.id).where(Subject.id == anchor.subject_id).with_for_update())
        if await has_open_purge(self._session, subject_id=anchor.subject_id):
            return None
        if anchor.import_key and anchor.import_source:
            await lock_archive_account(self._session, anchor.import_source["owner_qq"])
        old = await self._session.scalar(select(MemoryRow).where(
            MemoryRow.id == old_id, MemoryRow.subject_id == anchor.subject_id, active_source(MemoryRow),
        ).with_for_update().execution_options(populate_existing=True))
        if old is None or old.retracted or old.slot in {PROCEDURE_SOURCE_SLOT, ACTOR_IMPRESSION_SLOT}:
            return None
        new_id_value = new_id("mem")
        source_ids = _derivation_refs(old)
        origin_window, origin_message, account = old.source_window_id, old.source_message_id, old.source_account
        if correction_message_id:
            speaking = await self._session.scalar(select(Window).join(Message, Message.window_id == Window.id).where(
                Message.id == correction_message_id, Message.role == "user", Window.subject_id == old.subject_id,
                Message.recalled_at.is_(None), Message.retracted_at.is_(None), Message.memory_hidden_at.is_(None),
                Window.visibility == "subject_private", Window.archived.is_(False),
            ))
            if not speaking or (origin_window and origin_window != speaking.id):
                return None
            if not origin_window:
                # The full replacement was supplied here. Never assign an import,
                # a previous conversation or another binding to the correcting endpoint.
                if (old.import_key or account or old.turn_id or origin_message
                        or old.visibility != "subject_private" or old.source_visibility != "subject_private"
                        or any(ref.startswith(("message:", "turn:")) for ref in source_ids)):
                    return None
                origin_window, origin_message = speaking.id, correction_message_id
                if speaking.channel == "onebot" and speaking.trusted_instance_key:
                    prefix, _, peer = speaking.platform_reference.partition(":private:")
                    if prefix and peer:
                        account = f"{prefix}:{peer}"
            source_ids.append(f"message:{correction_message_id}")
        new_row = MemoryRow(
            id=new_id_value,
            subject_id=old.subject_id,
            kind=old.kind,
            text=new_text.strip(),
            origin=Origin.user_statement.value,
            visibility=old.visibility,
            confidence=min(1.0, float(old.confidence) + 0.1),
            source_event_ids=source_ids,
            source_window_id=origin_window,
            source_account=account,
            source_message_id=origin_message,
            source_visibility=old.source_visibility,
            import_source=old.import_source,
            import_key=old.import_key,
            import_batch=old.import_batch,
            import_proof=old.import_proof,
            slot=old.slot,
            # A read pin's value locates its consent-gated original attachment;
            # correcting its wording must not turn off that source check.
            value=old.value if old.slot == "pinned_message" else None,
            fact_phase=old.fact_phase,
            fact_operation="correct",
            valid_from=old.valid_from if old.fact_phase == "historical" else utcnow(),
            valid_until=old.valid_until,
            consent_revision=int(old.consent_revision or 0) + 1,
            retracted=False,
            supersedes=old.id,
            # 纠正不重置保留期：沿用旧行的有效期口径（再受当前策略上限压）。
            # 不写这一行的话会落回列默认 365，纠正一次就把长期记忆的
            # 保留期悄悄砍短——那是没人要求过的副作用。
            retention_days=self.effective_retention_days(old),
        )
        self._session.add(new_row)
        if old.import_key:
            from ling.domains.memory import archive_gists
            from ling.infra.models import MemoryGistBatch

            new_row.created_at = old.created_at
            window_id = await self._session.scalar(select(MemoryGistBatch.window_id).where(
                MemoryGistBatch.subject_id == old.subject_id, MemoryGistBatch.kind == "archive",
                MemoryGistBatch.import_ids.contains([old.id]),
                MemoryGistBatch.basis["replaced_by"].astext.is_(None),
                MemoryGistBatch.basis["archive_reproof"].astext.is_(None),
            ).limit(1)) or (old.import_source or {}).get("target_window")
            if window_id:
                new_row.import_source = {**(old.import_source or {}), "target_window": window_id}
            if window_id and self.policy.can_consolidate:
                dest = archive_gists.choose(
                    await archive_gists.destinations(self._session, old.subject_id), window_id,
                )
                if dest:
                    await archive_gists.queue_import(
                        self._session, old.subject_id, window_id, dest.stamp, [new_id_value],
                    )
        await self.retract(old.id, reason=reason, superseded_by=new_id_value)
        # A correction from chat and one from the library must reach the same
        # projections before the subject lock is released.
        await project_correction(
            self._session, subject_id=old.subject_id, old_id=old.id, new_id=new_id_value,
        )
        await CoreMemoryService(self._session, policy=self.policy).follow_correction(
            old.subject_id, old.id, new_id_value,
        )
        return new_id_value

    async def _preference_neighbors(
        self, *, subject_id: str, source_window_id: str | None, source_visibility: str,
        visibility: str, source_message_id: str, previous_message_id: str | None,
        operation: str, value: str | None, effective_at: datetime,
    ) -> tuple[list[MemoryRow], MemoryRow | None]:
        """Replace at most one evidenced earlier preference, never its siblings."""
        source_scope = select(MemoryRow).where(
            MemoryRow.subject_id == subject_id, MemoryRow.slot == "likes",
            MemoryRow.kind == "assertion", MemoryRow.fact_phase == "current",
            MemoryRow.source_window_id == source_window_id,
            MemoryRow.source_visibility == source_visibility, MemoryRow.visibility == visibility,
        )
        active = source_scope.where(
            MemoryRow.retracted.is_(False), MemoryRow.archived_at.is_(None), active_source(MemoryRow),
            MemoryRow.superseded_by.is_(None),
        )
        previous: list[MemoryRow] = []
        if previous_message_id and operation in {"change", "correct"}:
            # Keep tombstones in the disambiguation set. Once one of two
            # preferences is corrected, a retry must not treat its sibling as
            # the only value the earlier message ever contained.
            prior = list(await self._session.scalars(source_scope.where(
                MemoryRow.source_message_id == previous_message_id,
            )))
            if len(prior) > 1:
                source_text = await self._preference_source_text(source_message_id, source_window_id)
                prior = [
                    old for old in prior
                    if _explicit_preference_target((old.value or "").strip(), source_text)
                ]
            if len(prior) == 1:
                matched = await self._session.scalar(active.where(MemoryRow.id == prior[0].id))
                if matched is not None:
                    previous = [matched]

        later = await self._session.scalars(
            active.join(MemoryEpisode, MemoryEpisode.source_message_id == MemoryRow.source_message_id)
            .where(
                MemoryEpisode.previous_message_id == source_message_id,
                MemoryEpisode.subject_id == subject_id, MemoryEpisode.window_id == source_window_id,
                MemoryRow.valid_from > effective_at, MemoryRow.fact_operation.in_(("change", "correct")),
            ).order_by(MemoryRow.valid_from, MemoryRow.id),
        )
        for candidate in later:
            # If extraction arrived out of order, the set of older siblings is
            # not yet known. Only an explicitly named old value can be closed.
            if (candidate.value or "").strip() == value or candidate.source_message_id is None:
                continue
            source_text = await self._preference_source_text(candidate.source_message_id, source_window_id)
            if _explicit_preference_target(value, source_text):
                return previous, candidate
        return previous, None

    async def _preference_source_text(self, message_id: str, window_id: str | None) -> str:
        return (await self._session.scalar(select(Message.text).where(
            Message.id == message_id, Message.window_id == window_id, Message.role == "user",
            Message.recalled_at.is_(None), Message.retracted_at.is_(None), Message.memory_hidden_at.is_(None),
        ))) or ""

    async def _fact_neighbors(
        self, *, subject_id: str, slot: str, effective_at: datetime,
        source_window_id: str | None, source_visibility: str, visibility: str,
    ) -> tuple[list[MemoryRow], MemoryRow | None]:
        """Find revisions in the same audience scope for an event-time update."""
        conditions = [
            MemoryRow.subject_id == subject_id,
            MemoryRow.slot == slot,
            MemoryRow.fact_phase == "current",
            MemoryRow.kind == "assertion",
            MemoryRow.archived_at.is_(None),
            MemoryRow.retracted.is_(False),
            MemoryRow.visibility == visibility,
            MemoryRow.source_visibility == source_visibility,
        ]
        same_window = _fact_requires_window(visibility, source_visibility)
        if not same_window and visibility == Visibility.actor_private:
            # 按写入时的授权判断能否跨窗修订，迟到的消息不能沿用事发时的授权。
            grant = (await self._session.execute(
                select(ConsentRule.granted, ConsentRule.valid_until).where(
                    ConsentRule.subject_id == subject_id, ConsentRule.scope == "memory.cross_device",
                ).with_for_update(read=True)
            )).one_or_none()
            same_window = grant is None or not grant.granted or (
                grant.valid_until is not None and grant.valid_until <= utcnow()
            )
        if same_window:
            # 记录和原件任一限窗就要核实同窗，缺失的两个位置不能相互作证。
            if not source_window_id or not source_window_id.strip():
                return [], None
            conditions.append(MemoryRow.source_window_id == source_window_id)
        start = func.coalesce(MemoryRow.valid_from, MemoryRow.created_at)
        previous = list(await self._session.scalars(
            select(MemoryRow).where(
                *conditions, start <= effective_at,
                or_(MemoryRow.valid_until.is_(None), MemoryRow.valid_until > effective_at),
            ).order_by(start.desc(), MemoryRow.id)
        ))
        following = await self._session.scalar(
            select(MemoryRow).where(*conditions, start > effective_at)
            .order_by(start, MemoryRow.id).limit(1)
        )
        return previous, following

    @staticmethod
    def importance(
        row: MemoryRow, *, now: datetime, half_life_days: float | None = None
    ) -> float:
        """一条记忆的"重要性"（决定衰减快慢）。

        参照实现的口径：**高置信、高访问频率、近期**的默认更不容易衰减。
        用对数压缩访问次数——注入 100 次不该比 10 次抗衰减 10 倍，
        否则早期偶然被召回的记忆会永久免疫衰减。
        """
        created = row.created_at
        if created is not None and created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        recency = _recency_factor(created, now, half_life_days)
        access = int(getattr(row, "access_count", 0) or 0)
        return round(
            float(row.confidence) * (1.0 + math.log1p(access)) * recency, 6
        )

    async def compact_low_value(
        self,
        *,
        now: datetime | None = None,
        min_age_days: int = 60,
        importance_floor: float = 0.25,
        min_group: int = 3,
        subject_id: str | None = None,
    ) -> dict[str, int]:
        """压缩级联：把同槽位的多条低价值记忆并成一条高层摘要。

        参照实现："将即将衰退的一组记忆压缩为更高层摘要"，且
        "低价值、长期未访问的记忆可在睡眠维护中压缩或归档"。

        规则（全部确定性，不调模型）：
        - 只处理**有 value** 的行（没有值就无法可靠合并，不猜）
        - 年龄 ≥ ``min_age_days``、重要性 < ``importance_floor``
        - 同 slot 达到 ``min_group`` 条才合并（少于这个数并了反而丢信息）
        - 合并后原行**归档**并指向摘要（保留 superseded 链，不物理删除）

        ``subject_id`` 给定时只整理该主体（睡眠期整理按人做，见
        `domains/memory/consolidate.py`）；``None`` = 全部（每日归档的既有
        行为，保持不变）。

        返回 {"groups": 合并组数, "archived": 归档行数}。
        """
        now = now or datetime.now(UTC)
        cutoff = now - timedelta(days=min_age_days)
        rows = list(
            (
                await self._session.execute(
                    # Leave edits in progress for the next maintenance run.
                    select(MemoryRow).where(
                        # 睡眠期整理是**按人**的：一次只动一个主体的记忆。
                        # 分组键里本来就有 subject_id（不会跨主体合并），
                        # 但那是"不混在一组"，不是"只处理这一个"——
                        # 不加这个条件，给 A 整理的一晚会把 B 的记忆也归档。
                        *(
                            [MemoryRow.subject_id == subject_id]
                            if subject_id is not None
                            else []
                        ),
                        MemoryRow.archived_at.is_(None),
                        MemoryRow.retracted.is_(False),
                        MemoryRow.source_message_id.is_(None),
                        ~select(CoreMemoryRow.id).where(
                            CoreMemoryRow.source_memory_id == MemoryRow.id,
                            CoreMemoryRow.active.is_(True),
                        ).exists(),
                        # Imported facts and material IDs require their own live
                        # source checks, which a merged text cannot reproduce.
                        MemoryRow.kind == "assertion",
                        MemoryRow.import_key.is_(None),
                        MemoryRow.slot.not_in((SEDIMENT_SLOT, ACTOR_IMPRESSION_SLOT, "pinned_message")),
                        self._retained_memory(now),
                        MemoryRow.value.is_not(None),
                        MemoryRow.slot.is_not(None),
                        MemoryRow.created_at < cutoff,
                        # A single undated summary cannot represent individual
                        # expiry times or future/historical assertions.
                        MemoryRow.fact_phase == "current",
                        MemoryRow.valid_until.is_(None),
                        or_(MemoryRow.valid_from.is_(None), MemoryRow.valid_from <= now),
                    ).with_for_update(skip_locked=True).execution_options(populate_existing=True)
                )
            ).scalars()
        )
        # 分组键必须包含**全部受众边界**：主体、可见范围、来源窗口。
        #
        # 这不是"记得更准"，是隐私边界：
        # - 只按 slot 分组 → Alice 一条 + Bob 两条会合成 Alice 的摘要，
        #   Bob 的偏好出现在 Alice 的记忆列表里（实测复现）
        # - 只按 (slot, origin) 分组 → 群里可见的和私聊可见的会被并到一起，
        #   等于把私聊内容带进群受众
        # - 不同来源窗口同理：跨窗口的内容不该在压缩时被"洗"成一个来源
        #
        # origin 也必须在键里：混来源合并会伪造证据等级
        # （把"外部观察"并成"用户亲口说"，等于给推断盖上用户的章）。
        by_slot: dict[tuple, list[MemoryRow]] = {}
        for row in rows:
            if is_single_value(row.slot):
                continue
            if (
                self.importance(
                    row, now=now, half_life_days=self._policy.recency_half_life_days
                )
                < importance_floor
            ):
                key = (
                    row.subject_id,
                    row.slot,
                    row.origin,
                    row.visibility,
                    row.source_window_id,
                    row.source_visibility,
                    row.source_account,
                )
                by_slot.setdefault(key, []).append(row)

        groups = 0
        archived = 0
        for group in by_slot.values():
            if len(group) < min_group:
                continue
            slot = group[0].slot
            values: list[str] = []
            for row in group:
                v = (row.value or "").strip()
                if v and v not in values:
                    values.append(v)
            if len(values) < 2:
                # 全是同一个值 → 是重复而不是"一组事实"，交给归档处理
                continue
            # Keep the original retention clock, even if the user later
            # lowers the policy cap. Do not combine the age of one fact and
            # the shorter deadline of another into a premature expiry.
            oldest = min(group, key=lambda r: (r.created_at, self.effective_retention_days(r)))
            days = min(self.effective_retention_days(r) for r in group)
            if self.effective_retention_days(oldest) != days:
                continue
            summary_text = _summary_text(str(slot or ""), values)
            merged_source_event_ids = list(
                dict.fromkeys(eid for r in group for eid in _derivation_refs(r))
            )
            summary = MemoryRow(
                id=new_id("mem"),
                subject_id=group[0].subject_id,
                kind="assertion",
                text=summary_text,
                # 沿用组内真实来源，不抬高也不降低证据等级
                origin=group[0].origin,
                visibility=group[0].visibility,
                source_account=group[0].source_account,
                confidence=min(float(r.confidence) for r in group),
                source_event_ids=merged_source_event_ids,
                source_window_id=group[0].source_window_id,
                source_visibility=group[0].source_visibility,
                slot=slot,
                value=None,
                created_at=oldest.created_at,
                retention_days=days,
                turn_id=None,
            )
            self._session.add(summary)
            await self._session.flush()
            for row in group:
                row.archived_at = now
                row.archive_reason = f"{COMPACTION_PREFIX}{summary.id}"
                row.superseded_by = summary.id
                archived += 1
            groups += 1
        await self._session.flush()
        return {"groups": groups, "archived": archived}

    def _retention_expired(self, row: MemoryRow, now: datetime) -> bool:
        """保留期是否已过（``created_at + min(行值, 策略上限) <= now``）。

        这是"内容保存上限"的判定。它与 ``valid_until`` 是两件事：
        - valid_until：这条事实**现在还算不算数**
        - retention_days：这条记录**最多存多久**
        两者任一到期都不该进入当轮模型输入。

        取 min 而不是"行值优先"：策略是**用户手改的硬上限**，调小必须立刻
        把旧行挡在门外；否则"我把保留期改成 30 天"只对新记忆生效，
        就是又一次对用户说假话。行值仍然可以**更短**（显式的更严请求）。
        """
        created = row.created_at
        if created is None:
            return False
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        days = self.effective_retention_days(row)
        return created + timedelta(days=days) <= now

    def _retained_memory(self, now: datetime) -> ColumnElement[bool]:
        return retained_assertion(self.write_retention_days(), now)

    def _episode_retention_expired(self, episode: MemoryEpisode, now: datetime) -> bool:
        """情节的召回保留期（按 ``occurred_at`` 起算，上限取策略值）。"""
        occurred = getattr(episode, "occurred_at", None)
        if occurred is None:
            return False
        if occurred.tzinfo is None:
            occurred = occurred.replace(tzinfo=UTC)
        return occurred + timedelta(days=self.write_retention_days()) <= now

    async def archive_expired(self, *, now: datetime | None = None, limit: int = 500) -> int:
        """把保留期已到的记忆与情节归档（不物理删除）。

        判定：``created_at + min(行值, 策略上限) <= now``。
        ``valid_until`` 到期只是"不再作事实使用"（recall 已过滤），
        与"保留期到期"是两件事——前者仍可能被审计，后者进入归档。

        返回归档条数。
        """

        now = now or datetime.now(UTC)
        # Taking the subject lock also serializes release of a summary's members
        # with edits to one of those members. Retain archival of orphaned records.
        owner = select(Subject.id).where(Subject.id == MemoryRow.subject_id)
        rows = list(await self._session.scalars(
            select(MemoryRow).where(
                MemoryRow.archived_at.is_(None),
                MemoryRow.retracted.is_(False),
                ~self._retained_memory(now),
                or_(~owner.exists(), owner.with_for_update(skip_locked=True).exists()),
            ).limit(limit).with_for_update(skip_locked=True).execution_options(populate_existing=True)
        ))
        for row in rows:
            row.archived_at = now
            row.archive_reason = self._archive_reason(row, self.effective_retention_days(row))
        await self._session.flush()
        # Only the oldest member's deadline led to this archive. Original rows
        # must pass their own retention and source checks before becoming visible.
        await restore_members(
            self._session,
            [row for row in rows if row.slot and row.value is None and not row.superseded_by],
            self._retained_memory(now), active_source(MemoryRow),
            MemoryRow.kind == "assertion", MemoryRow.fact_phase == "current",
            MemoryRow.import_key.is_(None), MemoryRow.source_message_id.is_(None),
            or_(MemoryRow.valid_from.is_(None), MemoryRow.valid_from <= now),
            or_(MemoryRow.valid_until.is_(None), MemoryRow.valid_until > now),
        )
        return len(rows)

    def _archive_reason(self, row: MemoryRow, days: int) -> str:
        """归档理由里写清"是行内的到期，还是被策略上限压下来的到期"。"""
        row_days = getattr(row, "retention_days", None)
        if row_days is not None and int(row_days) != days:
            return f"retention_days={days} 到期（行内 {int(row_days)}，策略上限 {days}）"
        return f"retention_days={days} 到期"

    async def archive_episodes(self, *, older_than_days: int = EPISODE_ARCHIVE_DAYS, now: datetime | None = None) -> int:
        """归档很久之前且**没有未撤回断言引用**的情节。

        情节本身也有价值（承接"上次那个事"），所以阈值比断言宽。
        """
        now = now or datetime.now(UTC)
        cutoff = now - timedelta(days=max(1, older_than_days))
        rows = list(
            (
                await self._session.execute(
                    select(MemoryEpisode).where(
                        MemoryEpisode.archived_at.is_(None),
                        MemoryEpisode.occurred_at < cutoff,
                    )
                )
            ).scalars()
        )
        if not rows:
            return 0

        # 真正兑现注释里的"没有未撤回断言引用"：
        # 被仍在使用的断言引用的情节不能归档，否则"上次那件事"的证据链就断了。
        # （之前注释这么写但代码没做——文档与实现不符。）
        referenced = set(
            (
                await self._session.execute(
                    select(MemoryRow.turn_id).where(
                        MemoryRow.turn_id.is_not(None),
                        MemoryRow.archived_at.is_(None),
                        MemoryRow.retracted.is_(False),
                    )
                )
            ).scalars()
        )
        archived = 0
        for row in rows:
            if row.turn_id and row.turn_id in referenced:
                continue
            row.archived_at = now
            archived += 1
        await self._session.flush()
        return archived

    # ---------------------------------------------------------- 语义路（可选）

    async def _vector_scores_for(
        self, query: str, rows: list, *, text_of=None, cache_only: bool = False  # noqa: ANN001
    ) -> dict[str, float]:
        """通用向量打分：``text_of`` 允许情节用 summary 而非 text。"""
        from ling.ports.embedding import EmbeddingError

        if not rows:
            return {}
        get_text = text_of or (lambda r: r.text)
        try:
            if not cache_only:
                await self._ensure_embeddings_for(rows, text_of=get_text)
            vectors = await self._load_vectors(rows)
            if not vectors:
                return {}
            if self._release_for_inference:
                await self._release_for_inference()
            query_vec = (await self._embedder.embed([query]))[0]  # type: ignore[union-attr]
        except EmbeddingError:
            record("memory", "embed", "degraded", stage="retrieve", code="vector_unavailable", owner_only=True)
            return {}
        except Exception:  # noqa: BLE001
            record("memory", "embed", "degraded", stage="retrieve", code="vector_error", owner_only=True)
            return {}
        return {
            row.id: _cosine(query_vec, vectors[row.id])
            for row in rows
            if row.id in vectors
        }

    async def _ensure_embeddings_for(self, rows: list, *, text_of=None) -> None:  # noqa: ANN001
        """补齐缺失向量（不返回，便于行/情节共用）。"""
        from sqlalchemy import select as sa_select

        from ling.infra.models import MemoryEmbeddingRow
        from ling.ports.embedding import EmbeddingError

        get_text = text_of or (lambda r: r.text)
        model_id = getattr(self._embedder, "model_id", "")
        ids = [r.id for r in rows]
        existing = set(
            (
                await self._session.execute(
                    sa_select(MemoryEmbeddingRow.memory_id).where(
                        MemoryEmbeddingRow.memory_id.in_(ids),
                        MemoryEmbeddingRow.model_id == model_id,
                    )
                )
            ).scalars()
        )
        missing = [r for r in rows if r.id not in existing and get_text(r).strip()]
        if not missing:
            return
        # **必须有上限**：这里的每次调用都是一次外部 HTTP，
        # 而它发生在召回路径上（用户正在等回复）。
        # 超出部分交给后台 embedding.backfill。
        if len(missing) > MAX_LAZY_EMBEDS:
            logger.info(
                "向量缺口 %d 条，本次只同步补 %d 条，其余留给 backfill",
                len(missing),
                MAX_LAZY_EMBEDS,
            )
            missing = missing[:MAX_LAZY_EMBEDS]
        eligible = await current_embedding_ids(self._session, missing)
        missing = [row for row in missing if row.id in eligible]
        if not missing:
            return
        if self._release_for_inference:
            await self._release_for_inference()
        try:
            embedded = await self._embedder.embed([get_text(r) for r in missing])  # type: ignore[union-attr]
        except EmbeddingError:
            record("memory", "embed", "degraded", stage="fill", code="vector_unavailable", owner_only=True)
            return
        await store_embeddings(self._session, model_id=model_id, rows=missing, vectors=embedded)

    async def _load_vectors(self, rows: list) -> dict[str, list[float]]:
        from sqlalchemy import select as sa_select

        from ling.infra.models import MemoryEmbeddingRow

        model_id = getattr(self._embedder, "model_id", "")
        return {
            row.memory_id: list(row.vector)
            for row in (
                await self._session.execute(
                    sa_select(MemoryEmbeddingRow).where(
                        MemoryEmbeddingRow.memory_id.in_([r.id for r in rows]),
                        MemoryEmbeddingRow.model_id == model_id,
                    )
                )
            ).scalars()
        }

    async def _rerank_hits(self, query: str, hits: list) -> list:
        """对**最终候选（含情节）**统一精排，并用精排分数替换 RRF 分。

        重排分数是"与本次查询的相关性"，比 RRF 的排名融合更直接，
        因此由它决定最终顺序与相关性下限。
        失败时原样返回（不让精排故障影响召回）。
        """
        from ling.ports.embedding import EmbeddingError

        top_n = min(len(hits), self._policy.rerank_top_n)
        head, tail = _rerank_batch(hits, top_n)
        if self._release_for_inference:
            await self._release_for_inference()
        try:
            pairs = await self._reranker.rerank(  # type: ignore[union-attr]
                query, [h.text for h in head], top_n=len(head)
            )
        except EmbeddingError:
            record("memory", "rerank", "degraded", stage="rank", code="rank_unavailable", owner_only=True)
            return hits
        except Exception:  # noqa: BLE001
            record("memory", "rerank", "degraded", stage="rank", code="rank_error", owner_only=True)
            return hits
        if not pairs:
            record("memory", "rerank", "degraded", stage="rank", code="no_scores", owner_only=True)
            return hits

        reordered: list = []
        scored_idx: set[int] = set()
        for idx, score in pairs:
            if 0 <= idx < len(head) and idx not in scored_idx and math.isfinite(float(score)):
                scored_idx.add(idx)
                # MemoryHit 是 frozen dataclass：用 replace 造带新分数的新对象
                reordered.append(
                    replace(head[idx], score=round(float(score), 6), raw_signals={
                        **(head[idx].raw_signals or {}), "rerank": float(score),
                    })
                )
        # **尾部接回**，不再整批丢弃：一条候选只要进过候选集，就不该仅因为
        # "排在 top_n 之外"而从返回值里消失（A6 的现场：断言 ≥ rerank_top_n 时
        # 情节一次都送不进重排器，于是也永远不在结果里）。
        # 分数尺度警告：精排分是 0~1 的相关性，未精排的尾部仍是 RRF 分
        # （约 0.016），两者不可比。`recall` 随后按分数排序并用
        # `relative_score_floor` 截断：精排给出有意义分数时，RRF 尺度的尾部
        # 会被下限挡掉（不会因数值更大而排到精排项前面）；
        # 重排器若只回了部分下标，没回的那几条也一并接回，避免静默丢失。
        unscored = [h for i, h in enumerate(head) if i not in scored_idx]
        return reordered + unscored + tail

    async def reinforce(self, memory_ids: list[str], *, now: datetime | None = None) -> int:
        """记录"这些记忆**真正进了提示词**"，累加强化分。

        只应由调用方在**预算截断之后**传入实际注入的 id。
        参照实现明确要求这一点：把"检索到但被截掉"也算进去，
        被强化的记忆会越来越优先，形成马太效应，长尾永远出不来。

        用单条 UPDATE 完成，避免逐条往返。
        """
        if not memory_ids:
            return 0
        from sqlalchemy import update as sa_update

        result = await self._session.execute(
            sa_update(MemoryRow)
            .where(MemoryRow.id.in_(memory_ids))
            .values(
                access_count=MemoryRow.access_count + 1,
                last_injected_at=now or datetime.now(UTC),
            )
        )
        await self._session.flush()
        return int(getattr(result, "rowcount", 0) or 0)

    async def mark_recalled(self, memory_ids: list[str], *, now: datetime | None = None) -> None:
        """记录"这些记忆刚被想起"，供后续判断"长期不用"。

        只在命中非空时写一次批量 UPDATE，不逐条写（避免召回路径变慢）。
        """
        if not memory_ids:
            return
        from sqlalchemy import update as sa_update

        await self._session.execute(
            sa_update(MemoryRow)
            .where(MemoryRow.id.in_(memory_ids))
            .values(last_recalled_at=now or datetime.now(UTC))
        )
        await self._session.flush()

    async def forget_subject(self, subject_id: str) -> int:
        """清除：撤回断言**并归档情节**（保留墓碑，不物理删除）。

        此前实现的缺口：原先只处理 MemoryRow，Episode 仍可被召回——
        用户说"清除我的记忆"，但情节里的话还能被检索出来。

        保留记录不删：supersede 链与 source_event_ids 引用 id，
        物理删除会断链；墓碑同时是对抗"备份恢复后复活"的一层。
        """
        now = utcnow()
        result = await self._session.execute(
            update(MemoryRow)
            .where(MemoryRow.subject_id == subject_id, MemoryRow.retracted.is_(False))
            .values(retracted=True, retract_reason="用户请求清除", retracted_at=now)
        )
        affected = int(getattr(result, "rowcount", 0) or 0)

        # 情节同样退出检索
        episodes = await self._session.execute(
            update(MemoryEpisode)
            .where(
                MemoryEpisode.subject_id == subject_id,
                MemoryEpisode.archived_at.is_(None),
            )
            .values(archived_at=now)
        )
        affected += int(getattr(episodes, "rowcount", 0) or 0)

        # 核心记忆也一并失效：它是"每轮常驻"的，不清掉的话
        # 用户说了"忘记我"之后，角色仍会每轮把它念出来——这是最直接的失信。
        core = await self._session.execute(
            update(CoreMemoryRow)
            .where(
                CoreMemoryRow.subject_id == subject_id,
                CoreMemoryRow.active.is_(True),
            )
            .values(active=False, updated_at=now)
        )
        affected += int(getattr(core, "rowcount", 0) or 0)

        # 意识条目也一并失效（派生投影必须随源失效，§4.2）
        from ling.infra.models import AwarenessItemRow

        awareness = await self._session.execute(
            update(AwarenessItemRow)
            .where(
                AwarenessItemRow.subject_id == subject_id,
                AwarenessItemRow.invalidated_at.is_(None),
            )
            .values(invalidated_at=now)
        )
        affected += int(getattr(awareness, "rowcount", 0) or 0)

        await self._session.flush()
        return affected

    @staticmethod
    def _list_conditions(subject_id: str, include: str) -> list:
        """列表读取的默认可见集。

        ``include`` 的语义是"在默认可见集上**追加**哪一类墓碑"，不是
        "只查哪一类"：

        - ``active``（API 默认）：未撤回且未归档
        - ``retracted``：未撤回 + 已撤回（仍排除已归档）
        - ``archived``：未归档 + 已归档（仍排除已撤回）
        - ``all``：不过滤（内部兼容旧调用方；API 需显式 ``?include=all``）

        同时撤回且归档的行只在 ``all`` 里出现。**这里只做可见性过滤，
        不删数据、不改写任何行**；``valid_until`` 过期也照常返回。
        """
        if include not in {"active", "retracted", "archived", "all"}:
            raise ValueError(f"未知 include: {include}")
        conditions: list = [
            MemoryRow.subject_id == subject_id,
            active_source(MemoryRow, scoped_subject_id=subject_id),
        ]
        if include in {"active", "archived"}:
            conditions.append(MemoryRow.retracted.is_(False))
        if include in {"active", "retracted"}:
            conditions.append(MemoryRow.archived_at.is_(None))
        return conditions

    async def list_memories(
        self, subject_id: str, *, limit: int = 50, include: str = "all"
    ) -> list[MemoryRow]:
        # 默认保持旧的"全部行"行为，避免影响 dashboard 等既有调用方；
        # HTTP 列表端点显式传 include="active"。
        # 次级键 memory_id：同一 created_at 多行时，没有它顺序由物理行序决定，
        # limit 截断会漏行/重复。memory_id 只是**稳定排序键，不表示新旧**
        # （new_id 是随机 token_hex，id 的大小与创建时间无关）；它保证排序
        # 确定且可复现。
        #
        # 清理进行中一律返回空：请求已接受但物理删除还没跑完时，行还在库里。
        # 这时照常列出，用户刚点完"删除"刷新还看得见——那正是"没生效"的样子。
        from ling.domains.memory.purge import has_open_purge

        if await has_open_purge(self._session, subject_id=subject_id):
            return []
        return list(
            (
                await self._session.execute(
                    select(MemoryRow)
                    .where(*self._list_conditions(subject_id, include))
                    .order_by(MemoryRow.created_at.desc(), MemoryRow.id.desc())
                    .limit(limit)
                )
            ).scalars()
        )

    async def count_memories(self, subject_id: str, *, include: str = "all") -> int:
        """与 ``list_memories`` 同一过滤口径的总数（供 total/has_more）。

        清理进行中返回 0，必须与 ``list_memories`` 一致：列表空而 `total` 非零，
        前端会显示"还有 N 条，往后翻"——而它们马上就要被删掉。
        """
        from ling.domains.memory.purge import has_open_purge

        if await has_open_purge(self._session, subject_id=subject_id):
            return 0
        total = await self._session.execute(
            select(func.count())
            .select_from(MemoryRow)
            .where(*self._list_conditions(subject_id, include))
        )
        return int(total.scalar_one())

    # 说明：这里原来有一个 `default_retention(days=365) -> datetime`。
    # 它**没有任何生产调用者**，唯一的测试也只测它自己返回的天数——
    # 于是"策略生效"被测成了绿灯，运行时却从不读策略（本任务修的就是这个）。
    # 现在保留期统一走 `write_retention_days()`（写入盖章）与
    # `effective_retention_days(row)`（读/归档裁决），不再保留一个
    # 只给测试看的入口。


__all__ = [
    "HISTORY_QUERY_MARKERS",
    "MemoryHit",
    "MemoryService",
    "RecallResult",
    "classify_usage",
    "wants_history",
    "render_evidence",
]
