"""Participant controls and sourced expressions for a relationship."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Literal
from unicodedata import normalize

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import (
    Message,
    RelationshipPreference,
    Subject,
    UserPreferenceRow,
    Window,
    utcnow,
)
from ling.infra.security import new_id

PreferenceState = Literal["pending", "active", "disabled"]
PreferenceKind = Literal["boundary", "expression"]

_BOUNDARY = re.compile(
    r"^(?P<request>(?:请|麻烦)?(?:以后)?(?:请|麻烦)?(?:不(?:要|想)|别|停止)(?:再|跟我|主动)*"
    r"(?:提(?!醒)[及起]?|聊|谈|说))\s*[：:\s]*(?P<topic>[^。.!！?？，,；;\n]+?)[。！!.]*"
)
_DONT_NUDGE = re.compile(
    r"^(?:(?:请|以后|下次|麻烦)?(?:不要(?:再|临时|一直)?|别(?:再|老|临时)?)"
    r"|我不喜欢(?:突然|临时)?被)催(?:促)?我?[啊呀了。！!\s]*$"
)
_EXPRESSION = re.compile(
    r"^(?:我们(?:在这里)?(?:常|平时|以后)?(?:把|就把)|咱们(?:就)?把)"
    r"([^。？！?!，,\n]{2,40})(?:简称为|叫作|叫做|叫)\s*[「“]?([^。？！?!，,\n」”]{2,32})"
)


def normalize_key(text: str) -> str:
    return re.sub(r"[\W_]+", "", normalize("NFKC", text).casefold())


@dataclass(frozen=True)
class BoundaryRequest:
    topic: str
    proactive_only: bool


def _unresolved(topic: str) -> bool:
    return bool(re.fullmatch(r"[这那](?:个|件|次|些|种|段)?(?:事[情儿]?|话题|件事|个事|个话题|一切)?", topic)
                or topic.startswith(("有多", "多么")))


def boundary_request(text: str) -> BoundaryRequest | None:
    """Only an explicit continuing request changes the participant's settings."""
    if _DONT_NUDGE.fullmatch(text.strip()):
        return BoundaryRequest("催促", False)
    match = _BOUNDARY.fullmatch(text.strip())
    if not match or not re.search(r"再|主动|以后|停止", match["request"]):
        return None
    topic = match["topic"].strip(" 「」“”")
    if topic.endswith(("吗", "呢", "么")) or re.search(r"除非|如果|否则|不过|只要|但是|仅限|的话就|才怪|开玩笑", topic):
        return None
    topic = re.sub(r"(?:的话题|这个话题|这件事)?了?$", "", topic).strip(" 「」“”")
    if _unresolved(topic) or len(normalize_key(topic)) < 2 or len(topic) > 160:
        return None
    return BoundaryRequest(topic, "主动" in match["request"])


def boundary_from_message(text: str) -> str | None:
    request = boundary_request(text)
    return request.topic if request else None


# Allow spacing and decorative separators inside a topic, including A.I.,
# but never join neighbouring clauses just because their storage keys touch.
_TOPIC_GAP = r"(?:[^\w.,:;!?\r\n。、]|_|(?<=[a-z0-9])\.(?=[a-z0-9]))*"


def blocks_topic(topic: str, boundaries: list[str]) -> bool:
    if not boundaries:
        return False
    text = normalize("NFKC", topic).casefold()
    joined = normalize_key(text)
    for label in boundaries:
        key = normalize_key(label)
        if len(key) < 2 or key not in joined:
            continue
        # English abbreviations can adjoin Chinese text, but AI inside email
        # is unrelated. Preserve punctuation explicitly present in the title.
        start = r"(?<![a-z0-9])" if key[0].isascii() else ""
        end = r"(?![a-z0-9])" if key[-1].isascii() else ""
        literal = re.escape(normalize("NFKC", label).casefold())
        phrase = _TOPIC_GAP.join(map(re.escape, key))
        if re.search(f"{start}(?:{literal}|{phrase}){end}", text):
            return True
    return False


def preference_scope(window: Window) -> str:
    return window.id if window.visibility == "group_scope" else "private"


