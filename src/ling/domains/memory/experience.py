"""Evidence navigation for conversations and user-pinned messages."""

from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal, Protocol

from sqlalchemy import and_, case, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from ling.contracts.v1 import MemoryProposal, Origin, Visibility
from ling.domains.audience import AudienceSnapshot, visibility_set
from ling.domains.conversation.service import context_sources_available, delivered_reply
from ling.domains.goals.service import readable_commitment
from ling.domains.group_origins import approved_windows
from ling.domains.memory.extract import ALLOWED_SLOTS, Candidate, own_fact_text
from ling.domains.memory.purge import has_open_purge
from ling.domains.memory.recall import MemoryHit, RecallResult, platform_proof
from ling.domains.memory.recall_query import (
    needs_recent_topic,
    opens_new_topic,
    request_frame,
    requested_action,
    should_skip_automatic_recall,
    speaker_request,
    without_standalone_lines,
)
from ling.domains.memory.service import MemoryService, _topic_tokens, active_source
from ling.infra.memory_privacy import active_message
from ling.infra.models import (
    CommitmentRow,
    ConsentRule,
    MemoryEpisode,
    MemoryRow,
    Message,
    MessageAttachment,
    SessionPolicyRow,
    Subject,
    Turn,
    Window,
    utcnow,
)
from ling.ports.config import MemoryPolicy

PINNED_SLOT = "pinned_message"
CURRENT_FACT_PREFIX = "current_fact:"
LOCAL_LOOKUP = "lookup:"
_MULTI_FACT_SLOTS = {"has_pet", "ongoing_project"}
EXTERNAL_READ_LABELS = {
    "forward": "合并转发", "link": "网页", "file": "文件",
    "audio": "语音转写", "image": "图像描述", "emoji": "表情描述", "video": "视频预览",
}
PRIVATE_VISIBILITIES = ("subject_private", "window_private")
MAX_SOURCE_TURNS = 5
PLACE_REFERENCE = re.compile(r"(?:这|那)(?:条街|个地方|一带|里)")
_PREFERENCE_REVISION = re.compile(r"(?:其实|更正一下[，, ]*|说错了[，, ]*|我)*(?:更?喜欢的?是|不再喜欢)")
_REPAIR = re.compile(r"^(?:我)?(?:刚才|之前|上次)?(?:我)?(?:说错了|更正一下|纠正一下)")
_QUOTE_WORD = re.compile(r"原话|原文(?!字)")
_QUOTE_REQUEST = re.compile(r"回查|查找|查查|查一下|找回|找出|找一下|找到|翻找|翻出|翻一下|回忆|记得|想知道|说说|复述")
_QUOTE_QUESTION = re.compile(r"\s*(?:是(?:什么|哪(?:一)?[句条段])|[吗呢]?[？?])")
_ORIGINALS = re.compile(
    r"(?:最早|最初|一开始|第一次|前天|昨天|周[一二三四五六日天]|上次|之前|当时).{0,12}"
    r"(?:怎么说|说了什么|说过什么|说的是什么)"
    r"|后来.{0,10}(?:怎样|怎么样|怎么了|如何)|那件事.{0,8}(?:怎样|怎么样)"
)
_VERBATIM = re.compile(r"原话|原文(?!字)|怎么说|说了什么|说过什么|说的是什么")
_FOLLOWUP = re.compile(r"(?:后来|现在|现在的|目前|最终|最后).{0,10}(?:怎样|怎么|如何|什么|哪|更正)")
_OTHER_SPEAKER = re.compile(
    r"(?:[你他她]们?|对方|Ling)(?:当时|上次|之前|最早|最初|一开始){0,2}(?:的?原(?:话|文)|是?怎么说|说[的了过])",
    re.IGNORECASE,
)
_SELF_PREFERENCE = re.compile(r"我(?:现在|目前|最后|以前|过去|曾经|原来|确认|最|更)*喜欢")


def _request_frame(text: str) -> str:
    return request_frame(text, keep_request=_ORIGINALS)


def lookup_cue(text: str) -> str:
    """Keep preceding topic context, excluding tasks after the wording question."""
    marker = _VERBATIM.search(text)
    if marker and (end := re.search(r"[。！？!?；;\n，,]", text[marker.end():])):
        head = text[:marker.end() + end.end()]
        if requests_wording(head):
            return head
    return text


def _asks_for_originals(text: str) -> bool:
    if _ORIGINALS.search(text) or (_QUOTE_WORD.search(text) and _QUOTE_REQUEST.search(text)):
        return True
    return any(_QUOTE_QUESTION.match(text, match.end()) for match in _QUOTE_WORD.finditer(text))


_SHOW_ORIGINAL = re.compile(
    r"(?:想看(?:看|一下)?|(?:能否?|可以|请|给我|让我)看(?:看|一下)?).{0,18}原(?:话|文(?!字))"
    r"|(?:^|[，。！？\s])(?:请|帮我|给我)?逐字(?:引用|复述|贴出)"
)
_DECLINE_WORDING = re.compile(
    r"(?:不(?:要|用|必|想|需要|愿|打算|希望|看|查|翻)|无[须需]|没(?:有)?(?:说要|让|叫)|别(?!忘了)|禁止)"
    r"[^。！？\n]{0,22}(?:原(?:话|文)|逐字|引用|照[搬抄]|复述|贴出|怎么说|说[了过]什么)"
    r"|原(?:话|文)[，, ]*(?:不用|不必|不想|别|不需要|不要)(?!删|改|省略|加|解释|分析|加工|润色)"
    r"|(?:只(?:要|想|需|说|讲|听|看)|简单|大概)[^，。！？\n]{0,8}(?:大意|大概|意思|概括|总结|说说|讲讲)"
    r"|(?:大意|大概|概括|总结|大致意思)(?:一下|说说|讲讲)?(?:就好|就行|即可|就够)"
)
_QUOTE_INSTRUCTIONS = re.compile(
    r"逐字(?:引用|复述|贴出)|复述(?:一下)?|原封不动|(?:别|不用|不要)(?:删字|改动?|加分析|解释|分析)"
    r"|那一?[句段条]|当初|形容|描述|多久|(?:^|\s)(?:请|说|谈|查一下|找出)"
)


