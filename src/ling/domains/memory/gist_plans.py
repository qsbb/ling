"""Single-question projection of the authoritative date of a private commitment."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import Origin, Visibility
from ling.domains.goals.service import (
    COMMITMENT_MEMORY_STATUS,
    commitment_due_local,
    commitment_memory_state,
    commitment_source_available,
    commitment_source_ref,
)
from ling.domains.memory.purge import has_open_purge
from ling.domains.memory.recall import MemoryHit, platform_proof
from ling.infra.models import CommitmentRow, SessionPolicyRow, Window, utcnow

_CUE = re.compile(
    r"约好|约定|约了|约的是|说好|答应|承诺|改期|计划|打算|待办|提醒|到期|做完|要做|完成|"
    r"\b(?:plan|promise|reminder|appointment)\b", re.I,
)
_FILLER = re.compile(
    r"什么时候|还有吗|有没有|告诉我|记不记得|还记得|什么时间|怎么说|怎么样|怎么办|"
    r"之前|先前|最初|最后|现在|具体|那次|这个|上次|那件事|原来|请问|一起|几点|几时|哪天|周几|星期几|"
    r"还有|多久|取消|我们|咱们|和我|帮我|给我|了没|有没|没有|[你的我吗呢哪啊呀了还在是]"
)
_DECLINED = re.compile(r"不要|不必|不用|别(?:说|提|问|告诉|提醒|查)|无需|不想|不问|不提|先不")
_WEEK = "一二三四五六日"


def _subject_words(query: str) -> list[str]:
    if _DECLINED.search(query):
        return []
    clauses = [p for p in re.split(r"[，,。！？!?;；\n]", query) if _CUE.search(p)]
    if len(clauses) != 1:
        return []
    cleaned = _FILLER.sub(" ", _CUE.sub(" ", clauses[0]))
    words = re.findall(r"[一-鿿]{2,}|[a-zA-Z0-9_]{2,}", cleaned)
    if not words or sum(map(len, words)) > 32 or len(words) > 5:
        return []
    return words


async def _scope(session: AsyncSession, subject: str, window_id: str) -> tuple | None:
    window = await session.get(Window, window_id, populate_existing=True)
    if (
        not window or window.subject_id != subject or window.archived or window.recovery_owner_subject_id
        or window.visibility not in ("window_private", "subject_private")
    ):
        return None
    policy = await session.get(SessionPolicyRow, subject, populate_existing=True)
    if policy and policy.mode == "sealed":
        return None
    proof = await platform_proof(session, window, subject)
    if proof is None or await has_open_purge(session, subject_id=subject):
        return None
    return (
        window.actor_id, window.visibility, window.channel, window.platform_account_ref,
        window.platform_identity, proof, policy.revision if policy else 0,
    )


def _records(subject: str, window_id: str, retention_days: int):
    # The goals domain checks the exact originating turn or completed actor
    # message. Additionally enforce memory retention on that same source.
    return select(CommitmentRow).where(
        CommitmentRow.subject_id == subject, CommitmentRow.window_id == window_id,
        commitment_source_available(retained_since=utcnow() - timedelta(days=retention_days)),
    ).execution_options(populate_existing=True)


def _stamp(row: CommitmentRow, scope: tuple, now: datetime) -> str:
    fields = (
        scope, row.subject_id, row.actor_id, row.window_id, row.source_event_ids, row.text, row.updated_at,
        row.due_at, row.previous_due_at, row.timezone, row.state, commitment_memory_state(row, now),
        row.delivery_operation_id, row.delivery_state,
    )
    return f"gist_plan:{row.id}:{hashlib.sha256(repr(fields).encode()).hexdigest()}"


async def current_plan(
    session: AsyncSession, *, subject: str, window: str, key: str, retention_days: int,
) -> str | None:
    scope = await _scope(session, subject, window)
    if scope is None:
        return None
    row = await session.scalar(_records(subject, window, retention_days).where(CommitmentRow.id == key))
    return _stamp(row, scope, utcnow()) if row else None


def _summary(row: CommitmentRow, topic: str, now: datetime) -> str:
    state = commitment_memory_state(row, now)
    status = COMMITMENT_MEMORY_STATUS[state]
    if state == "reminder_delivered" and row.delivery_state == "sent":
        status = "提醒已发送，送达与履行待核实"
    if state == "cancelled":
        return f"{topic}（已取消）"
    local = commitment_due_local(row)
    changed = ""
    if row.previous_due_at and row.previous_due_at != row.due_at:
        past = row.previous_due_at.astimezone(local.tzinfo)
        changed = f"原定 {past:%Y-%m-%d} 周{_WEEK[past.weekday()]}的时间已失效，"
    return f"{topic}（{changed}登记时间 {local:%Y-%m-%d} 周{_WEEK[local.weekday()]} {local:%H:%M %z}，{status}）"


async def requested_plans(
    session: AsyncSession, query: str, *, actor_id: str, subject: str, window: str, limit: int,
    retention_days: int,
) -> list[MemoryHit]:
    words = _subject_words(query)
    if not words or limit <= 0:
        return []
    scope = await _scope(session, subject, window)
    if scope is None:
        return []
    matches = await session.scalars(_records(subject, window, retention_days).where(
        CommitmentRow.actor_id == actor_id,
        *(CommitmentRow.text.icontains(w, autoescape=True) for w in words),
    ).order_by(CommitmentRow.updated_at.desc(), CommitmentRow.id).limit(limit + 1))
    rows = list(matches)
    if len(rows) > limit:
        return []  # Don't imply that a truncated set establishes a unique appointment.
    now = utcnow()
    return [
        MemoryHit(
            memory_id=row.id, kind="plan", origin=Origin.external_observation,
            text=_summary(row, " ".join(words), now),
            visibility=Visibility.window_private, confidence=1.0, score=0.0, valid_until=None,
            source_event_ids=[ref, _stamp(row, scope, now)], source_window_id=row.window_id,
        )
        for row in rows if (ref := commitment_source_ref(row.source_event_ids))
    ]
