"""Bounded retrieval and ranking of assertion and episode evidence."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Container
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import zip_longest
from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, and_, case, func, literal, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import Origin, Visibility
from ling.domains.memory.entities import EntityService, query_names
from ling.domains.memory.evidence import _jaccard, _query_like_tokens, _tokens, wants_history
from ling.domains.memory.recall_query import (
    asks_how_to_address_speaker,
    has_progress_topic,
    has_question_cue,
    is_progress_update,
    needs_recent_topic,
    other_person_anchor,
    question_body,
    requested_action,
    speaker_request,
)
from ling.domains.memory_sources import ACTOR_IMPRESSION_SLOT
from ling.infra.models import MemoryEntityRow, MemoryEpisode, MemoryRow, User, Window

if TYPE_CHECKING:
    from ling.domains.memory.service import MemoryAudience, MemoryService

_PROCEDURE_SOURCE_SLOT = "knowledge_procedure"


@dataclass
class RecallPathCounts:
    recent: int = 0
    hot: int = 0
    keyword: int = 0
    entity: int = 0
    union_total: int = 0


@dataclass
class RecallDiagnostics:
    assertion_paths: RecallPathCounts = field(default_factory=RecallPathCounts)
    episode_fetched: int = 0
    episode_deduped: int = 0
    gist_candidates: int = 0
    recent_candidates: int = 0
    filtered_out: int = 0
    absolute_gate_rejected: int = 0
    relative_floor_rejected: int = 0
    budget_truncated: int = 0


@dataclass(frozen=True)
class RawSignals:
    bm25: float
    cosine: float | None
    entity_hit: bool
    rerank: float | None = None

    def as_dict(self) -> dict[str, float | bool | None]:
        return {"bm25": self.bm25, "cosine": self.cosine, "rerank": self.rerank, "entity_hit": self.entity_hit}


@dataclass(frozen=True)
class MemoryHit:
    memory_id: str
    kind: str
    text: str
    origin: Origin
    visibility: Visibility
    confidence: float
    source_event_ids: list[str]
    score: float
    valid_until: datetime | None
    turn_id: str | None = None
    source_window_id: str | None = None
    fact_slot: str | None = None
    raw_signals: dict[str, float | bool | None] | None = None
    has_archive: bool = False


@dataclass
class RecallResult:
    hits: list[MemoryHit] = field(default_factory=list)
    filtered_out: int = 0
    strategy: str = "fulltext+structured"
    diagnostics: RecallDiagnostics = field(default_factory=RecallDiagnostics)


def _assertion_hit(row: MemoryRow, score: float, signals: RawSignals | None = None) -> MemoryHit:
    kind = row.kind
    text = row.text
    refs = list(row.source_event_ids or [])
    if row.import_key:
        from ling.domains.memory.archive_gists import source_reference

        # External archive identifiers (including account numbers) belong in
        # the library, not in context metadata or the model request.
        refs = [source_reference(row)]
        if (row.import_source or {}).get("sayability") == "indirect":
            text = "旧插件记录（只可间接提及，不可当作原话或当前约定）：" + text
    if row.slot == ACTOR_IMPRESSION_SLOT:
        kind = "impression"
    elif kind == "procedure" and row.slot != _PROCEDURE_SOURCE_SLOT:
        kind = "procedure_note"
    return MemoryHit(
        memory_id=row.id,
        raw_signals=signals.as_dict() if signals else None,
        kind=kind,
        text=text,
        origin=Origin(row.origin),
        visibility=Visibility(row.visibility),
        confidence=float(row.confidence),
        source_event_ids=refs,
        score=round(score, 6),
        valid_until=row.valid_until,
        turn_id=row.turn_id if row.origin == Origin.user_statement.value or kind == "impression" else None,
        source_window_id=row.source_window_id,
        fact_slot=row.slot if row.source_message_id else None,
    )


def _tokenize(text: str) -> set[str]:
    """中英文混合分词：英文按词，中文按 2-gram。够用且可解释。"""
    lowered = text.lower()
    tokens: set[str] = set(re.findall(r"[a-z0-9_]{2,}", lowered))
    cjk = re.sub(r"[^\u4e00-\u9fff]", "", lowered)
    for i in range(len(cjk) - 1):
        tokens.add(cjk[i : i + 2])
    if len(cjk) == 1:
        tokens.add(cjk)
    return tokens


_RECALL_FILLER = re.compile(
    r"上次说过|之前说过|你还记得|你记得|还记得|我跟你说过|"
    r"是什么|怎么样|为什么|有什么|什么时候|什么|怎么|如何|请问|告诉我|"
    r"今天|明天|昨天|刚才|以前|之前|原来|后来|过去|上次|当时|现在|用户|我|你|"
    r"\b(?:the|is|are|what|when|where|how|do|you|my|did|about)\b",
    re.IGNORECASE,
)
_PROCEDURE_QUERY = re.compile(
    r"做法|步骤|手册|工序|流程|规则|指南|通常.*(?:怎么|如何|哪)|\b(?:procedure|instructions|steps)\b",
    re.IGNORECASE,
)
_EXPLICIT_RECALL = re.compile(r"记得|提过|说过|原文|原话|上次|那家公司|名字是什么|叫什么名字")
_ADDRESS_TERMS = ("叫我", "喊我", "称呼我", "被叫", "被喊", "被称呼")
_QUERY_CLAUSES = re.compile(r"[^\n，,。.!！;；?？]+[?？]?")


def _topic_tokens(text: str) -> set[str]:
    """Keep topic terms when conversational scaffolding would be the only match."""
    return {
        token for token in _query_like_tokens(_RECALL_FILLER.sub(" ", text))
        if len(token) >= 2 and token not in {"的那", "的这", "说的"}
    }


_CONFIRMATION = re.compile(r"是不是|是否|对不对|有没有|[吗嘛吧][?？。 ]*$")
_CONFIRM_FILLER = re.compile(r"是不是|是否|对不对|有没有|(?:跟|和|与)我是?|我对|[那这](?:边|份|个|件|座|家)")
_COMBINED_MATERIAL = re.compile(
    r"\s*(?:请|麻烦)?(?:你)?(?:帮我)?(?:把|将)(.+?)(?:一起|都|分别)?"
    r"(?:带上|写进|写入|写成|编成|编进|放进|用在|用上|加到|加入)"
)
_CONJUNCTION = re.compile("以及|和|与|、")
_WHICH_ITEM = re.compile(r"([\u4e00-\u9fff]+)的(?:是)?哪一?[\u4e00-\u9fff]([\u4e00-\u9fff]+)")
_TOGETHER = re.compile(r"(?:咱|我)(?:们俩?|俩)|一起|一同|共同|合作")


def _item_descriptions(query: str) -> list[tuple[str, str]]:
    # In “一起挑中的是哪本书”, the classifier hides a one-character noun
    # from bigram matching. Keep the action and its object as a pair.
    pairs = []
    for clause in _QUERY_CLAUSES.finditer(speaker_request(query)):
        match = _WHICH_ITEM.fullmatch(question_body(clause[0]))
        if match and len(action := _TOGETHER.sub("", match[1])) >= 2:
            pairs.append((action, match[2]))
    return pairs


def _describes_item(text: str, descriptions: list[tuple[str, str]]) -> bool:
    for clause in _QUERY_CLAUSES.finditer(text):
        line = _TOGETHER.sub("", clause[0])
        for action, item in descriptions:
            if item in line.partition(action)[2]:
                return True
    return False


def _query_topics(query: str, *, explicit: bool) -> list[set[str]]:
    # Locate questions and requests outside supplied lines. Read their terms
    # from the same offsets in the original, which may name a title in quotes.
    request = speaker_request(query)
    # Confirmation questions often have no question mark. Drop their framing
    # only from the lexical query, keeping each clause's own subject matter.
    if _CONFIRMATION.search(request):
        parts = [
            terms
            for sentence in re.finditer(r"[^\n。.!！;；?？]+[?？]?", request)
            if _CONFIRMATION.search(sentence[0]) or has_question_cue(sentence[0])
            for part in _QUERY_CLAUSES.finditer(request, *sentence.span())
            if (terms := _topic_tokens(_CONFIRM_FILLER.sub(" ", question_body(query[part.start():part.end()]))))
        ]
        if parts:
            return parts
    if not explicit:
        questions = [
            terms
            for part in _QUERY_CLAUSES.finditer(request)
            if has_question_cue(part[0]) and (terms := _topic_tokens(question_body(query[part.start():part.end()])))
        ]
        if questions:
            return questions
        # “把 A 和 B 写进…” names two inputs. Score their combined terms without
        # the framing prose, retaining the ordinary relevance and visibility checks.
        for clause in _QUERY_CLAUSES.finditer(request):
            materials = _COMBINED_MATERIAL.match(request, *clause.span())
            if not materials:
                continue
            # Quoted titles remain valid subjects. Only the request and
            # its conjunction need to come from the current speaker.
            start, end = materials.span(1)
            topics = []
            for joiner in _CONJUNCTION.finditer(request, start, end):
                topics.append(_topic_tokens(query[start:joiner.start()]))
                start = joiner.end()
            if topics and all(topics) and (last := _topic_tokens(query[start:end])):
                return [_topic_tokens(query), last.union(*topics)]
    return [_topic_tokens(question_body(query) if query.rstrip().endswith(("?", "？")) else query)]


def _word_match(text: str, topics: list[set[str]], *, explicit: bool) -> bool:
    document_terms = _tokenize(text)
    for query_terms in topics:
        count = len(query_terms.intersection(document_terms))
        if count > 0 and (explicit or count * 3 >= len(query_terms)):
            return True
    return False


# BM25 参数（k1/b 取通用默认值；中文 2-gram 下表现稳定）
_BM25_K1 = 1.5
_BM25_B = 0.75
# 时间衰减半衰期（天）：越久远的记忆排序越靠后，但不影响"是否可见"
_RECENCY_HALF_LIFE_DAYS = 120.0


def _bm25_scores(query: str, docs: list[tuple[str, str]]) -> dict[str, float]:
    """计算 BM25 分数。

    ``docs`` 是 (memory_id, text) 列表。BM25 比裸 Jaccard 更合理：
    - 词频饱和（k1）：同一词出现 10 次不会比出现 2 次相关 5 倍
    - 长度归一（b）：长记忆不会因为更长就天然得分更高
    - IDF：区分度高的词权重更大

    参考资料：mem0 的 keyword_search + normalize_bm25 融合策略。
    """
    query_tokens = _tokenize(query)
    if not query_tokens or not docs:
        return {}
    tokenized: dict[str, list[str]] = {}
    for mem_id, text in docs:
        tokenized[mem_id] = list(_tokenize(text))
    total_docs = len(tokenized)
    avg_len = sum(len(t) for t in tokenized.values()) / max(1, total_docs)

    # 文档频率
    df: dict[str, int] = {}
    for tokens in tokenized.values():
        for token in set(tokens):
            df[token] = df.get(token, 0) + 1

    scores: dict[str, float] = {}
    for mem_id, tokens in tokenized.items():
        if not tokens:
            scores[mem_id] = 0.0
            continue
        tf: dict[str, int] = {}
        for token in tokens:
            tf[token] = tf.get(token, 0) + 1
        doc_len = len(tokens)
        score = 0.0
        for token in query_tokens:
            freq = tf.get(token, 0)
            if freq == 0:
                continue
            idf = math.log(1 + (total_docs - df.get(token, 0) + 0.5) / (df.get(token, 0) + 0.5))
            denom = freq + _BM25_K1 * (1 - _BM25_B + _BM25_B * doc_len / max(1e-9, avg_len))
            score += idf * (freq * (_BM25_K1 + 1)) / max(1e-9, denom)
        scores[mem_id] = score
    return scores


# 相关性下限（相对）：RRF 分数没有绝对标度，不能用固定阈值，
# 所以按"与第一名的比例"过滤。低于这个比例说明它只是凑数，
# 塞进证据车道会让角色提起不相关的事。
# 取 0.35：真实数据上第一名与噪声的差距通常远大于此。
RELATIVE_SCORE_FLOOR = 0.35

# 精排只作用于前 N 条：重排 API 比 embedding 贵且慢
RERANK_TOP_N = 20

# 一次检索最多**同步补**几条向量。
#
# 为什么需要上限：补向量要调外部 embedding API。积压 500 条时，一次召回
# 会串行打 500 次 HTTP，用户等的是这条回复——这是最坏的性能悬崖。
# 超出的留给后台 `embedding.backfill` 预计算。
#
# 8 是经验初值：正常积压远小于此，真积压时宁可这次语义路不完整，
# 也不要把回复拖死。
MAX_LAZY_EMBEDS = 8


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


# RRF 常数：60 是检索文献里的常用取值（Cormack et al.）。
# 越大则各路排名越平均，越小则越偏向"某一路的第一名"。
RRF_K = 60


def _rank_map(rows: list, *, key) -> dict:  # noqa: ANN001
    """按 key 排序后给出 1-based 名次；同分项共享名次，ID 只作稳定排序。"""
    ordered = sorted(rows, key=lambda row: (key(row), row.id))
    ranks: dict = {}
    previous_score = None
    rank = 0
    for index, row in enumerate(ordered):
        score = key(row)
        if index == 0 or score != previous_score:
            rank = index + 1
            previous_score = score
        ranks[row.id] = rank
    return ranks


def _mmr_filter(rows: list, tokens_of, *, max_similarity: float = 0.7) -> list:  # noqa: ANN001
    """贪心近重复抑制：与已选项相似度超阈值的后来者被丢弃。

    不做完整 MMR（那要连续优化相关性/多样性权重），只做"去重"这一步——
    实测这一步就足以解决"证据车道被近似重复占满"的问题，
    而且不会因为多样性惩罚把高相关记忆排到后面。
    """
    kept: list = []
    kept_tokens: list[set[str]] = []
    for row in rows:
        cur = tokens_of(row)
        if cur and any(
            _jaccard(cur, prev) >= max_similarity for prev in kept_tokens if prev
        ):
            continue
        kept.append(row)
        kept_tokens.append(cur)
    return kept


def _recency_factor(
    created_at: datetime | None,
    now: datetime,
    half_life_days: float | None = None,
) -> float:
    """时间衰减因子（0.5 ~ 1.0）。新记忆略占优，但不会让旧的重要事实消失。"""
    if created_at is None:
        return 0.8
    created = created_at if created_at.tzinfo else created_at.replace(tzinfo=UTC)
    age_days = max(0.0, (now - created).total_seconds() / 86400.0)
    # 半衰期衰减，但下限 0.5：旧记忆仍然可被检索到
    half_life = half_life_days or _RECENCY_HALF_LIFE_DAYS
    return max(0.5, 0.5 ** (age_days / half_life))


def _score(query_tokens: set[str], text: str, confidence: float) -> float:
    """保留给单条调用的简化打分（BM25 语料级打分见 ``_bm25_scores``）。"""
    if not query_tokens:
        return 0.0
    doc_tokens = _tokenize(text)
    if not doc_tokens:
        return 0.0
    overlap = len(query_tokens & doc_tokens)
    if overlap == 0:
        return 0.0
    jaccard = overlap / len(query_tokens | doc_tokens)
    return round(jaccard * (0.5 + 0.5 * confidence), 6)


# Kept for callers that size legacy recall fixtures against the original cutoff.
RECALL_CANDIDATE_LIMIT = 500
_RECENT_LIMIT = 200
_HOT_LIMIT = 150
_KEYWORD_LIMIT = 150
_ENTITY_LIMIT = 100
_EPISODE_LIMIT = 200
_KEYWORD_QUERY_TERMS = 24
_CURRENT_FACT_CANDIDATE_LIMIT = 32
# Cosine is used on the semantic lane before rank fusion. This is an initial
# admission threshold and can be revisited using the deployed embedding model.
_MIN_SEMANTIC_SIMILARITY = 0.6
_MIN_RERANK_RELEVANCE = 0.5

# 精排批里给情节保留的固定名额（≈ rerank_top_n 的 1/4，至少 1 条）。
# 缺了它，情节在断言候选满员时一次都进不了重排器：`scored` 的构造顺序是
# "先全部断言（按融合分降序）、再按 id 追加情节"，情节永远排在尾部，
# 直接取 `hits[:top_n]` 就把它整批切掉了（A6）。
_RERANK_EPISODE_QUOTA_DIVISOR = 4


def _rerank_batch(hits: list, top_n: int) -> tuple[list, list]:
    """选出要送进重排器的 ``top_n`` 条「头部」，其余作为尾部原样返回。

    不能直接用 ``hits[:top_n]``：情节永远排在列表尾部（见上面配额的注释），
    断言一多（≥ ``rerank_top_n``）就再也轮不到它。
    所以从 top_n 里切出固定名额给情节，剩下才按原顺序取断言。
    """
    if top_n >= len(hits):
        return list(hits), []
    quota = max(1, top_n // _RERANK_EPISODE_QUOTA_DIVISOR)
    episodes = [h for h in hits if h.kind == "episode"]
    assertions = [h for h in hits if h.kind != "episode"]
    ep_slot = min(len(episodes), quota)
    head = assertions[: top_n - ep_slot] + episodes[:ep_slot]
    taken = {h.memory_id for h in head}
    tail = [h for h in hits if h.memory_id not in taken]
    return head, tail



def _entity_links(entity_ids: list[str], record_type: str):
    return select(MemoryEntityRow.memory_id).where(
        MemoryEntityRow.entity_id.in_(entity_ids), MemoryEntityRow.record_type == record_type,
    )


def audience_predicate(
    model: type[MemoryRow] | type[MemoryEpisode], audience: MemoryAudience | None,
) -> ColumnElement[bool]:
    """Owner previews may aggregate records, but have no window-private grant."""
    if audience is None:
        return (model.visibility != "window_private") & (model.source_visibility != "window_private")
    return audience.episode_predicate() if model is MemoryEpisode else audience.memory_row_predicate()


def visible_to_audience(
    row: MemoryRow | MemoryEpisode, audience: MemoryAudience | None, *,
    subjects: set[str], allowed: set[str], deleted: Container[object],
) -> bool:
    """The caller's unflushed edits can narrow, but never extend, SQL visibility."""
    if row in deleted or row.archived_at is not None or (isinstance(row, MemoryRow) and row.retracted):
        return False
    if row.subject_id not in subjects or row.visibility not in allowed:
        return False
    if audience is None:
        return "window_private" not in (row.visibility, row.source_visibility)
    if isinstance(row, MemoryEpisode):
        return audience.episode_visible(row)
    return audience.memory_row_visible(row)


