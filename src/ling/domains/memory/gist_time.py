"""Attach a user-stated clock constraint without turning it into a calendar entry."""

from __future__ import annotations

import re
from dataclasses import replace

from sqlalchemy import any_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ling.domains.memory.gist_proposal import TimeWindow, is_time_expression
from ling.domains.memory.recall import MemoryHit, _topic_tokens
from ling.infra.gist_privacy import available_batch
from ling.infra.models import MemoryGist as Gist
from ling.infra.models import MemoryGistBatch as Batch
from ling.infra.models import Message

_TIME_QUESTION = re.compile(
    r"(?:什么|哪个|哪段|哪一段|具体|可用|开放|借用)(?:时间|时段)|(?:时间|时段)(?:是|还有|怎么)|"
    r"几点|几时|什么时候|哪(?:一)?天|周几|星期几|多晚|多早|何时|开门|关门|安排在"
)
_DECLINED = re.compile(r"(?:别|先不|不想|不必|不需要|不用|无需|不要|不问)[^。？！\n]{0,12}(?:钟点|时间|时段|几点|几时)")


def locate_time_window(window: TimeWindow, messages: dict[str, Message]) -> dict:
    """Only offsets and references are durable. The value must still exist at recall."""
    original, request = messages[window.source], messages[window.request]
    if original.role != "user" or request.role != "user" or window.value not in original.text:
        raise ValueError("time window needs two user statements")
    return {
        "source": original.id, "request": request.id,
        "offset": original.text.index(window.value), "length": len(window.value),
    }


async def with_requested_times(
    session: AsyncSession, hits: list[MemoryHit], *, subject: str, window: str, question: str, retention_days: int,
) -> list[MemoryHit]:
    """Called by the conversation compiler with the actual question, never a tool's search terms."""
    if not _TIME_QUESTION.search(question) or _DECLINED.search(question):
        return hits
    refs = {
        h.memory_id: h.source_event_ids for h in hits if h.kind == "gist" and h.source_window_id == window
    }
    terms = _topic_tokens(_TIME_QUESTION.sub(" ", question))
    if not refs or not terms:
        return hits
    marker = Gist.evidence["time_window"]
    # Only release the specified time span. available_batch verifies the full
    # original fingerprints, user authorship, live binding and both dependencies.
    offset = marker["offset"].as_integer()
    length = marker["length"].as_integer()
    requester = aliased(Message)
    rows = await session.execute(select(
        Gist.id, Gist.title, Gist.gist, Batch.id, Batch.version, Message.id, marker["request"].astext,
        func.substr(Message.text, offset + 1, length),
    ).select_from(Gist).join(Batch, Batch.id == Gist.batch_id).join(
        Message, Message.id == marker["source"].astext,
    ).join(requester, requester.id == marker["request"].astext).where(
        requester.window_id == window, requester.role == "user",
        Gist.id.in_(refs), Gist.muted.is_(False),
        Batch.subject_id == subject, Batch.window_id == window, Batch.kind.in_(("live", "history")),
        available_batch(retention_days=retention_days),
        Message.window_id == window, Message.role == "user",
        Message.id == any_(Batch.message_ids), marker["request"].astext == any_(Batch.message_ids),
        offset >= 0, length.between(2, 40),
    ))
    values = {
        key: (text, source, request) for key, title, gist, group, version, source, request, text in rows
        if f"gist:{group}:{version}" in refs[key] and text and is_time_expression(text)
        and terms & _topic_tokens(f"{title} {gist}")
    }
    if not values:
        return hits
    result = []
    for hit in hits:
        if hit.memory_id in values:
            value, source, request = values[hit.memory_id]
            hit = replace(
                hit, text=f"{hit.text} 当时对方说明的可用时段（可能有变，未确认预约）：{value}。",
                source_event_ids=list(dict.fromkeys([
                    *hit.source_event_ids, f"message:{source}", f"message:{request}",
                ])),
            )
        result.append(hit)
    return result