@dataclass(frozen=True)
class SharePause:
    paused: bool
    until: datetime | None


async def share_pause(
    session: AsyncSession, subject_id: str, *, now: datetime | None = None,
) -> SharePause:
    pref = await session.get(UserPreferenceRow, subject_id, populate_existing=True)
    if pref is None or not pref.share_paused:
        return SharePause(False, None)
    until = pref.share_paused_until
    return SharePause(until is None or until > (now or utcnow()), until)


async def set_share_pause(
    session: AsyncSession, subject_id: str, *, paused: bool, until: datetime | None = None,
) -> SharePause:
    await session.execute(select(Subject.id).where(Subject.id == subject_id).with_for_update())
    values = {"share_paused": paused, "share_paused_until": until if paused else None, "updated_at": utcnow()}
    await session.execute(insert(UserPreferenceRow).values(
        subject_id=subject_id, **values,
    ).on_conflict_do_update(index_elements=[UserPreferenceRow.subject_id], set_=values))
    return SharePause(paused, until if paused else None)


async def save_preference(
    session: AsyncSession,
    *,
    actor_id: str,
    subject_id: str,
    scope: str,
    kind: PreferenceKind,
    text: str,
    state: PreferenceState,
    source_message_id: str | None = None,
    proactive_only: bool | None = None,
) -> RelationshipPreference:
    key = normalize_key(text)
    if not 2 <= len(key) <= 160 or len(text) > 160:
        raise ValueError("请输入具体的话题或表达。")
    if kind != "boundary" and proactive_only is not None:
        raise ValueError("只有话题设置可以选择适用范围。")
    now = utcnow()
    insert_row = insert(RelationshipPreference).values(
        id=new_id("pref"), actor_id=actor_id, subject_id=subject_id, scope=scope,
        kind=kind, key=key, text=text, state=state, source_message_id=source_message_id,
        proactive_only=proactive_only, created_at=now, updated_at=now,
    )
    # A learned suggestion cannot reactivate a dismissed or approved item.
    if state == "pending":
        await session.execute(insert_row.on_conflict_do_nothing(constraint="uq_relationship_preference"))
    else:
        await session.execute(insert_row.on_conflict_do_update(
            constraint="uq_relationship_preference",
            set_={
                "text": text, "state": state, "source_message_id": source_message_id,
                "proactive_only": proactive_only, "updated_at": now,
            },
        ))
    return (await session.scalars(select(RelationshipPreference).where(
        RelationshipPreference.actor_id == actor_id, RelationshipPreference.subject_id == subject_id,
        RelationshipPreference.scope == scope, RelationshipPreference.kind == kind,
        RelationshipPreference.key == key,
    ).execution_options(populate_existing=True))).one()


async def note_expression(
    session: AsyncSession, *, window: Window, subject_id: str, source: Message, text: str,
) -> None:
    match = _EXPRESSION.match(text.strip())
    if match is not None:
        topic, name = match.groups()
        await save_preference(
            session, actor_id=window.actor_id, subject_id=subject_id, scope=preference_scope(window),
            kind="expression", text=f"{topic.strip()}称作「{name.strip()}」",
            state="pending", source_message_id=source.id,
        )


@dataclass(frozen=True)
class PreferenceView:
    id: str
    kind: str
    text: str
    scope: str
    state: str
    source_message_id: str | None
    proactive_only: bool


def preference_view(row: RelationshipPreference, source: str | None = None) -> PreferenceView:
    proactive = bool(row.proactive_only)
    state = row.state
    # Old automatic entries kept only the topic. Recover scope solely from
    # the participant's still-visible source. Never infer it for a manual edit.
    if row.kind == "boundary" and row.proactive_only is None and source:
        request = boundary_request(source)
        if request and normalize_key(request.topic) == normalize_key(row.text):
            proactive = request.proactive_only
        elif (state == "active" and row.created_at == row.updated_at and _unresolved(row.text)
              and _BOUNDARY.fullmatch(source.strip())):
            state = "pending"
    return PreferenceView(row.id, row.kind, row.text, row.scope, state, row.source_message_id, proactive)