async def _assertion_candidates(
    service: MemoryService, subjects: set[str], now: datetime, allowed: set[str],
    audience: MemoryAudience | None, include_history: bool, terms: set[str], entity_ids: list[str],
    counts: RecallPathCounts, *, action: str | None,
) -> list[MemoryRow]:
    from ling.domains.memory.service import active_source

    # All paths must rank the same authorized rows. Materialize only the
    # columns needed to rank, then fetch the text of the bounded union by id.
    # Keeping the source test inside each LIMIT used to re-plan the complete
    # source, audience and provenance checks up to four times per prompt.
    owner = next(iter(subjects)) if len(subjects) == 1 else None
    eligible = MemoryRow.visibility.in_(allowed) & service._retained_memory(now)
    if not include_history:
        eligible = eligible & or_(MemoryRow.valid_until.is_(None), MemoryRow.valid_until > now)
    relevance: ColumnElement[int] = literal(0)
    for word in sorted(terms, key=lambda term: (-len(term), term))[:_KEYWORD_QUERY_TERMS]:
        relevance += case((MemoryRow.text.icontains(word, autoescape=True), 1), else_=0)
    if action:
        # Match abbreviated requests without dropping conditions from their original text.
        same_action = and_(
            MemoryRow.slot == "boundary",
            func.replace(MemoryRow.value, "我的", "").contains(action, autoescape=True),
        )
        relevance += case((same_action, 1), else_=0)
    base = select(
        MemoryRow.id, MemoryRow.updated_at, MemoryRow.access_count, MemoryRow.last_injected_at,
        eligible.label("eligible"), relevance.label("relevance"),
    ).where(
        MemoryRow.subject_id.in_(subjects), MemoryRow.retracted.is_(False),
        MemoryRow.archived_at.is_(None), active_source(MemoryRow, scoped_subject_id=owner),
        or_(MemoryRow.valid_from.is_(None), MemoryRow.valid_from <= now),
        audience_predicate(MemoryRow, audience),
    )
    if audience is not None and service.policy.records_on_request:
        base = base.where(or_(MemoryRow.source_message_id.is_(None), MemoryRow.source_window_id == audience.window_id))
    pool = base.cte("authorized_memories").prefix_with("MATERIALIZED").c
    recent = (pool.updated_at.desc(), pool.id.asc())

    def ranked(index, order, limit):
        return select(
            pool.id, literal(index).label("path"), func.row_number().over(order_by=order).label("position"),
        ).order_by(*order).limit(limit)

    # Preserve the recent-pool rejection count and each path's local ordering.
    names = ("recent", "hot", "keyword", "entity")
    paths = [
        ranked(0, recent, _RECENT_LIMIT),
        ranked(1, (pool.access_count.desc(), pool.last_injected_at.desc().nulls_last(), *recent), _HOT_LIMIT)
        .where(pool.eligible, pool.access_count > 0),
    ]
    if terms or action:
        paths.append(ranked(2, (pool.relevance.desc(), *recent), _KEYWORD_LIMIT).where(pool.eligible, pool.relevance > 0))
    if entity_ids:
        paths.append(ranked(3, recent, _ENTITY_LIMIT).where(
            pool.eligible, pool.id.in_(_entity_links(entity_ids, "memory")),
        ))
    choices = union_all(*paths).subquery()
    session = service._session
    # A read-only preview suppresses autoflush. Refreshing those objects would
    # discard an in-flight restriction. Keep the SQL ranks and apply the local
    # view of these rows at the second gate, refreshing every other candidate.
    pending = {} if session.autoflush else {
        row.id: row for row in (*session.dirty, *session.deleted) if isinstance(row, MemoryRow)
    }
    match = choices.c.id == MemoryRow.id
    if pending:
        match = match & MemoryRow.id.not_in(pending.keys())
    result = await session.execute(
        select(MemoryRow, choices.c.path, choices.c.id).select_from(choices)
        .join(MemoryRow, match, isouter=bool(pending))
        .order_by(choices.c.path, choices.c.position).execution_options(populate_existing=True)
    )
    unique: dict[str, MemoryRow] = {}
    sizes = [0] * len(names)
    for row, path, key in result:
        sizes[path] += 1
        unique[key] = row if row is not None else pending[key]
    for name, size in zip(names, sizes, strict=True):
        setattr(counts, name, size)
    counts.union_total = len(unique)
    return list(unique.values())


