"""Attach a user-stated clock constraint without turning it into a calendar entry."""

from __future__ import annotations

import re
from dataclasses import replace

from sqlalchemy import any_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ling.domains.memory.gist_proposal import TimeWindow, full_time_span, is_time_expression
from ling.domains.memory.recall import MemoryHit, _topic_tokens
from ling.infra.gist_privacy import available_batch
from ling.infra.models import MemoryGist as Gist
from ling.infra.models import MemoryGistBatch as Batch
from ling.infra.models import Message

_TIME_QUESTION = re.compile(
    r"(?:什么|哪个|哪段|哪一段|具体|可用|开放|借用)(?:时间|时段)|(?:时间|时段)(?:是|还有|怎么|吗|呢|[？?])|"
    r"几点|几时|什么时候|哪(?:一)?天|周几|星期几|多晚|多早|何时|安排在"
)
_DECLINED = re.compile(r"别(?:说|讲|提|记|报|告诉|查|用)|先不|不想|不必|不需要|不用|无需|不要|不问|不提|不说|不记|作废|忘掉|忘了它")
_ASK_TO_REMEMBER = re.compile(
    r"(?:^|[ ，。！？、,;；]|请你?|帮我|替我|给我|麻烦你?|你|一定|务必|要|得)(?:记住|记着|记下|记好|记牢|记一下|留意)|"
    r"(?:别忘了|不要忘记|请记得|帮我记|替我记|帮忙记)|"
    r"把[^，。！？,;；]{1,12}记(?:牢|住|好|下|着)"
)
_TIME_REF = re.compile(r"(?:这个|这段|刚才的?|上面(?:的)?|那个|这次的?|该|那段)[^，。！？]{0,5}(?:时段|时间|空儿?|钟点|时间表|点儿?|时刻)")
_PERIOD = re.compile(r"每|周|星期|礼拜|工作日|未来|以后|固定|开放|今后|从今|可用|只限|值班|当班")
_SHIFT = re.compile(r"(?:这个|这段|这次|这一个|这一段)[^，。！？,;；]{0,3}(?:班次?|空出|得空|留空|排班)")
_PAST = re.compile(r"昨天|昨日|刚才|以前|曾经|昨晚|昨早|上(?:个)?(?:周|星期|礼拜)|上次|前天|去年")
_REMINDER_ONLY = re.compile(r"(?:不必|不用|不需要|无需|别|不要)(?:再)?提醒(?:我)?(?:了|啊)?(?=[。，！？,!?；;]|$)")
_SKIP = re.compile(
    r"最后|还记得|记得|想问|请问|怎么|具体|今天|明天|这次|那次|这个|那个|那里|这边|楼下|附近|之前|"
    r"(?:周|星期|礼拜)[一二三四五六日天]|开始|结束|几点|时间|时段|还在|可以|能用|开放|开门|关门|"
    r"安排|晚上|上午|下午|早上|一下|告诉|[了的在吗呢啊呀吧能要用是]"
)


def _question_terms(question: str) -> set[str]:
    # Both orders of a refusal close the optional lookup. Never combine a
    # topic in one clause with a question about another topic in the next.
    if _DECLINED.search(question):
        return set()
    parts = [p for p in re.split(r"[，,。！？!?;；\n]", question) if _TIME_QUESTION.search(p)]
    if len(parts) != 1:
        return set()
    return _topic_tokens(_SKIP.sub(" ", _TIME_QUESTION.sub(" ", parts[0])))


def locate_time_window(window: TimeWindow, messages: dict[str, Message]) -> dict:
    """Only offsets and references are durable. A model label cannot grant access."""
    original, request = messages[window.source], messages[window.request]
    asked = request.text
    same = original.id == request.id
    # A past clock and an unrelated request can occur even in one message.
    # Require a recurring/availability context around this exact span and
    # an instruction pointing at it, not just at another object nearby.
    clauses = re.split(r"[。！？!?;；\n]", original.text)
    source_clause = next((c for c in clauses if window.value in c), "")
    instructions = [
        p for p in re.split(r"[。！？!?;；，,\n]", asked) if _ASK_TO_REMEMBER.search(p)
    ]
    attached = any(window.value in p for p in instructions)
    deictic = any(_TIME_REF.search(p) or _SHIFT.search(p) for p in instructions)
    if (
        original.role != "user" or request.role != "user"
        or not full_time_span(window.value, original.text)
        or _DECLINED.search(_REMINDER_ONLY.sub("", asked))
        or not _PERIOD.search(source_clause) or _PAST.search(source_clause)
        or not (attached or deictic)
        or request.sequence < original.sequence
    ):
        raise ValueError("unverified time request")
    if not same and window.value not in asked:
        intervening = any(
            m.role == "user" and original.sequence < m.sequence < request.sequence
            for m in messages.values()
        )
        if intervening and not (
            _topic_tokens(_SKIP.sub(" ", asked)) & _topic_tokens(_SKIP.sub(" ", original.text))
        ):
            raise ValueError("ambiguous time request")
    return {
        "rule": 1, "source": original.id, "request": request.id,
        "offset": original.text.index(window.value), "length": len(window.value),
    }


async def with_requested_times(
    session: AsyncSession, hits: list[MemoryHit], *, subject: str, window: str, question: str, retention_days: int,
) -> list[MemoryHit]:
    """Called by the conversation compiler with the actual question, never a tool's search terms."""
    terms = _question_terms(question)
    if not terms:
        return hits
    refs = {
        h.memory_id: h.source_event_ids for h in hits if h.kind == "gist" and h.source_window_id == window
    }
    if not refs:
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
        marker["rule"].as_integer() == 1, offset >= 0, length.between(2, 40),
    ))
    values = {
        key: (text, source, request) for key, title, gist, group, version, source, request, text in rows
        if f"gist:{group}:{version}" in refs[key] and text and is_time_expression(text)
        and len(terms & _topic_tokens(f"{title} {gist}")) * 2 > len(terms)
    }
    if len(values) != 1:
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