def asks_for_originals(text: str) -> bool:
    request = _request_frame(text)
    return not (_DECLINE_WORDING.search(request) or _OTHER_SPEAKER.search(request)) and _asks_for_originals(request)


def _wants_wording(request: str) -> bool:
    if _SHOW_ORIGINAL.search(request):
        return True
    return _asks_for_originals(request) and bool(_VERBATIM.search(request)) and not _FOLLOWUP.search(request)


@dataclass(frozen=True)
class WordingRequest:
    original: str
    other_question: str = ""


_QUESTION_BREAK = re.compile(r"[。！？!?；;\n]+|[，,](?=\s*(?:另外|顺便|再问))")
_ADDITIONAL = re.compile(r"^(?:另外|顺便(?:问一下)?|再问(?:一句)?|还有|对了)[，,\s]*")
_NAMED_QUESTION = re.compile(r"哪|什么|谁|几号|几点|多少")


def wording_request(text: str) -> WordingRequest | None:
    """Scope a verbatim lookup only when both questions stand on their own."""
    question = without_standalone_lines(text)
    # Never turn a question about the line itself into an unqualified record search.
    if question != text and _topic_tokens(_QUOTE_INSTRUCTIONS.sub(" ", recall_topic(question))):
        text = question.strip()
    request = _request_frame(text)
    if _DECLINE_WORDING.search(request) or _OTHER_SPEAKER.search(request):
        return None
    if _QUOTE_WORD.search(request):
        # A pause in one request ("我的原话。还记得吗？") does not make
        # the second half an independent question. Nor does a quoted question.
        split = _QUESTION_BREAK.search(request)
        if split and request[split.end():].strip():
            first = text[:split.end()].strip()
            second = _ADDITIONAL.sub("", text[split.end():].strip())
            for original, other in ((first, second), (second, first)):
                wording, question = speaker_request(original), speaker_request(other)
                if (
                    not _QUOTE_WORD.search(wording) or not _wants_wording(wording)
                    or _QUOTE_WORD.search(question) or _asks_for_originals(question)
                    or not _NAMED_QUESTION.search(question) or _QUESTION_BREAK.search(question.rstrip("。？！?!；;"))
                ):
                    continue
                anchor = _topic_tokens(recall_topic(original))
                topic = _topic_tokens(recall_topic(other))
                if anchor and topic and anchor.isdisjoint(topic):
                    return WordingRequest(original, other)
    return WordingRequest(text) if _wants_wording(request) else None


def requests_wording(text: str) -> bool:
    return wording_request(text) is not None


def asks_for_earliest(text: str) -> bool:
    request = speaker_request(text)
    return any(word in request for word in ("最早", "最初", "第一次", "一开始"))


def preference_revision(text: str) -> bool:
    """Require a correction or an explicit update, not an ordinary additional like."""
    text = own_fact_text(text)
    return bool(
        _PREFERENCE_REVISION.match(text.strip())
        or (_REPAIR.match(text.strip()) and "喜欢" in text)
        or re.search(r"(?:改成|现在更)喜欢", text)
    )


def shares_topic(left: str, right: str) -> bool:
    tokens = _topic_tokens(left) & _topic_tokens(right)
    # A single two-character Chinese token can easily be incidental.
    return len(tokens) >= 2 or any(len(token) >= 4 for token in tokens)


def user_in(window: Window, subject_id: str) -> ColumnElement[bool]:
    return and_(
        Message.role == "user",
        or_(
            Message.sender_subject_id == subject_id,
            and_(
                literal(window.visibility in PRIVATE_VISIBILITIES and window.subject_id == subject_id),
                Message.sender_subject_id.is_(None),
            ),
        ),
    )


def actor_delivered(window: Window) -> ColumnElement[bool]:
    return and_(
        Message.window_id == window.id, delivered_reply(), context_sources_available(Message),
    )


async def preceding_message(
    session: AsyncSession,
    *,
    window: Window,
    subject_id: str,
    source: Message,
    assertions: Collection[Candidate],
) -> Message | None:
    """Link only earlier, related statements in the same conversation."""
    if should_skip_automatic_recall(source.text) or opens_new_topic(source.text):
        return None
    # A validated “那条街” refers back to the conversation. Keep the
    # neighbouring evidence, never turn its place name into a stated fact.
    place_reference = window.visibility == "subject_private" and any(
        item.slot == "likes" and PLACE_REFERENCE.search(item.value) for item in assertions
    )
    preference = preference_revision(source.text)
    correction = _REPAIR.match(source.text.strip()) is not None
    since = source.created_at - (timedelta(days=3) if preference or correction else timedelta(minutes=45))
    rows = await session.scalars(
        select(Message).where(
            Message.window_id == window.id, user_in(window, subject_id), active_message(),
            Message.sequence < source.sequence, Message.created_at >= since,
        ).order_by(Message.sequence.desc()).limit(12)
    )
    for previous in rows:
        if opens_new_topic(previous.text):
            break
        if should_skip_automatic_recall(previous.text):
            continue
        if place_reference:
            return previous
        if preference and re.search(r"我(?:其实|真的|很|更|以前|曾经)?喜欢", own_fact_text(previous.text)):
            return previous
        if needs_recent_topic(source.text) or shares_topic(source.text, previous.text):
            return previous
    return None


class _ReadCoverage(Protocol):
    @property
    def partial(self) -> bool: ...


class _SelectedRead(Protocol):
    @property
    def kind(self) -> str: ...

    @property
    def coverage(self) -> _ReadCoverage: ...

    @property
    def attachment_id(self) -> str: ...

    @property
    def turn_id(self) -> str | None: ...


class ReadForSource(Protocol):
    async def __call__(
        self, session: AsyncSession, *, window: Window, subject_id: str, message_id: str,
    ) -> _SelectedRead | None: ...