async def _linked_ids(
    session: AsyncSession, entity_ids: list[str], record_type: str, candidates: list,
) -> set[str]:
    if not candidates or not entity_ids:
        return set()
    return set(await session.scalars(_entity_links(entity_ids, record_type).where(
        MemoryEntityRow.memory_id.in_([row.id for row in candidates]),
    ).distinct()))


async def _procedure_matches(
    session: AsyncSession, query: str, rows: list[MemoryRow], subject_ids: set[str],
) -> set[str]:
    if not _PROCEDURE_QUERY.search(query):
        return set()
    procedures = [row for row in rows if row.slot == _PROCEDURE_SOURCE_SLOT and row.value]
    if not procedures:
        return set()
    from ling.domains.knowledge.service import KnowledgeService

    sources = await KnowledgeService(session).procedure_sources(
        item_ids={row.value for row in procedures if row.value}, subject_ids=subject_ids,
    )
    query_text = query.casefold()
    query_terms = _topic_tokens(query)
    return {
        row.id for row in procedures if row.value and (source := sources.get(row.value)) and (
            source.topic.casefold() in query_text or len(_topic_tokens(source.topic) & query_terms) >= 2
        )
    }


def _ranked_hits(
    rows: list, *, episodes: bool, query: str, topics: list[set[str]], explicit: bool,
    entity_hits: set[str], procedures: set[str], vectors: dict[str, float], now: datetime,
    half_life: float, can_rerank: bool, admitted: set[str],
) -> list[MemoryHit]:
    texts = {row.id: row.summary if episodes else row.text for row in rows}
    bm25 = _bm25_scores(query, list(texts.items()))
    descriptions = [] if explicit else _item_descriptions(query)
    for row in rows:
        if (
            _word_match(texts[row.id], topics, explicit=explicit)
            or (descriptions and _describes_item(texts[row.id], descriptions))
            or row.id in entity_hits or row.id in procedures
            or vectors.get(row.id, 0.0) >= _MIN_SEMANTIC_SIMILARITY
        ):
            admitted.add(row.id)
    pool = [row for row in rows if can_rerank or row.id in admitted]
    ranks = [
        _rank_map(pool, key=lambda row: -bm25.get(row.id, 0.0)),
        _rank_map(pool, key=lambda row: -_recency_factor(
            row.occurred_at if episodes else row.created_at, now, half_life,
        )),
        _rank_map([r for r in pool if r.id in entity_hits], key=lambda _: 0),
        _rank_map([r for r in pool if vectors.get(r.id, 0.0) >= _MIN_SEMANTIC_SIMILARITY],
                  key=lambda row: -vectors[row.id]),
    ]
    if not episodes:
        ranks.append(_rank_map(pool, key=lambda row: -(
            float(row.confidence) * (1.0 + math.log1p(int(row.access_count or 0)))
        )))
    hits = []
    for row in pool:
        terms = [1.0 / (RRF_K + ranking[row.id]) for ranking in ranks if row.id in ranking]
        score = sum(terms) / len(terms)
        signals = RawSignals(bm25.get(row.id, 0.0), vectors.get(row.id), row.id in entity_hits)
        if episodes:
            hits.append(MemoryHit(
                memory_id=row.id, kind="episode", text=row.summary, origin=Origin(row.origin),
                visibility=Visibility(row.visibility), confidence=1.0, score=round(score, 6),
                source_event_ids=list(row.source_event_ids or []), valid_until=None,
                turn_id=row.turn_id, source_window_id=row.window_id, raw_signals=signals.as_dict(),
            ))
        else:
            hits.append(_assertion_hit(row, score, signals))
    return hits


