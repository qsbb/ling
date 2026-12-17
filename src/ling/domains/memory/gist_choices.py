"""Transient private wording comparisons. Persist only a masked topic and a message reference."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime

from sqlalchemy import any_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.gist_privacy import available_batch
from ling.infra.models import MemoryGistBatch as Batch
from ling.infra.models import Message

QUOTED = re.compile(
    r"""“[^”\n]+”|‘[^’\n]+’|「[^」\n]+」|『[^』\n]+』|"[^"\n]+"|＂[^＂\n]+＂|＇[^＇\n]+＇"""
    r"""|(?<![a-zA-Z])'[^'\n]+'(?![a-zA-Z])"""
)
_CHOICE = re.compile(r"哪(?:一)?(?:句|种|个|段|条)|哪个版本|选(?:甲|乙|哪)|二选一|怎么选")
_DECLINE = re.compile(r"不要|不用|不必|别(?:说|提|念|读|比较|选)|无需|先不|不想|不问|不再")
_FILLER = re.compile(r"刚才|刚刚|上面|前面|之前|这两句|那两句|两句|两种|两个|你觉得|你说|到底|还是|的话")


def _terms(line: str) -> tuple[str, str] | None:
    matches = list(QUOTED.finditer(line))
    if len(matches) != 2:
        return None
    left, right = [m[0][1:-1] for m in matches]
    if left == right or not all(re.fullmatch(r"[一-鿿a-zA-Z ]{2,16}", t) for t in (left, right)):
        return None
    return left, right


def _original(text: str) -> tuple[str, str] | None:
    # The question and both literal alternatives must occur in one sentence.
    pairs = [
        terms for line in re.split(r"[。！？!?;；\n]", text)
        if _CHOICE.search(QUOTED.sub("", line)) and not _DECLINE.search(line)
        and (terms := _terms(line))
    ]
    return pairs[0] if len(pairs) == 1 else None


def masked_choice(topic: str, sources: Mapping[str, str]) -> tuple[str, str | None]:
    terms = _terms(topic)
    if not terms or any(topic.count(t) != 1 for t in terms):
        return topic, None
    candidates = [key for key, text in sources.items() if _original(text) == terms]
    if len(candidates) > 1:
        raise ValueError("ambiguous comparison source")
    if not candidates:
        return topic, None
    labels = iter(("候选甲", "候选乙"))
    return QUOTED.sub(lambda _: next(labels), topic), candidates[0]


def mask_recent(fields: list[tuple[str, dict[str, str]]]) -> tuple[list[str], str | None]:
    """Topic and open questions share at most one transient pair of alternatives."""
    lines = []
    alias = None
    terms: tuple[str, str] | None = None
    for text, sources in fields:
        line, source = masked_choice(text, sources)
        if source is not None:
            if alias is not None and alias != source:
                raise ValueError("ambiguous comparison source")
            alias, terms = source, _terms(text)
        lines.append(line)
    # Do not hide a pair in the topic but keep either option in a follow-up.
    if terms and any(term in line for term in terms for line in lines):
        raise ValueError("copied source in comparison")
    return lines, alias


def mentions_choice(question: str, topic: str) -> bool:
    cue = _CHOICE.search(question)
    if not cue or _DECLINE.search(question):
        return False
    # A short continuation can name neither alternative. An explicit subject
    # must belong to this question, not to a preceding line of dialogue.
    parts = _FILLER.sub(" ", _CHOICE.sub(" ", question))
    subject = re.sub(
        r"比较|合适|适合|更像|自然|亲切|好听|顺口|怎么|朗读|觉得|更好|好些|念出来|念起来|听起来|[更了的呢嘛啊好顺选]",
        " ", parts,
    )
    terms = re.findall(r"[一-鿿a-zA-Z]{2,}", subject)
    explicit = re.search(r"哪一?句|两句|两种说法|两段|二选一", question)
    return bool(explicit or terms) and all(term in topic for term in terms)


async def read_choices(
    session: AsyncSession, batch: Batch, *, now: datetime, retention_days: int,
) -> str | None:
    assert batch.recent is not None
    source = batch.recent["choice"]
    if source not in batch.recent["refs"]:
        return None
    original = await session.scalar(select(Message.text).select_from(Batch).join(
        Message, Message.window_id == Batch.window_id,
    ).where(
        Batch.id == batch.id, Batch.version == batch.version, Batch.recent_until > now,
        Batch.visibility.in_(("window_private", "subject_private")), Batch.kind == "live",
        available_batch(now=now, retention_days=retention_days),
        Message.id == source, Message.id == any_(Batch.message_ids), Message.role == "user",
    ))
    terms = _original(original) if original else None
    return f"候选甲「{terms[0]}」，候选乙「{terms[1]}」。" if terms else None