async def has_forward_preview(session: AsyncSession, window: Window, message: Message) -> bool:
    """A structured QQ card preview is external material, not the sender's own speech."""
    if window.channel != "onebot" or "[合并转发记录" not in message.text:
        return False
    return (await session.scalar(select(MessageAttachment.id).where(
        MessageAttachment.message_id == message.id, MessageAttachment.window_id == window.id,
        MessageAttachment.actor_id == window.actor_id, MessageAttachment.kind == "forward",
    ).limit(1))) is not None


async def pin_message(
    session: AsyncSession,
    *,
    subject_id: str,
    window: Window,
    message_id: str,
    service: MemoryService,
    read_for_source: ReadForSource | None = None,
) -> str | None:
    await session.execute(select(Subject.id).where(Subject.id == subject_id).with_for_update())
    if window.archived or await has_open_purge(session, subject_id=subject_id):
        return None
    private = window.visibility in PRIVATE_VISIBILITIES and window.subject_id == subject_id
    if not private and window.visibility != "group_scope":
        return None
    eligibility = user_in(window, subject_id)
    if private:
        eligibility = or_(eligibility, actor_delivered(window))
    message = await session.scalar(select(Message).where(
        Message.id == message_id, Message.window_id == window.id, eligibility,
        active_message(include_confirmed_stops=private),
    ).with_for_update())
    if message is None:
        return None
    existing = (await session.execute(select(MemoryRow.id, active_source(MemoryRow)).where(
        MemoryRow.subject_id == subject_id, MemoryRow.source_message_id == message.id,
        MemoryRow.slot == PINNED_SLOT, MemoryRow.retracted.is_(False),
        MemoryRow.archived_at.is_(None),
    ).limit(1))).one_or_none()
    if existing:
        return existing[0] if existing[1] else None
    origin = Origin.user_statement if message.role == "user" else Origin.external_observation
    scope = window.visibility
    text = message.text
    attachment_id = None
    occurred_at = message.created_at
    read = await read_for_source(
        session, window=window, subject_id=subject_id, message_id=message.id,
    ) if read_for_source is not None and window.channel == "onebot" and private else None
    if read is not None and (label := EXTERNAL_READ_LABELS.get(read.kind)):
        # Pin the observed action, not what the source claimed or the model's digest.
        text = f"我打开过这份{label}" + ("（只读到部分材料）。" if read.coverage.partial else "。")
        origin = Origin.external_observation
        scope = "window_private"
        attachment_id = read.attachment_id
        if read.turn_id:
            read_turn = await session.get(Turn, read.turn_id)
            if read_turn is not None and read_turn.window_id == window.id:
                occurred_at = read_turn.created_at
    elif await has_forward_preview(session, window, message):
        # An unread card still has a usable original anchor but isn't a read experience.
        text = "对方分享过一份合并转发。"
        origin = Origin.external_observation
        if private:
            scope = "window_private"
    return await service.propose(
        MemoryProposal(
            proposal_id=f"pin:{message.id}", kind="episode", text=text,
            origin=origin, source_event_ids=[f"message:{message.id}"], visibility=Visibility(scope),
            confidence=1.0,
        ),
        subject_id=subject_id, source_window_id=window.id, source_visibility=scope,
        source_account=window.platform_account_ref if attachment_id else None,
        source_message_id=message.id, slot=PINNED_SLOT, value=attachment_id, occurred_at=occurred_at,
    )


async def related_evidence(
    session: AsyncSession,
    *,
    subject_id: str,
    window: Window,
    anchor: Message,
    cutoff: datetime,
    group_source_ids: frozenset[str] = frozenset(),
) -> tuple[list[Message], list[CommitmentRow]]:
    """Walk bounded episode links, then load independently verified replies and commitments."""
    if window.visibility == "group_scope":
        if anchor.id not in group_source_ids or anchor.sender_subject_id != subject_id:
            return [], []
    elif window.visibility not in PRIVATE_VISIBILITIES or window.subject_id != subject_id:
        return [], []
    if anchor.window_id != window.id or not anchor.text or anchor.created_at < cutoff:
        return [], []
    ids = {anchor.id}
    if anchor.role == "user":
        for _ in range(MAX_SOURCE_TURNS - 1):
            changed = False
            links = (await session.execute(
                select(MemoryEpisode.source_message_id, MemoryEpisode.previous_message_id)
                .join(Message, Message.id == MemoryEpisode.source_message_id)
                .where(
                    MemoryEpisode.subject_id == subject_id, MemoryEpisode.window_id == window.id,
                    MemoryEpisode.source_visibility == window.visibility,
                    MemoryEpisode.archived_at.is_(None), MemoryEpisode.occurred_at >= cutoff,
                    Message.window_id == window.id, active_message(), user_in(window, subject_id),
                    or_(
                        MemoryEpisode.source_message_id.in_(ids),
                        MemoryEpisode.previous_message_id.in_(ids),
                    ),
                ).order_by(MemoryEpisode.occurred_at, MemoryEpisode.id).limit(MAX_SOURCE_TURNS)
            )).all()
            for current, previous in links:
                for candidate in (current, previous):
                    if candidate and candidate not in ids and len(ids) < MAX_SOURCE_TURNS:
                        ids.add(candidate)
                        changed = True
            if not changed:
                break
    evidence = select(Message).where(
        Message.window_id == window.id, Message.id.in_(ids), active_message(),
        Message.created_at >= cutoff, or_(user_in(window, subject_id), actor_delivered(window)),
    )
    if window.visibility == "group_scope":
        evidence = evidence.where(Message.id.in_(group_source_ids))
    rows = list(await session.scalars(evidence.order_by(Message.sequence)))
    turns = {row.turn_id for row in rows if row.turn_id and row.role == "user"}
    if not turns or window.visibility == "group_scope":
        return rows, []
    replies = list(await session.scalars(
        select(Message).where(
            Message.turn_id.in_(turns), active_message(), actor_delivered(window),
        ).order_by(Message.sequence).limit(MAX_SOURCE_TURNS)
    ))
    commitments = list(await session.scalars(select(CommitmentRow).where(
        CommitmentRow.actor_id == window.actor_id,
        CommitmentRow.subject_id == subject_id, CommitmentRow.window_id == window.id,
        readable_commitment(),
        CommitmentRow.source_event_ids[0].as_string().in_(
            [*(f"turn:{turn}" for turn in turns), *(f"message:{reply.id}" for reply in replies)]
        ),
    ).order_by(CommitmentRow.due_at, CommitmentRow.id).limit(MAX_SOURCE_TURNS)))
    return sorted([*rows, *replies], key=lambda row: row.sequence), commitments