def _episode_clusters(episodes: list[MemoryEpisode]) -> dict[str, str]:
    """Connected components allow a summary match and a source match to bridge two clusters."""
    parents = {ep.id: ep.id for ep in episodes}

    def root(key: str) -> str:
        while parents[key] != key:
            parents[key] = parents[parents[key]]
            key = parents[key]
        return key

    summaries: dict[tuple[str, str, str, str], str] = {}
    sources: dict[frozenset[str], str] = {}
    for ep in episodes:
        summary = " ".join(ep.summary.casefold().split())
        key = (ep.subject_id, ep.visibility, ep.source_visibility, summary)
        parents[root(ep.id)] = root(summaries.setdefault(key, ep.id))
        event_ids = frozenset(ep.source_event_ids or [])
        if event_ids:
            parents[root(ep.id)] = root(sources.setdefault(event_ids, ep.id))
    return {ep.id: root(ep.id) for ep in episodes}


async def platform_proof(
    session: AsyncSession, window: Window, subject_id: str,
) -> dict | None:
    """A matched display name or a stale platform route is not an account binding."""
    import hashlib

    from ling.domains.identity.service import IdentityService
    from ling.infra.models import ActorAccount

    if window.channel == "web":
        return {}
    if not window.connector_window_ref:
        return None
    proof = {
        "route": hashlib.sha256(window.connector_window_ref.encode()).hexdigest(),
        "instance": window.origin_instance_id, "origin": window.origin_status,
    }
    if window.visibility == "group_scope":
        return proof
    if not await IdentityService(session).owns_private_window(window, subject_id):
        return None
    namespace, _, account = window.connector_window_ref.rpartition(":private:")
    login = await session.scalar(select(ActorAccount).where(
        ActorAccount.connector_instance == namespace, ActorAccount.external_account_id == account,
        ActorAccount.proof.in_(IdentityService.PROVEN_LEVELS), ActorAccount.revoked_at.is_(None),
    ).execution_options(populate_existing=True))
    if login is None:
        return None
    return {**proof, "login": login.id, "proof": login.proof, "holder": login.subject_id, "bound": login.updated_at.isoformat()}