async def preferences(
    session: AsyncSession, *,
    actor_id: str, subject_id: str, scope: str | None = None, active_only: bool = False,
) -> list[PreferenceView]:
    query = select(RelationshipPreference, Message.text).outerjoin(
        Message, Message.id == RelationshipPreference.source_message_id,
    )
    query = query.where(
        RelationshipPreference.actor_id == actor_id, RelationshipPreference.subject_id == subject_id,
        or_(
            RelationshipPreference.source_message_id.is_(None),
            and_(
                Message.role == "user", Message.sender_subject_id == subject_id,
                Message.retracted_at.is_(None), Message.memory_hidden_at.is_(None), Message.recalled_at.is_(None),
                or_(RelationshipPreference.scope == "private", RelationshipPreference.scope == Message.window_id),
            ),
        ),
    )
    if scope is not None:
        query = query.where(RelationshipPreference.scope == scope)
    if active_only:
        query = query.where(RelationshipPreference.state == "active")
    rows = await session.execute(
        query.order_by(RelationshipPreference.updated_at.desc(), RelationshipPreference.id)
        .execution_options(populate_existing=True)
    )
    views = (preference_view(row, source) for row, source in rows)
    return [rule for rule in views if not active_only or rule.state == "active"]


def preference_record(row: PreferenceView | RelationshipPreference) -> dict[str, str | bool | None]:
    return asdict(row if isinstance(row, PreferenceView) else preference_view(row))


async def previous_group_preferences(
    session: AsyncSession, *, actor_id: str, subject_id: str,
    origins: tuple[tuple[str, frozenset[str]], ...],
) -> list[tuple[PreferenceView, str]]:
    """A group member's own, still effective requests with current original-message grants."""
    import hashlib

    if not origins:
        return []
    allowed = {mid: wid for wid, mids in origins for mid in mids}
    rows = await session.execute(select(RelationshipPreference, Message.text).join(
        Message, Message.id == RelationshipPreference.source_message_id,
    ).where(
        RelationshipPreference.actor_id == actor_id, RelationshipPreference.subject_id == subject_id,
        RelationshipPreference.state == "active", RelationshipPreference.scope == Message.window_id,
        Message.id.in_(allowed.keys()), Message.role == "user", Message.sender_subject_id == subject_id,
        Message.recovery_record_only.is_(False), Message.retracted_at.is_(None), Message.recalled_at.is_(None),
        Message.memory_hidden_at.is_(None),
    ).order_by(RelationshipPreference.id).execution_options(populate_existing=True))
    result = []
    for row, text in rows:
        view = preference_view(row, text)
        if view.state == "active" and view.source_message_id and allowed[view.source_message_id] == view.scope:
            stamp = hashlib.sha256(f"{view.id}:{view.source_message_id}:{row.updated_at}".encode()).hexdigest()
            result.append((view, "group_rule:" + stamp))
    return result


async def local_preferences(
    session: AsyncSession, window: Window, subject_id: str, endpoint_stamp: str,
) -> list[tuple[PreferenceView, str]]:
    """Only disclose the participant's own requests from this particular conversation."""
    from ling.domains.private_continuity import digest

    if window.visibility != "subject_private" or window.subject_id != subject_id:
        return []
    rows = await session.execute(select(RelationshipPreference, Message.text).join(
        Message, Message.id == RelationshipPreference.source_message_id,
    ).where(
        RelationshipPreference.actor_id == window.actor_id, RelationshipPreference.subject_id == subject_id,
        RelationshipPreference.scope == "private", RelationshipPreference.state == "active",
        Message.window_id == window.id, Message.role == "user", Message.sender_subject_id == subject_id,
        Message.state == "completed", Message.recovery_record_only.is_(False),
        Message.retracted_at.is_(None), Message.memory_hidden_at.is_(None), Message.recalled_at.is_(None),
    ).order_by(RelationshipPreference.updated_at.desc(), RelationshipPreference.id)
        .execution_options(populate_existing=True))
    result = []
    for row, source in rows:
        view = preference_view(row, source)
        if view.state == "active":
            result.append((view, "private_rule:" + digest(window.id, endpoint_stamp, asdict(view), row.updated_at)))
    return result