def evidence_items(rows: list[Message], commitments: list[CommitmentRow]) -> list[dict[str, str]]:
    items = [{
        "message_id": row.id, "window_id": row.window_id, "role": row.role,
        "text": row.text, "created_at": row.created_at.isoformat(),
    } for row in rows]
    items.extend({
        "commitment_id": row.id, "role": "commitment", "text": row.text,
        "state": row.state, "created_at": row.due_at.isoformat(),
    } for row in commitments)
    return items


@dataclass(frozen=True)
class OriginalSearch:
    state: Literal["hit", "not_extracted", "not_visible", "no_match"]
    items: list[dict[str, str]]
    first_message_id: str | None = None
    projection: str | None = None
    # Internal withdrawal dependency only. Never a handle for quoting the source.
    fact_source: str | None = None
    additional_fact_sources: tuple[str, ...] = ()
    cues: tuple[str, ...] = ()
    local_receipts: tuple[str, ...] = ()

    def receipts(self, visible: set[str]) -> set[str]:
        return {r for r in self.local_receipts if f"message:{r.split(':')[1]}" in visible}


def _receipt(source: Message, fact: MemoryRow | None = None) -> str:
    # An in-flight reply depends on the exact words, including any correction.
    basis = (
        source.role, source.sender_subject_id, source.created_at, source.text,
        (fact.id, fact.text, fact.valid_from, fact.valid_until) if fact else None,
    )
    # A source reference also travels through the 128-character event ID field.
    digest = base64.urlsafe_b64encode(hashlib.sha256(repr(basis).encode()).digest()).decode("ascii")
    return f"{LOCAL_LOOKUP}{source.id}:{'fact' if fact else 'text'}:{digest}"


async def local_lookups_current(
    session: AsyncSession, *, sources: set[str], subject_id: str, window_id: str,
    group_sources: frozenset[str] | None, policy: MemoryPolicy,
) -> bool:
    window = await session.get(Window, window_id, populate_existing=True)
    if not window or window.archived or policy.max_injected_memories <= 0:
        return False
    audience = await AudienceSnapshot.freeze(
        session, subject_id=subject_id, window_id=window_id, window_visibility=window.visibility,
        whole_group_source_ids=group_sources or frozenset(),
    )
    if not audience.allows_long_term_memory() or await has_open_purge(session, subject_id=subject_id):
        return False
    messages = {ref.split(":")[1] for ref in sources}
    facts = {ref.split(":")[1] for ref in sources if ":fact:" in ref}
    if window.visibility == "group_scope":
        if not messages.issubset(audience.whole_group_source_ids) or policy.shared_events != "enabled":
            return False
    elif window.subject_id != subject_id or window.visibility not in PRIVATE_VISIBILITIES:
        return False
    cutoff = utcnow() - timedelta(days=policy.max_retention_days)
    visible = select(Message).where(
        Message.id.in_(messages), Message.window_id.in_(audience.group_windows), active_message(),
        or_(user_in(window, subject_id), actor_delivered(window)),
    ).execution_options(populate_existing=True)
    checked: set[str] = set()
    if not policy.records_on_request and any(":text:" in ref for ref in sources):
        rows = await session.scalars(visible.where(Message.created_at >= cutoff))
        checked.update(_receipt(row) for row in rows)
    if facts:
        pairs = await session.execute(visible.add_columns(MemoryRow).join(
            MemoryRow, MemoryRow.source_message_id == Message.id,
        ).where(
            MemoryRow.source_message_id.in_(facts), MemoryRow.subject_id == subject_id,
            MemoryRow.source_window_id == Message.window_id, MemoryRow.source_visibility == window.visibility,
            MemoryRow.visibility == window.visibility, MemoryRow.origin == Origin.user_statement.value,
            MemoryRow.retracted.is_(False), MemoryRow.archived_at.is_(None),
            MemoryRow.created_at >= cutoff,
            MemoryRow.created_at >= utcnow() - func.make_interval(0, 0, 0, MemoryRow.retention_days),
        ))
        checked.update(_receipt(row, fact) for row, fact in pairs)
    return sources.issubset(checked)


def recall_topic(text: str) -> str:
    return re.sub(
        r"最早|最初|第一次|一开始|原话|原文|之前|上次|后来|哪次|说了什么|怎么说的?|"
        r"上周|周[一二三四五六日天]|前天|昨天|什么|怎样|那件事|"
        r"还记得|记不记得|请找一下|找一下|想知道|想看看?|看看|看一下|给我|那回|那时|当时|"
        r"我们|我|你|说过|提过|提到|聊过|关于|的",
        " ", text,
    ).strip(" ？，。?!：:")


def fact_query(text: str) -> tuple[str, Literal["current", "past"]] | None:
    text = _request_frame(text)
    if _asks_for_originals(text):
        return None
    if _SELF_PREFERENCE.search(text) and ("什么" in text or "哪" in text):
        if re.search(r"最后|现在|目前|确认", text):
            return "likes", "current"
        if re.search(r"以前|过去|曾经|原来", text):
            return "likes", "past"
    return None