async def cross_window_grants(
    session: AsyncSession, *, subject_id: str, window_id: str,
) -> dict[str, str]:
    """Resolve both endpoints before ranking. The returned stamp binds a draft to this grant."""
    import hashlib

    from ling.domains.private_continuity import limits
    from ling.infra.models import ConsentRule, SessionPolicyRow, Subject, Window, utcnow

    if (scope := await limits(session, subject_id, window_id)) is not None:
        return scope.grants
    target = await session.get(Window, window_id, populate_existing=True)
    if (
        not target or target.subject_id != subject_id or target.visibility != "subject_private"
        or target.archived or target.recovery_owner_subject_id
    ):
        return {}
    access = await session.get(SessionPolicyRow, subject_id, populate_existing=True)
    if not access or access.mode != "continuous":
        return {}
    grant = (await session.execute(select(ConsentRule).where(
        ConsentRule.subject_id == subject_id, ConsentRule.scope == "memory.cross_device",
    ).execution_options(populate_existing=True))).scalar_one_or_none()
    if not grant or not grant.granted or (grant.valid_until and grant.valid_until <= utcnow()):
        return {}
    owner = await session.get(Subject, subject_id, populate_existing=True)
    if not owner or owner.merged_into is not None:
        return {}
    destination = await platform_proof(session, target, subject_id)
    if destination is None:
        return {}
    origins = await session.scalars(select(Window).where(
        Window.id != target.id, Window.subject_id == subject_id, Window.actor_id == target.actor_id,
        Window.persona_id == target.persona_id, Window.visibility == "subject_private",
        Window.archived.is_(False), Window.recovery_owner_subject_id.is_(None),
    ).execution_options(populate_existing=True))

    def binding(w: Window) -> tuple:
        return w.id, w.actor_id, w.persona_id, w.channel, w.trusted_instance_key, w.platform_account_ref, w.platform_identity, w.platform_reference

    grants: dict[str, str] = {}
    for origin in origins:
        source = await platform_proof(session, origin, subject_id)
        if source is None:
            continue
        key = (subject_id, access.revision, grant.id, grant.revision, binding(origin), binding(target), source, destination)
        grants[origin.id] = hashlib.sha256(repr(key).encode()).hexdigest()
    return grants


# Mandarin particles can dominate the bigrams of a short conversational cue.
# Apply this second pass to same-window summaries only, never to raw material.
_SCENE_BREAK = re.compile(
    r"(?:[这那]阵子|[这那]段时间|最后|最近|今晚|应该|[那这]边|后来|还是|到底|"
    r"[呢吧啊吗呀嘛的得地了着又还也在就都])"
)


def _scene_topics(query: str, topics: list[set[str]]) -> list[set[str]]:
    reduced = _topic_tokens(_SCENE_BREAK.sub(" ", query))
    # Do not restore a clause excluded by the original question selector.
    return [terms & reduced for terms in topics if terms & reduced]


