"""Authorize a model's current-fact lookup in the active conversation."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory.entities import EntityService, query_names
from ling.domains.memory.experience import CURRENT_FACT_PREFIX, current_fact_evidence
from ling.domains.memory.extract import ALLOWED_SLOTS
from ling.domains.memory.recall_query import other_person_anchor, personal_fact_question
from ling.domains.memory.service import MemoryService, render_evidence
from ling.infra.db import session_scope
from ling.infra.models import Window
from ling.kernel.audience import AudienceSnapshot, visibility_set
from ling.ports.tool_ids import MEMORY_EXPERIENCE_RESULT_CHARS
from ling.settings.service import published_memory_policy


async def _fact_mismatch(
    session: AsyncSession, subject_id: str, text: str | None, mode: str, slot: str,
) -> bool:
    """Check explicit choices in the turn. The model may still resolve indirect questions."""
    if not text:
        return False
    question = personal_fact_question(text)
    if question:
        return question.slot != slot or question.past != (mode == "past")
    if other_person_anchor(text):
        return True
    entities = await EntityService(session).resolve(subject_id=subject_id, text=text)
    names = {name for e in entities if e.kind == "person" for name in query_names(e)}
    return other_person_anchor(text, known_people=names) is not None


async def recall_current_fact(
    args: dict[str, Any], *, audience: AudienceSnapshot, context_sources: set[str] | None = None,
    requested_text: str | None = None,
) -> str:
    slot = args.get("slot")
    if not isinstance(slot, str) or slot not in ALLOWED_SLOTS:
        raise ValueError("不支持的事实类型。")
    empty = "没有查到可用的当前记录。"
    if not audience.allows_long_term_memory():
        return empty
    async with session_scope() as session:
        window = await session.get(Window, audience.window_id)
        if window is None or window.archived or window.visibility != audience.window_visibility:
            return empty
        if not audience.is_group and window.subject_id != audience.subject_id:
            return empty
        current = await AudienceSnapshot.freeze(
            session, subject_id=audience.subject_id,
            window_id=window.id, window_visibility=window.visibility,
            whole_group_source_ids=audience.whole_group_source_ids,
        )
        policy = await published_memory_policy(session)
        if not current.allows_long_term_memory() or policy.max_injected_memories <= 0:
            return empty
        if await _fact_mismatch(session, audience.subject_id, requested_text, "current", slot):
            return empty
        result = await current_fact_evidence(
            session, memory=MemoryService(session, policy=policy), window=window, slot=slot,
            audience=audience, current=current, record_log=True,
        )
    if result.strategy == "fact_conflict":
        return "记录中有相互冲突的本人陈述，请询问哪一条现在有效。"
    if context_sources is not None:
        context_sources.update(
            f"shared:{ref.removeprefix('message:')}" if audience.is_group and ref.startswith("message:") else ref
            for hit in result.hits for ref in hit.source_event_ids
            if ref.startswith(("message:", "gist:", "gist_recent:", "archive:", "private_scope:", CURRENT_FACT_PREFIX))
        )
    return render_evidence(result.hits) or empty


async def recall_shared_arrangement(
    args: dict[str, Any], *, audience: AudienceSnapshot, context_sources: set[str] | None = None,
) -> str:
    """Search only the original messages eligible for this whole group reply."""
    from sqlalchemy.exc import SQLAlchemyError

    from ling.domains.memory.shared_events import recall_arrangements

    empty = "未找到本群可用的共同约定。"
    query = args.get("query")
    if not isinstance(query, str) or not query.strip() or len(query) > 160:
        raise ValueError("请提供要补查的约定或问题。")
    if not audience.is_group or not audience.allows_long_term_memory() or not audience.whole_group_source_ids:
        return empty
    try:
        async with session_scope() as session:
            window = await session.get(Window, audience.window_id)
            if window is None or window.archived or window.visibility != audience.window_visibility:
                return empty
            current = await AudienceSnapshot.freeze(
                session, subject_id=audience.subject_id,
                window_id=window.id, window_visibility=window.visibility,
                whole_group_source_ids=audience.whole_group_source_ids,
            )
            policy = await published_memory_policy(session)
            if (
                policy.shared_events != "enabled" or not current.allows_long_term_memory()
                or policy.max_injected_memories <= 0
            ):
                return empty
            hits = await recall_arrangements(
                session, window_id=window.id, query=query,
                whole_group_source_ids=current.whole_group_source_ids,
                retention_days=policy.max_retention_days, limit=1,
            )
    except SQLAlchemyError:
        return empty
    if context_sources is not None:
        context_sources.update(
            f"shared:{ref.removeprefix('message:')}"
            for hit in hits for ref in hit.source_event_ids if ref.startswith("message:")
        )
    return render_evidence(hits) or empty


async def recall_experience(
    args: dict[str, Any], *, audience: AudienceSnapshot, current_turn_id: str | None = None,
    context_sources: set[str] | None = None, allow_originals: bool = True, requested_text: str | None = None,
) -> str:
    """Keep originals local. Only a current fact can use an authorized private source."""
    from datetime import UTC, datetime, timedelta

    from ling.domains.memory.experience import (
        asks_for_earliest,
        render_experience,
        search_facts,
        search_originals,
        wording_request,
    )

    query = args.get("query", "")
    mode = args.get("mode", "originals")
    if not isinstance(query, str) or not query.strip() or len(query) > 160:
        raise ValueError("请输入要核对的话题。")
    if mode not in {"originals", "past", "current"}:
        raise ValueError("选择原话、过去的事实或当前事实。")
    at = None
    if raw_date := args.get("date"):
        if not isinstance(raw_date, str) or len(raw_date) != 10:
            raise ValueError("日期格式为 YYYY-MM-DD。")
        at = datetime.fromisoformat(raw_date).replace(tzinfo=UTC)
    if not audience.allows_long_term_memory():
        return "当前窗口没有可用的原话证据。"
    async with session_scope() as session:
        window = await session.get(Window, audience.window_id)
        if window is None or window.archived or window.visibility != audience.window_visibility:
            return "当前窗口没有可用的原话证据。"
        current = await AudienceSnapshot.freeze(
            session, subject_id=audience.subject_id, window_id=window.id,
            window_visibility=window.visibility, whole_group_source_ids=audience.whole_group_source_ids,
        )
        policy = await published_memory_policy(session)
        if not current.allows_long_term_memory() or policy.max_injected_memories <= 0:
            return "当前窗口没有可用的原话证据。"
        if policy.records_on_request and current.is_group and policy.shared_events != "enabled":
            return "当前窗口没有可用的原话证据。"
        if mode == "originals":
            if not allow_originals:
                return "本轮没有请求核对原话。"
            if policy.records_on_request:
                # The model cannot substitute a different topic or time interval.
                if not requested_text or not (request := wording_request(requested_text)):
                    return "本轮没有请求核对原话。"
                query, at = request.original, None
            result = await search_originals(
                session, window=window, subject_id=audience.subject_id, query=query,
                retention_days=policy.max_retention_days, group_source_ids=current.whole_group_source_ids,
                since=at, before=at + timedelta(days=1) if at else None,
                earliest=asks_for_earliest(query), current_turn_id=current_turn_id,
                anchor_only=policy.records_on_request,
            )
        else:
            slot = args.get("slot")
            if not isinstance(slot, str) or slot not in ALLOWED_SLOTS:
                raise ValueError("请指定要回查的事实类型。")
            if await _fact_mismatch(session, audience.subject_id, requested_text, mode, slot):
                return "本人的这类记录与所问人物、事项或时段不符。"
            result = await search_facts(
                session, window=window, subject_id=audience.subject_id, slot=slot, mode=mode,
                retention_days=policy.max_retention_days, group_source_ids=current.whole_group_source_ids,
                at=at, audience=audience, policy=policy,
            )
    if context_sources is not None:
        context_sources.update(result.additional_fact_sources)
        if result.fact_source:
            context_sources.add(result.fact_source)
        if result.projection:
            context_sources.add(result.projection)
        context_sources.update(result.local_receipts)
        context_sources.update(
            f"message:{item['message_id']}" for item in result.items if "message_id" in item
        )
    return render_experience(result, budget_chars=MEMORY_EXPERIENCE_RESULT_CHARS)


async def recall_memory_lookup(
    args: dict[str, Any], *, audience: AudienceSnapshot, context_sources: set[str] | None = None,
) -> str:
    """General read-only memory lookup authorized by the active conversation audience."""
    query = args.get("query")
    if not isinstance(query, str) or not query.strip() or len(query) > 200:
        raise ValueError("请提供 1~200 字的查询内容。")
    include_history = bool(args.get("include_history", False))
    raw_limit = args.get("limit", 4)
    if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or not 1 <= raw_limit <= 6:
        raise ValueError("limit 应为 1 到 6 之间的整数。")
    empty = "没有查到可用的相关记忆。"
    if not audience.allows_long_term_memory():
        return empty
    async with session_scope() as session:
        window = await session.get(Window, audience.window_id)
        if window is None or window.archived or window.visibility != audience.window_visibility:
            return empty
        if not audience.is_group and window.subject_id != audience.subject_id:
            return empty
        current = await AudienceSnapshot.freeze(
            session, subject_id=audience.subject_id,
            window_id=window.id, window_visibility=window.visibility,
            whole_group_source_ids=audience.whole_group_source_ids,
        )
        policy = await published_memory_policy(session)
        if not current.allows_long_term_memory() or policy.max_injected_memories <= 0:
            return empty
        if current.private != audience.private:
            return empty
        result = await MemoryService(session, policy=policy).recall(
            subject_id=audience.subject_id,
            query=query.strip(),
            limit=raw_limit,
            visibility_allow=visibility_set(audience) & visibility_set(current),
            trace_window_id=window.id,
            include_history=include_history,
            audience=current,
            record_log=False,
        )
    if context_sources is not None:
        context_sources.update(
            f"shared:{ref.removeprefix('message:')}" if audience.is_group and ref.startswith("message:") else ref
            for hit in result.hits for ref in hit.source_event_ids
            if ref.startswith(("message:", "gist:", "gist_recent:", "archive:", "private_scope:"))
        )
    return render_evidence(result.hits) or empty