async def current_fact_evidence(
    session: AsyncSession, *, memory: MemoryService, window: Window, slot: str,
    audience: AudienceSnapshot, current: AudienceSnapshot, record_log: bool = False,
) -> RecallResult:
    """Use the same conflict and validity rules for a focused question and a tool call."""
    cross = (
        window.visibility == "subject_private" and audience.revision == current.revision
        and audience.window_visibility == current.window_visibility == window.visibility
        and audience.window_id == current.window_id == window.id
        and audience.subject_id == current.subject_id == window.subject_id
        and audience.allows_long_term_memory() and current.allows_long_term_memory()
        and audience.cross_device_granted and current.cross_device_granted
    )

    def eligible(row: MemoryRow | MemoryEpisode) -> bool:
        # Preserve existing rules for non-message facts and local evidence.
        if not isinstance(row, MemoryRow) or not row.source_message_id or row.source_window_id == window.id:
            return True
        return (
            cross and row.subject_id == audience.subject_id and bool(row.source_window_id)
            and row.visibility == row.source_visibility == "subject_private"
            and row.origin == Origin.user_statement.value and row.slot == slot and bool(row.value)
        )

    limit = memory.policy.max_injected_memories
    if limit <= 0:
        return RecallResult()
    result = await memory.recall(
        subject_id=audience.subject_id, query=slot, fact_slot=slot,
        limit=limit if slot in _MULTI_FACT_SLOTS else 1,
        visibility_allow=visibility_set(audience) & visibility_set(current),
        trace_window_id=window.id, audience=current, source_filter=eligible, record_log=False,
    )
    borrowed = {
        hit.memory_id: hit for hit in result.hits
        if hit.fact_slot and hit.source_window_id and hit.source_window_id != window.id
    }
    if borrowed:
        projections = await _project_facts(
            session, memory=memory, window=window, slot=slot, audience=audience, current=current, hits=borrowed,
        )
        # Preserve rank, but never fall back to a rejected source's original text.
        result.hits = [
            projections[hit.memory_id] if hit.memory_id in borrowed else hit
            for hit in result.hits if hit.memory_id not in borrowed or hit.memory_id in projections
        ]
    # The trace must describe the values actually shown after source verification.
    return await memory._finish_recall(result, slot, window.id) if record_log else result


async def _project_facts(
    session: AsyncSession, *, memory: MemoryService, window: Window, slot: str,
    audience: AudienceSnapshot, current: AudienceSnapshot, hits: dict[str, MemoryHit],
) -> dict[str, MemoryHit]:
    """Project each borrowed value against its own source and the original permission."""
    if window.recovery_owner_subject_id or window.contact_unavailable:
        return {}
    now = utcnow()
    rows = await session.execute(
        select(MemoryRow.id, Window, Message.id, Message.text, MemoryRow.value, MemoryRow.consent_revision, ConsentRule)
        .select_from(Window)
        .join(Message, Message.window_id == Window.id)
        .join(MemoryRow, MemoryRow.source_message_id == Message.id)
        .join(ConsentRule, ConsentRule.subject_id == Window.subject_id)
        .join(Subject, Subject.id == Window.subject_id)
        .outerjoin(SessionPolicyRow, SessionPolicyRow.subject_id == Window.subject_id)
        .where(
            MemoryRow.id.in_(hits.keys()), MemoryRow.source_window_id == Window.id,
            MemoryRow.subject_id == audience.subject_id, MemoryRow.kind == "assertion", MemoryRow.slot == slot,
            MemoryRow.visibility == "subject_private", MemoryRow.source_visibility == "subject_private",
            MemoryRow.origin == Origin.user_statement.value, MemoryRow.retracted.is_(False),
            MemoryRow.archived_at.is_(None), memory._retained_memory(now),
            or_(MemoryRow.valid_from.is_(None), MemoryRow.valid_from <= now),
            or_(MemoryRow.valid_until.is_(None), MemoryRow.valid_until > now),
            Subject.merged_into.is_(None), ConsentRule.scope == "memory.cross_device", ConsentRule.granted.is_(True),
            ConsentRule.updated_at <= audience.frozen_at,
            or_(ConsentRule.valid_until.is_(None), ConsentRule.valid_until > utcnow()),
            func.coalesce(SessionPolicyRow.revision, 0) == current.revision,
            func.coalesce(SessionPolicyRow.mode, "per_window") == current.mode.value,
            Window.subject_id == audience.subject_id, Window.actor_id == window.actor_id,
            Window.persona_id == window.persona_id, Window.visibility == "subject_private",
            Window.archived.is_(False), Window.recovery_owner_subject_id.is_(None),
            Message.role == "user", Message.sender_subject_id == audience.subject_id,
            Message.origin == Origin.user_statement.value, Message.recovery_record_only.is_(False),
            active_message(),
        ).execution_options(populate_existing=True)
    )
    proofs = {}
    projected = {}
    for ident, source, message_id, text, value, revision, grant in rows:
        hit = hits[ident]
        if current.private and (
            source.id not in current.private.grants or not audience.private
            or audience.private.grants.get(source.id) != current.private.grants[source.id]
        ):
            continue
        if not value or source.contact_unavailable or source.id != hit.source_window_id:
            continue
        bindings = []
        for endpoint in (window, source):
            if endpoint.id not in proofs:
                proofs[endpoint.id] = await platform_proof(session, endpoint, audience.subject_id)
            proof = proofs[endpoint.id]
            if proof is None:
                break
            bindings.append((
                endpoint.id, endpoint.actor_id, endpoint.persona_id, endpoint.channel,
                endpoint.platform_account_ref, endpoint.platform_identity, proof,
            ))
        if len(bindings) != 2:
            continue
        # Keep previous one-item receipts valid while binding each value separately.
        basis = (
            audience.subject_id, current.revision, grant.id, grant.revision, bindings,
            *([current.private.grants[source.id]] if current.private else []),
            message_id, text, ident, revision, slot, value,
        )
        projection = f"{CURRENT_FACT_PREFIX}{slot}:{hashlib.sha256(repr(basis).encode()).hexdigest()}"
        projected[ident] = replace(
            hit, text=Candidate(slot, value).text(source_text=text),
            source_event_ids=[f"message:{message_id}", projection],
        )
    return projected