async def _gist_hits(
    session: AsyncSession, *, audience: MemoryAudience, allowed: set[str], topics: list[set[str]],
    query: str, explicit: bool, now: datetime, retention_days: int, half_life: float,
    diagnostics: RecallDiagnostics, limit: int,
) -> list[MemoryHit]:
    from datetime import timedelta

    from sqlalchemy import and_, func

    from ling.infra.gist_privacy import available_batch, not_folded
    from ling.infra.models import MemoryGist as Gist
    from ling.infra.models import MemoryGistBatch as Batch

    group = audience.is_group
    group_sources = audience.whole_group_source_ids if group else None
    if group and not group_sources:
        return []
    grants: dict[str, str] = {}
    private = getattr(audience, "private", None)
    if not group and getattr(audience, "cross_device_granted", False) and audience.window_visibility == "subject_private":
        grants = private.grants if private else await cross_window_grants(
            session, subject_id=audience.subject_id, window_id=audience.window_id,
        )
    same = Batch.window_id == audience.window_id
    scope = (
        *([private.gist_predicate()] if private else []),
        Batch.visibility == audience.window_visibility, Batch.visibility.in_(allowed),
        Batch.window_id.in_(getattr(audience, "group_windows", (audience.window_id,))) if group else and_(
            Batch.subject_id == audience.subject_id,
            or_(same, and_(Batch.window_id.in_(grants.keys()), Batch.kind != "confirmed")),
        ),
        Batch.last_at > now - timedelta(days=retention_days),
    )
    result: list[MemoryHit] = []

    def reference(batch: Batch, prefix: str = "gist") -> str:
        projection = f"{prefix}:{batch.id}:{batch.version}"
        if not group and batch.window_id != audience.window_id:
            projection += ":" + grants[batch.window_id]
        return projection

    def hit(batch: Batch, key: str, kind: str, text: str, ids: list[str]) -> MemoryHit:
        projection = reference(batch, "gist_recent" if kind == "recent" else "gist")
        if group:
            text = "本群成员曾提到（不一定是当前发言人）：" + text
        if batch.kind == "period":
            text = "那段时间的印象，可能已有变化：" + text
        if batch.import_ids:
            mode = "只可间接提及" if (batch.basis or {}).get("indirect") else "仅供回想"
            text = f"旧插件摘要（{mode}，不可当作原话或当前约定）：" + text
        return MemoryHit(
            memory_id=key, kind=kind, text=text, origin=Origin.model_inference,
            visibility=Visibility(batch.visibility), confidence=0.75,
            source_event_ids=[projection, *dict.fromkeys(f"message:{i}" for i in ids if i in batch.message_ids)],
            score=1.0 / (RRF_K + len(result) + 1), source_window_id=batch.window_id,
            valid_until=batch.recent_until if kind == "recent" else batch.valid_until,
            has_archive=bool(batch.import_ids),
        )

    def impression(event: Gist, *, with_title: bool) -> tuple[str, list[str]]:
        ids = [mid for refs in event.evidence["gist"] for mid in refs]
        if with_title and event.title not in event.gist:
            ids.extend(event.evidence.get("title", ()))
            return f"（{event.title}）{event.gist}", ids
        return event.gist, ids

    followup = needs_recent_topic(query.rsplit("\n", 1)[-1])
    progress = is_progress_update(query)
    if group and progress:
        return []
    if not group and (progress or followup or any(topics)):
        # A subsequent clear, pending revision or expired slice must not reopen an older question.
        newest = select(Batch.id).where(*scope, same, Batch.kind == "live").order_by(
            Batch.last_sequence.desc(), Batch.id.desc(),
        ).limit(1).correlate(None).scalar_subquery()
        latest = await session.scalar(select(Batch).where(
            Batch.id == newest, available_batch(now=now, retention_days=retention_days), Batch.recent_until > now,
        ))
        if latest and latest.recent:
            from ling.domains.memory.gist_choices import mentions_choice, read_choices

            state = latest.recent
            current = " ".join([state["topic"], *state["questions"]])
            options = None
            if state.get("choice") and mentions_choice(query.rsplit("\n", 1)[-1], current):
                options = await read_choices(session, latest, now=now, retention_days=retention_days)
            if options:
                current = f"{current} {options}"
            if options or followup or (has_progress_topic(current) if progress else _word_match(current, topics, explicit=False)):
                result.append(hit(latest, latest.id, "recent", current, state["refs"]))
        if progress:
            from ling.domains.memory.gist_store import RECENT_TTL

            if latest and latest.recent:
                return result
            # A boundary can be worth retaining without being a question.
            # Only the last utterance may supply an implicit subject. Multiple
            # events on that utterance are ambiguous, so don't guess.
            possible = (await session.execute(
                select(Gist, Batch).join(Batch, Batch.id == Gist.batch_id).where(
                    Batch.id == newest, Batch.last_at > now - RECENT_TTL,
                    available_batch(now=now, retention_days=retention_days),
                    Gist.mentioned_at >= Batch.last_at, Gist.muted.is_(False),
                    not_folded(audience.subject_id, retention_days),
                ).limit(2)
            )).all()
            if len(possible) == 1:
                event, batch = possible[0]
                if has_progress_topic(event.gist, title=event.title):
                    diagnostics.gist_candidates += 1
                    text, ids = impression(event, with_title=True)
                    result.append(hit(batch, event.id, "gist", text, ids))
            return result
    terms = sorted(set().union(*topics), key=lambda term: (-len(term), term))[:32]
    if not terms:
        return result
    # Match first, so unrelated recent events cannot displace an older cue.
    details = case((same, Gist.detail), else_=None) if not group else literal("")
    document = func.lower(func.concat_ws(" ", Gist.title, Gist.gist, details))
    matches = [document.contains(t.lower(), autoescape=True) for t in terms]
    weight: ColumnElement[int] = sum((case((m, 1), else_=0) for m in matches), literal(0))
    # A paraphrase may separate the characters of a compound. Among equal
    # bigram hits, prefer wider cue coverage *before* the candidate cap.
    # A single character never admits an event on its own.
    cue = "".join(sorted({c for term in terms for c in term if "\u4e00" <= c <= "\u9fff"}))
    missing: ColumnElement[int] = func.length(func.translate(literal(cue), document, ""))
    scene = _scene_topics(query, topics) if not group and not explicit else []
    # Relaxing the normal gate for an explicit recollection can also
    # retrieve unrelated scenes through a single verb. For a single cue,
    # grant that exception only to the best lexical match(es).
    single = explicit and not wants_history(query) and sum(
        bool(_topic_tokens(part)) for part in _QUERY_CLAUSES.findall(query)
    ) == 1
    batch_filters: tuple[ColumnElement[bool], ...] = (
        *scope, available_batch(now=now, retention_days=retention_days, group_sources=group_sources),
    )
    event_filters = (
        Gist.muted.is_(False), not_folded(audience.subject_id, retention_days) if not group else literal(True),
    )
    cues = None
    if single and not group and len(terms) >= 2 and _EXPLICIT_RECALL.search(speaker_request(query)):
        from ling.domains.memory.experience import asks_for_originals
        from ling.domains.memory.gist_cues import citation_matches

        if not asks_for_originals(query):
            # Both paths check the same batches in this statement. Resolve each
            # batch before expanding its input ids into individual citations.
            readable = (
                select(
                    Batch.id, Batch.window_id, Batch.visibility, Batch.kind, Batch.message_ids, Batch.import_ids,
                    Batch.version, Batch.basis["parents"].label("parents"),
                )
                .where(*batch_filters).cte("gist_readable_batches").prefix_with("MATERIALIZED")
            )
            # Keep membership a boolean projection. A semi-join here can
            # scan every readable id once for each summary before text ranking.
            batch_filters = (Gist.batch_id.in_(select(readable.c.id)).is_(True),)
            cues = citation_matches(audience.window_id, readable, event_filters, terms, cue)
    query_rows = (
        select(Gist, Batch).join(Batch, Batch.id == Gist.batch_id)
        .where(*batch_filters, *event_filters)
    )
    by_source: ColumnElement[bool] = literal(False)
    if cues is not None:
        query_rows = query_rows.outerjoin(cues, cues.c.id == Gist.id)
        by_source = cues.c.id.is_not(None)
        # Do not double count words shared by a summary and its citations.
        missing = case((cues.c.hits >= weight, func.least(missing, cues.c.missing)), else_=missing)
        weight = func.greatest(weight, cues.c.hits)
    rows = await session.execute(
        query_rows.add_columns(weight.label("matches"), missing.label("missing"), by_source.label("by_source"))
        .where(or_(*matches, by_source))
        .order_by(weight.desc(), missing, Gist.mentioned_at.desc(), Gist.id).limit(_EPISODE_LIMIT)
    )
    best: tuple[int, int] | None = None
    focus = None
    candidate_ids: set[str] = set()
    for event, batch, count, omitted, cited in rows:
        detail = event.detail if not group and batch.window_id == audience.window_id else None
        scene_match = (
            scene and batch.window_id == audience.window_id
            and _word_match(f"{event.title} {event.gist}", scene, explicit=False)
        )
        candidate = f"{event.title} {event.gist} {detail or ''}"
        if cited or scene_match or _word_match(candidate, topics, explicit=explicit):
            candidate_ids.add(event.id)
            if best is None:
                best = (count, omitted)
            if single and (count, omitted) != best and not _word_match(candidate, topics, explicit=False):
                continue
            # If a short title supplies the missing noun, keep its attribution too.
            private = not group and batch.window_id == audience.window_id
            text, ids = impression(event, with_title=private and bool(
                (_tokenize(event.title) - _tokenize(event.gist)).intersection(terms)
            ))
            old = (now - event.mentioned_at).days >= half_life
            if detail and (explicit or not old) and _word_match(detail, topics, explicit=True):
                text = f"{text} {detail}"
                ids.extend(event.evidence["detail"])
            result.append(hit(batch, event.id, "gist", text, ids))
            if focus is None and batch.kind in {"archive", "live", "history"}:
                focus = (event, batch)
    if focus and not group and len(result) < limit:
        from ling.domains.memory.experience import asks_for_originals
        from ling.domains.memory.gist_links import related

        if not asks_for_originals(query):
            seen = {entry.memory_id for entry in result}
            for link in await related(session, audience.subject_id, retention_days, focus, for_recall=True):
                event, batch, label = link.event, link.batch, link.label
                if event.id in seen:
                    continue
                body, ids = impression(event, with_title=False)
                reason = {
                    "object": f"同一对象「{label}」的另一段往事",
                    "topic": f"也提到「{label}」的另一段往事",
                    "followup": "与这件事前后相关的经历", "impression": "同一段回忆中的另一件事",
                }[link.via]
                neighbor = hit(batch, event.id, "gist", f"{reason}：{body}", ids)
                # Even if ranking or recent-turn dedup drops the triggering event, the
                # relationship still depends on it and on the review that asserted it.
                neighbor.source_event_ids.append(reference(focus[1]))
                if link.review:
                    neighbor.source_event_ids.append(reference(link.review))
                result.append(neighbor)
                # A weaker direct match may already be a candidate even
                # when it only made the result through this association.
                candidate_ids.add(event.id)
                if len(result) >= limit:
                    break
    diagnostics.gist_candidates += len(candidate_ids)
    return result


async def _recall_subjects(session: AsyncSession, subject_id: str) -> set[str]:
    from ling.domains.identity.service import IdentityService

    subjects = await IdentityService(session).subject_group(subject_id)
    if len(subjects) > 1:
        principals = list(await session.scalars(
            select(User.subject_id).where(User.subject_id.in_(subjects)).distinct().limit(2)
        ))
        if len(principals) > 1:
            return {subject_id}
    return subjects


async def _unchanged_sources(
    service: MemoryService, rows: list[MemoryRow], episodes: list[MemoryEpisode],
    *, subject_id: str, subjects: set[str], audience: MemoryAudience | None,
    allowed: set[str], include_history: bool, now: datetime,
) -> set[str]:
    """Recheck the original candidate versions before reranking or using a late result."""
    from ling.domains.memory.purge import open_purge_subjects
    from ling.domains.memory.service import active_source

    session = service._session
    if audience is not None and not audience.is_group:
        from ling.domains.private_continuity import limits

        if await limits(session, subject_id, audience.window_id) != getattr(audience, "private", None):
            return set()
    owners = subjects & await _recall_subjects(session, subject_id)
    if not owners or await open_purge_subjects(session, subject_ids=list(owners)):
        return set()
    accepted: set[str] = set()
    for model, candidates, content in (
        (MemoryRow, rows, MemoryRow.text), (MemoryEpisode, episodes, MemoryEpisode.summary),
    ):
        if not candidates:
            continue
        versions = {
            item.id: (item.subject_id, item.updated_at, item.source_message_id,
                      item.text if isinstance(item, MemoryRow) else item.summary)
            for item in candidates
            if not (service._retention_expired(item, now) if isinstance(item, MemoryRow)
                    else service._episode_retention_expired(item, now))
        }
        stmt = select(model.id, model.subject_id, model.updated_at, model.source_message_id, content).where(
            model.id.in_(versions.keys()), model.subject_id.in_(owners), model.archived_at.is_(None),
            model.visibility.in_(allowed), audience_predicate(model, audience), active_source(model),
        )
        if model is MemoryRow:
            stmt = stmt.where(MemoryRow.retracted.is_(False))
            if not include_history:
                stmt = stmt.where(or_(MemoryRow.valid_until.is_(None), MemoryRow.valid_until > now))
        for key, owner, changed, source, text in await session.execute(stmt):
            if versions.get(key) == (owner, changed, source, text):
                accepted.add(key)
    return accepted