async def fact_projections_current(
    session: AsyncSession, *, subject_id: str, window_id: str, sources: Collection[str], policy: MemoryPolicy,
) -> bool:
    """Re-run the focused lookup for each borrowed fact before continuing or delivering."""
    window = await session.get(Window, window_id, populate_existing=True)
    if (
        not window or window.archived or window.subject_id != subject_id or window.visibility != "subject_private"
        or policy.records_on_request or policy.max_injected_memories <= 0
    ):
        return False
    current = await AudienceSnapshot.freeze(
        session, subject_id=subject_id, window_id=window_id, window_visibility=window.visibility,
    )
    if not current.allows_long_term_memory() or not current.cross_device_granted:
        return False
    memory = MemoryService(session, policy=policy)
    facts = {ref for ref in sources if ref.startswith(CURRENT_FACT_PREFIX)}
    slots = {ref.removeprefix(CURRENT_FACT_PREFIX).partition(":")[0] for ref in facts}
    if not slots or not slots.issubset(ALLOWED_SLOTS):
        return False
    verified = set()
    for slot in slots:
        result = await current_fact_evidence(
            session, memory=memory, window=window, slot=slot, audience=current, current=current,
        )
        for hit in result.hits:
            if (
                hit.fact_slot == slot and hit.source_window_id and hit.source_window_id != window_id
                and set(hit.source_event_ids).issubset(sources)
            ):
                verified.update(hit.source_event_ids)
    return facts.issubset(verified)


async def search_facts(
    session: AsyncSession,
    *, window: Window, subject_id: str, slot: str, mode: Literal["current", "past"],
    retention_days: int, group_source_ids: frozenset[str] = frozenset(),
    at: datetime | None = None,
    audience: AudienceSnapshot | None = None, policy: MemoryPolicy | None = None,
) -> OriginalSearch:
    now = utcnow()
    if (
        window.archived or await has_open_purge(session, subject_id=subject_id)
        or (window.visibility == "group_scope" and not group_source_ids)
        or (window.visibility != "group_scope"
            and (window.visibility not in PRIVATE_VISIBILITIES or window.subject_id != subject_id))
    ):
        return OriginalSearch("not_visible", [])
    eligible_windows = await approved_windows(session, window.id, group_source_ids)
    query = select(MemoryRow, Message).join(Message, Message.id == MemoryRow.source_message_id).where(
        MemoryRow.subject_id == subject_id, MemoryRow.slot == slot, MemoryRow.kind == "assertion",
        MemoryRow.origin == Origin.user_statement.value,
        MemoryRow.visibility == window.visibility, MemoryRow.source_visibility == window.visibility,
        MemoryRow.source_window_id == Message.window_id, Message.window_id.in_(eligible_windows), user_in(window, subject_id),
        MemoryRow.retracted.is_(False), MemoryRow.archived_at.is_(None), active_message(),
        MemoryRow.created_at >= now - timedelta(days=retention_days),
        MemoryRow.created_at >= now - func.make_interval(0, 0, 0, MemoryRow.retention_days),
    )
    if window.visibility == "group_scope":
        query = query.where(Message.id.in_(group_source_ids))
    if mode == "past" and at is None:
        query = query.where(MemoryRow.valid_until <= now)
    else:
        when = at if mode == "past" and at is not None else now
        query = query.where(
            MemoryRow.valid_from <= when,
            or_(MemoryRow.valid_until.is_(None), MemoryRow.valid_until > when),
        )
    limit = MAX_SOURCE_TURNS
    if policy and slot in _MULTI_FACT_SLOTS:
        limit = min(limit, policy.max_injected_memories)
        if limit <= 0:
            return OriginalSearch("not_visible", [])
    rows = (await session.execute(
        query.order_by(Message.created_at.desc(), Message.id).limit(limit)
    )).all()
    items = [{
        "memory_id": row.id, "message_id": source.id, "window_id": source.window_id,
        "role": "past_fact" if mode == "past" else "current_fact",
        "text": row.text, "value": row.value or "", "created_at": source.created_at.isoformat(),
    } for row, source in rows]
    local = OriginalSearch(
        "hit" if items else "no_match", items,
        local_receipts=tuple(_receipt(source, row) for row, source in rows),
    )
    # The turn must have authorized a current fact. A fresh grant alone cannot widen it.
    if (
        items or mode != "current" or window.visibility != "subject_private"
        or not audience or not audience.cross_device_granted or not audience.allows_long_term_memory()
        or not policy or policy.max_injected_memories <= 0 or policy.records_on_request
    ):
        return local
    current = await AudienceSnapshot.freeze(
        session, window_id=window.id, subject_id=subject_id, window_visibility=window.visibility,
    )
    if not current.cross_device_granted or not current.allows_long_term_memory():
        return local
    memory = MemoryService(session, policy=replace(
        policy, max_retention_days=min(retention_days, policy.max_retention_days),
    ))
    result = await current_fact_evidence(
        session, memory=memory, window=window, slot=slot, audience=audience, current=current,
    )
    borrowed = [
        hit for hit in result.hits
        if hit.fact_slot == slot and hit.source_window_id and hit.source_window_id != window.id
    ][:limit]
    if not borrowed:
        return local
    message, projection = borrowed[0].source_event_ids
    return OriginalSearch(
        "hit", [{"role": "current_fact", "text": hit.text} for hit in borrowed],
        fact_source=message, projection=projection,
        additional_fact_sources=tuple(ref for hit in borrowed[1:] for ref in hit.source_event_ids),
    )