async def recall(
    service: MemoryService, *, subject_id: str, query: str, visibility_allow: set[Visibility],
    limit: int, now: datetime | None, trace_window_id: str | None,
    source_filter: Callable[[MemoryRow | MemoryEpisode], bool] | None, include_history: bool,
    audience: MemoryAudience | None, fact_slot: str | None,
    record_log: bool, include_merged_subjects: bool,
) -> RecallResult:
    from ling.domains.memory.purge import open_purge_subjects
    from ling.domains.memory.service import active_source

    explicit_time = now
    now = now or datetime.now(UTC)
    result = RecallResult()
    diag = result.diagnostics
    session = service._session
    if limit <= 0:
        return result

    subjects = await _recall_subjects(session, subject_id)
    if await open_purge_subjects(session, subject_ids=list(subjects)):
        result.strategy = "purge_pending"
        return result
    if not include_merged_subjects:
        subjects = {subject_id}

    allowed = {v.value for v in visibility_allow}
    if fact_slot is not None:
        facts = await service._slot_facts(
            fact_slot, subjects=subjects, allowed=allowed, now=now,
            audience=audience, source_filter=source_filter, past=include_history,
        )
        if include_history or fact_slot in {"has_pet", "ongoing_project"}:
            # Multiple simultaneous projects or pets do not constitute a conflict.
            result.strategy = "past_fact" if include_history else "current_fact"
            result.hits = [_assertion_hit(row, 1.0 / (RRF_K + i)) for i, row in enumerate(facts[:limit], 1)]
        else:
            result.strategy = "fact_conflict" if len(facts) > 1 else "current_fact"
            if len(facts) == 1:
                result.hits = [_assertion_hit(facts[0], 1.0 / (RRF_K + 1))]
        return await service._finish_recall(result, query, trace_window_id) if record_log else result

    explicit = (
        bool(_EXPLICIT_RECALL.search(speaker_request(query)))
        or wants_history(query)
        or needs_recent_topic(query.rsplit("\n", 1)[-1])
    )
    # Keep the actual turn intact for embeddings, traces, and source lookup.
    topics = _query_topics(query, explicit=explicit)
    try:
        entities = await EntityService(session).resolve(subject_id=subject_id, text=query)
    except Exception:  # The optional entity resolver may be unavailable.
        entities = []
    entity_ids = [entity.id for entity in entities]
    names = {name for e in entities if e.kind == "person" for name in query_names(e)}
    other = other_person_anchor(query, known_people=names) if audience else None
    # “怎么称呼我” and “私下可以叫我…” share no useful bigram. Expand the
    # assertion search only, keeping the original question and other topics.
    address = not other and asks_how_to_address_speaker(query)
    action = None if other else requested_action(query)
    terms = set().union(*topics)
    if address:
        terms.update(_ADDRESS_TERMS)
    rows = await _assertion_candidates(
        service, subjects, now, allowed, audience, include_history, terms,
        entity_ids, diag.assertion_paths, action=action,
    )
    # A person can be mentioned under a different, previously linked alias.
    person_ids = [
        e.id for e in entities if e.kind == "person" and other
        and other in query_names(e)
    ]
    # A shared nickname does not tell us which linked person was meant.
    if len(person_ids) > 1:
        person_ids = []
    associated = await _linked_ids(session, person_ids, "memory", rows)
    use_gists = service.policy.gist_mode == "active"
    records_on_request = service.policy.records_on_request
    candidates = []
    deleted = session.deleted
    for row in rows:
        if not visible_to_audience(row, audience, subjects=subjects, allowed=allowed, deleted=deleted):
            continue
        if records_on_request and row.kind == "episode":
            continue
        # Overlap on a field like "birthday" alone cannot identify a person.
        if (other and row.kind in {"assertion", "episode"}
                and other not in row.text.casefold() and row.id not in associated):
            continue
        if service._retention_expired(row, now):
            continue
        if source_filter is not None and not source_filter(row):
            continue
        if row.valid_until is not None and not include_history:
            until = row.valid_until
            if (until if until.tzinfo else until.replace(tzinfo=UTC)) <= now:
                continue
        candidates.append(row)

    episode_rows: list[MemoryEpisode] = []
    if not records_on_request:
        # A busy audience must not use another audience's recent-episode slots.
        # Keep the per-row checks below, including any dynamic caller veto.
        query_episodes = select(MemoryEpisode).where(
            MemoryEpisode.subject_id.in_(subjects), MemoryEpisode.archived_at.is_(None),
            MemoryEpisode.visibility.in_(allowed), active_source(MemoryEpisode),
            MemoryEpisode.occurred_at > now - timedelta(days=service.write_retention_days()),
            audience_predicate(MemoryEpisode, audience),
        )
        episode_rows = list(await session.scalars(query_episodes.order_by(
            MemoryEpisode.occurred_at.desc(), MemoryEpisode.id.asc(),
        ).limit(_EPISODE_LIMIT)))
    diag.episode_fetched = len(episode_rows)
    # A summary of the speaker's own message can also match the predicate alone.
    associated_episodes = await _linked_ids(session, person_ids, "experience", episode_rows)
    episodes = [
        ep for ep in episode_rows
        if visible_to_audience(ep, audience, subjects=subjects, allowed=allowed, deleted=deleted)
        and not service._episode_retention_expired(ep, now)
        and (source_filter is None or source_filter(ep))
        and (not other or other in ep.summary.casefold() or ep.id in associated_episodes)
    ]
    diag.filtered_out = len(rows) - len(candidates) + len(episode_rows) - len(episodes)

    procedures = await _procedure_matches(session, query, candidates, subjects)
    admitted: set[str] = set()
    if action:
        admitted.update(
            row.id for row in candidates if row.kind == "assertion" and row.slot == "boundary"
            and action in (row.value or "").replace("我的", "")
        )
    if address:
        admitted.update(
            row.id for row in candidates
            if row.kind == "assertion" and row.slot in {"boundary", "likes", "dislikes"}
            and any(term in (row.value or row.text) for term in _ADDRESS_TERMS)
        )
    scored: list[MemoryHit] = []
    # Both pools already passed the audience and retention checks. This
    # request has one query, one embedder and one shared lazy-fill allowance.
    async def recheck_sources() -> set[str]:
        return await _unchanged_sources(
            service, candidates, episodes, subject_id=subject_id, subjects=subjects,
            audience=audience, allowed=allowed, include_history=include_history, now=explicit_time or datetime.now(UTC),
        )

    vectors = {}
    if service._embedder and (candidates or episodes):
        combined = [
            row for pair in zip_longest(candidates, episodes) for row in pair if row is not None
        ]
        vectors = await service._vector_scores_for(
            query, combined, cache_only=not record_log,
            text_of=lambda row: row.text if isinstance(row, MemoryRow) else row.summary,
        )
        if service._release_for_inference:
            current_ids = await recheck_sources()
            candidates = [item for item in candidates if item.id in current_ids]
            episodes = [item for item in episodes if item.id in current_ids]
    for pool, is_episode, record_type in ((candidates, False, "memory"), (episodes, True, "experience")):
        linked = await _linked_ids(session, entity_ids, record_type, pool)
        scored.extend(_ranked_hits(
            pool, episodes=is_episode, query=query, topics=topics, explicit=explicit, entity_hits=linked,
            procedures=procedures, vectors=vectors, now=now, half_life=service.policy.recency_half_life_days,
            can_rerank=service._reranker is not None, admitted=admitted,
        ))

    # Prefer known matches in the bounded rerank batch. A reranker can still
    # independently admit a document with no lexical, semantic or entity match.
    scored.sort(key=lambda h: (
        h.memory_id not in admitted, -h.score, -float((h.raw_signals or {}).get("cosine") or 0), h.memory_id,
    ))
    if service._reranker is not None and scored:
        scored = await service._rerank_hits(query, scored)
        if service._release_for_inference:
            current_ids = await recheck_sources()
            scored = [hit for hit in scored if hit.memory_id in current_ids]
    eligible = []
    for hit in scored:
        rerank = (hit.raw_signals or {}).get("rerank")
        if hit.memory_id in admitted or (rerank is not None and rerank >= _MIN_RERANK_RELEVANCE):
            eligible.append(hit)
    diag.absolute_gate_rejected = len(candidates) + len(episodes) - len(eligible)

    # Rank ties between episodes by occurrence time, then by stable ID.
    if (
        use_gists and audience and source_filter is None and audience.allows_long_term_memory()
        and (not audience.is_group or service.policy.shared_events == "enabled")
        and service.policy.max_injected_memories > 0 and audience.subject_id == subject_id
        and audience.window_id == trace_window_id
    ):
        recalled = await _gist_hits(
            session, audience=audience, allowed=allowed, topics=topics, query=query, explicit=explicit,
            now=now, retention_days=service.policy.max_retention_days,
            half_life=service.policy.recency_half_life_days, diagnostics=diag,
            limit=min(limit, service.policy.max_injected_memories),
        )
        if other:
            recalled = [h for h in recalled if other in h.text.casefold()]
        diag.recent_candidates = sum(h.kind == "recent" for h in recalled)
        eligible.extend(recalled)
    episode_order = {ep.id: i for i, ep in enumerate(episode_rows)}
    eligible.sort(key=lambda h: (-h.score, -h.confidence, episode_order.get(h.memory_id, -1)))
    clusters = _episode_clusters(episodes)
    seen: set[str] = set()
    assertions = _mmr_filter([h for h in eligible if h.memory_id not in clusters], lambda h: _tokens(h.text))
    kept_assertions = {h.memory_id for h in assertions}
    distinct = []
    for hit in eligible:
        cluster = clusters.get(hit.memory_id)
        if cluster is not None:
            if cluster in seen:
                diag.episode_deduped += 1
                continue
            seen.add(cluster)
        elif hit.memory_id not in kept_assertions:
            continue
        distinct.append(hit)

    floor = distinct[0].score * service.policy.relative_score_floor if distinct else 0
    above_floor = [hit for hit in distinct if hit.score > 0 and hit.score >= floor]
    diag.relative_floor_rejected = len(distinct) - len(above_floor)
    diag.budget_truncated = max(0, len(above_floor) - limit)
    result.filtered_out = diag.filtered_out + diag.relative_floor_rejected
    result.hits = above_floor[:limit]
    private = getattr(audience, "private", None)
    if private:
        # Borrowed text may affect this answer only. Keep an independently
        # verifiable reference on the answer, never on the user's next input.
        for hit in result.hits:
            if hit.source_window_id in private.grants or (
                (private.grants or private.reviews) and any(r.startswith(("archive:", "gist:")) for r in hit.source_event_ids)
            ):
                hit.source_event_ids.append(private.receipt)
    result.strategy = (
        "rrf+mmr (assertion+gist)" if use_gists else
        "rrf+mmr (assertion)" if records_on_request else "rrf+mmr (assertion+episode)"
    )
    return await service._finish_recall(result, query, trace_window_id) if record_log else result