def _passage(text: str, cues: tuple[str, ...], available: int) -> str:
    """Render an exact, marked span around a matching cue when a source cannot fit."""
    if len(text) <= available:
        return text
    folded = text.lower()
    position = next((pos for cue in cues if (pos := folded.find(cue.lower())) >= 0), 0)
    # Reserve space for the largest possible range label before choosing a span.
    total = len(text)
    width = available - len(f"（节选第{total}至{total}字，共{total}字）")
    if width <= 0:
        return "（原文未展开）"[:max(0, available)]
    start = max(0, min(position - width // 2, total - width))
    return f"（节选第{start + 1}至{start + width}字，共{total}字）{text[start:start + width]}"


def render_experience(result: OriginalSearch, *, budget_chars: int | None) -> str:
    if not result.items:
        # This lookup is anchored on a statement by the other speaker. A miss
        # does not supersede the independently verified dialogue in this window.
        return "按对方的陈述检索，没有找到补充记录。对话中直接可见的发言仍可核对。未命中不代表事情没有发生。"
    labels = {
        "user": "用户原话", "actor": "Ling 已发出的回复", "commitment": "承诺",
        "past_fact": "曾经有效的本人陈述", "current_fact": "目前有效的本人陈述",
    }
    lines = []
    for item in result.items:
        first = item.get("message_id") == result.first_message_id and result.first_message_id is not None
        label = "查到的最早本人原话" if first else labels[item["role"]]
        state = f"（状态 {item['state']}）" if "state" in item else ""
        when = f"{item['created_at']} " if "created_at" in item else ""
        lines.append(f"- {when}{label}{state}：")
    if budget_chars is None:
        return "\n".join(line + item["text"] for line, item in zip(lines, result.items, strict=True))
    # Share the caller's actual budget. Short records leave room for long ones.
    remaining = budget_chars - len("\n".join(lines))
    for count, i in enumerate(sorted(range(len(lines)), key=lambda i: len(result.items[i]["text"]))):
        part = _passage(result.items[i]["text"], result.cues, remaining // (len(lines) - count))
        lines[i] += part
        remaining -= len(part)
    return "\n".join(lines)


async def original_projection(
    session: AsyncSession, *, subject_id: str, window_id: str, message_id: str,
    group_sources: frozenset[str] | None, retention_days: int, now: datetime | None = None,
) -> str | None:
    """Bind one use of an exact quote to its speaker, text, route and permission."""
    window = await session.get(Window, window_id, populate_existing=True)
    if not window or window.archived or window.recovery_owner_subject_id:
        return None
    if group_sources is not None:
        if window.visibility != "group_scope" or message_id not in group_sources:
            return None
        actual = await session.scalar(select(Message.window_id).where(Message.id == message_id))
        if actual != window_id:
            reading = await AudienceSnapshot.freeze(
                session, subject_id=subject_id, window_id=window_id,
                window_visibility=window.visibility, whole_group_source_ids=group_sources,
            )
            if not actual or actual not in reading.group_windows or message_id not in reading.whole_group_source_ids:
                return None
            window = await session.get_one(Window, actual)
    elif window.subject_id != subject_id or window.visibility not in PRIVATE_VISIBILITIES:
        return None
    access = await session.get(SessionPolicyRow, subject_id, populate_existing=True)
    if access and access.mode == "sealed":
        return None
    proof = await platform_proof(session, window, subject_id)
    if proof is None or await has_open_purge(session, subject_id=subject_id):
        return None
    source = await session.scalar(
        select(Message).join(MemoryEpisode, MemoryEpisode.source_message_id == Message.id).where(
            Message.id == message_id, Message.window_id == window.id, user_in(window, subject_id),
            active_message(), Message.origin == Origin.user_statement.value,
            Message.recovery_record_only.is_(False), func.coalesce(func.cardinality(Message.context_sources), 0) == 0,
            Message.created_at > (now or utcnow()) - timedelta(days=retention_days),
            MemoryEpisode.subject_id == subject_id, MemoryEpisode.window_id == window.id,
            MemoryEpisode.turn_id == Message.turn_id, MemoryEpisode.source_visibility == window.visibility,
            MemoryEpisode.archived_at.is_(None),
            select(Subject.id).where(Subject.id == subject_id, Subject.merged_into.is_(None)).exists(),
        ).execution_options(populate_existing=True)
    )
    if not source or await has_forward_preview(session, window, source):
        return None
    basis = (
        subject_id, window.id, window.actor_id, window.persona_id, window.visibility, window.channel,
        window.platform_account_ref, window.platform_identity, proof, access.revision if access else 0,
        source.sender_subject_id, source.turn_id, source.created_at, source.text,
    )
    return f"gist_original:{source.id}:{hashlib.sha256(repr(basis).encode()).hexdigest()}"


def _paired_cues(topic: str) -> list[str] | None:
    """None keeps the single-cue path. An ambiguous pair cannot unlock a quote."""
    topic = re.sub(r"^(?:那天|那次|那晚)?\s*[说谈聊讲提][到起]", "", topic)
    topic = re.sub(r"\s+是\s*$", "", _QUOTE_INSTRUCTIONS.sub(" ", topic)).strip()
    # 和 can belong to a name (和平广场, 颐和园). Only split between two usable cues.
    joins = [
        m for m in re.finditer(r"以及|还有|(?<![与和、])和|与|、", topic)
        if m.start() >= 2 and len(topic) - m.end() >= 2
    ]
    if not joins:
        return None
    if len(joins) != 1:
        return []
    left, right = topic[:joins[0].start()].strip(), topic[joins[0].end():].strip()
    if left in right or right in left or not all(re.fullmatch(r"[一-鿿]{2,12}", part) for part in (left, right)):
        return []
    return [left, right]


def _interrupted_cue(topic: str) -> str | None:
    """Recognize a short, interrupted phrase without treating a shared noun as a quote."""
    runs = re.findall(r"[\u4e00-\u9fff]{2,}|[a-zA-Z0-9_]{2,}", topic)
    if len(runs) != 1 or not re.fullmatch(r"[\u4e00-\u9fff]{4,12}", runs[0]):
        return None
    cue = runs[0]
    # A shared prefix cannot justify reading back the whole message. Keep
    # both sides intact, allowing one brief interruption within the clause.
    gap = "[，,、 ]?[一-鿿]{0,3}"
    forms = [cue[:i] + gap + cue[i:] for i in range(2, len(cue) - 1)]
    # Motion verbs can take a measured complement instead of the generic
    # object 路. Require both a distance or duration and a direction.
    if len(cue) == 4 and cue[2] in "走跑绕赶" and cue[3] == "路":
        forms.append(
            cue[:2] + gap + cue[2]
            + "(了|过)?[0-9一二三四五六七八九十百半两]+(分钟|小时|公里|千米|米|里)(去|到|才|从|回|往|来)"
        )
    return "|".join(forms)


async def search_originals(
    session: AsyncSession,
    *,
    window: Window,
    subject_id: str,
    query: str,
    retention_days: int,
    group_source_ids: frozenset[str] = frozenset(),
    since: datetime | None = None,
    before: datetime | None = None,
    earliest: bool = False,
    anchor_only: bool = False,
    current_turn_id: str | None = None,
    now: datetime | None = None,
) -> OriginalSearch:
    now = now or utcnow()
    cutoff = now - timedelta(days=retention_days)
    if (
        window.archived or await has_open_purge(session, subject_id=subject_id)
        or (window.visibility == "group_scope" and not group_source_ids)
        or (window.visibility != "group_scope"
            and (window.visibility not in PRIVATE_VISIBILITIES or window.subject_id != subject_id))
    ):
        return OriginalSearch("not_visible", [])
    eligible_windows = await approved_windows(session, window.id, group_source_ids)
    base = select(Message).where(
        Message.window_id.in_(eligible_windows), user_in(window, subject_id), active_message(),
        Message.created_at >= max(cutoff, since) if since else Message.created_at >= cutoff,
        Message.created_at < (before or now),
    )
    if window.visibility == "group_scope":
        base = base.where(Message.id.in_(group_source_ids))
    if current_turn_id is not None:
        base = base.where(Message.turn_id.is_distinct_from(current_turn_id))
    topic = recall_topic(lookup_cue(query))
    private_quote = anchor_only and window.visibility in PRIVATE_VISIBILITIES
    pair = _paired_cues(topic) if private_quote else None
    if anchor_only:
        topic = _QUOTE_INSTRUCTIONS.sub(" ", topic)
    if pair == []:
        return OriginalSearch("no_match", [])
    terms = pair or sorted(_topic_tokens(topic), key=lambda term: (-len(term), term))[:12]
    rank: ColumnElement[int] = literal(0)
    interrupted = _interrupted_cue(topic) if private_quote and not pair else None
    required = ((2 if anchor_only else 1) * len(terms) + 2) // 3
    if pair:
        # The two literal cues must share a sentence in one visible source.
        left, right = pair
        gap = r"[^。！？；.!?;\n\r]*"
        base = base.where(Message.text.regexp_match(f"{left}{gap}{right}|{right}{gap}{left}"))
    elif terms:
        matches = [Message.text.icontains(term, autoescape=True) for term in terms]
        for match in matches:
            rank += case((match, 1), else_=0)
        matched = rank >= required
        if not anchor_only and (action := requested_action(query)):
            # A request about “牵手这件事” can refer to “牵我的手”.
            # Still require an actual message, in this speaker's permitted scope.
            matched = or_(matched, func.replace(Message.text, "我的", "").contains(action, autoescape=True))
        if interrupted:
            complete = Message.text.regexp_match(interrupted)
            # For two short words a two-thirds bigram score can miss the
            # entire end of the cue. Longer phrases still support paraphrase.
            matched = complete if len(terms) <= 3 else or_(matched, complete)
        base = base.where(matched)
    indexed = base.join(MemoryEpisode, MemoryEpisode.source_message_id == Message.id).where(
        MemoryEpisode.subject_id == subject_id, MemoryEpisode.window_id == Message.window_id,
        MemoryEpisode.source_visibility == window.visibility,
        MemoryEpisode.archived_at.is_(None),
    )
    ordered = Message.sequence.asc() if earliest else Message.sequence.desc()
    ordering: tuple = (ordered, rank.desc()) if earliest and not anchor_only else (rank.desc(), ordered)
    if len(eligible_windows) > 1:
        at = func.coalesce(Message.platform_event_at, Message.created_at)
        stable = (at.asc() if earliest else at.desc(), Message.window_id, ordered, Message.id)
        ordering = (*stable, rank.desc()) if earliest and not anchor_only else (rank.desc(), *stable)
    if interrupted:
        matches_by_id = (await session.execute(
            indexed.add_columns(rank).order_by(*ordering).limit(2)
        )).all()
        # A looser wording match has no authority to choose between sources.
        if len(matches_by_id) > 1 and matches_by_id[0][1] < required:
            return OriginalSearch("no_match", [])
        anchor = matches_by_id[0][0] if matches_by_id else None
    else:
        anchor = await session.scalar(indexed.order_by(*ordering).limit(1))
    if anchor_only:
        # Require an indexed, verifiable source even when only a passage fits.
        if not terms or not anchor or anchor.recovery_record_only:
            return OriginalSearch("no_match", [])
        matched_text = anchor.text
        projection = await original_projection(
            session, subject_id=subject_id, window_id=window.id, message_id=anchor.id,
            group_sources=group_source_ids if window.visibility == "group_scope" else None,
            retention_days=retention_days, now=now,
        )
        if not projection or anchor.text != matched_text:
            return OriginalSearch("not_visible", [])
        return OriginalSearch(
            "hit", evidence_items([anchor], []), anchor.id if earliest else None, projection,
            cues=tuple(terms),
        )
    indexed_anchor = anchor is not None
    if anchor is None:
        anchor = await session.scalar(base.order_by(*ordering).limit(1))
        if anchor is None:
            return OriginalSearch("no_match", [])
    origin = window if anchor.window_id == window.id else await session.get_one(Window, anchor.window_id)
    rows, commitments = await related_evidence(
        session, subject_id=subject_id, window=origin, anchor=anchor, cutoff=cutoff,
        group_source_ids=group_source_ids,
    )
    if not indexed_anchor and not commitments:
        return OriginalSearch("not_extracted", [])
    return OriginalSearch(
        "hit", evidence_items(rows, commitments), anchor.id if earliest else None,
        cues=tuple(terms), local_receipts=tuple(_receipt(row) for row in rows),
    )
