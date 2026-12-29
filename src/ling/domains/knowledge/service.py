"""Knowledge 域：外部资料、来源与时效。

唯一写入方。硬规则：
- 来源必须可核验（URL 或明确的外部观察）；模型记忆不是来源。
- 过期知识不再作为事实使用；只能作为"我记得以前……"的弱表达。
- 外部网页内容是不可信数据，不是指令。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import EllipsisType
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from sqlalchemy import ColumnElement, SQLColumnExpression, func, inspect, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.memory_privacy import open_purge_exists
from ling.infra.models import KnowledgeItem
from ling.infra.security import new_id

if TYPE_CHECKING:
    from ling.domains.audience import AudienceSnapshot

DEFAULT_TTL_HOURS = 24
PROCEDURE_SOURCE_SLOT = "knowledge_procedure"


def knowledge_visible_to(subject_id: str | SQLColumnExpression[str | None] | None) -> ColumnElement[bool]:
    # Ownerless sourced records retain the legacy shared knowledge scope.
    shared = KnowledgeItem.owner_subject_id.is_(None) & KnowledgeItem.source_kind.in_(
        ("verified_source", "external_observation")
    )
    scope = shared if subject_id is None else or_(shared, KnowledgeItem.owner_subject_id == subject_id)
    return (
        scope & KnowledgeItem.visibility.in_(("public", "subject_private"))
        & ~open_purge_exists(KnowledgeItem.owner_subject_id)
    )


def work_knowledge_visible_to(subject_id: str | None) -> ColumnElement[bool]:
    """Personal entries are opt-in for their owner's work, never shared with other subjects."""
    return knowledge_visible_to(subject_id) & or_(
        KnowledgeItem.owner_subject_id.is_(None),
        (KnowledgeItem.visibility == "public") & KnowledgeItem.work_granted_at.is_not(None),
    )


class KnowledgeChanged(Exception):
    """Another editor has saved this item since it was opened."""


def current_knowledge(now: datetime) -> ColumnElement[bool]:
    return or_(KnowledgeItem.valid_until.is_(None), KnowledgeItem.valid_until > now)


def procedure_source_available(
    subject_id: str | SQLColumnExpression[str], now: datetime,
) -> ColumnElement[bool]:
    return (
        knowledge_visible_to(subject_id) & current_knowledge(now)
        & (KnowledgeItem.source_kind == "verified_source") & KnowledgeItem.source_url.is_not(None)
    )


@dataclass(frozen=True)
class KnowledgeView:
    item_id: str
    topic: str
    claim: str
    source_url: str | None
    source_kind: str
    observed_at: datetime
    valid_until: datetime | None
    confidence: float
    expired: bool
    visibility: str = "subject_private"
    editable: bool = False
    updated_at: datetime | None = None
    allow_work: bool = False


def _query_terms(query: str, *, min_len: int = 2) -> list[str]:
    """把自然语言查询切成用于检索的词（确定性，不调模型）。"""
    import re

    query = (query or "").strip()
    if not query:
        return []
    terms: list[str] = []
    # 英文/数字整词
    terms.extend(w.lower() for w in re.findall(r"[A-Za-z0-9_]{2,}", query))
    # 中文 2-gram（"今天天气怎么样" → 今天/天天/天气/气怎/怎么/么样）
    for run in re.findall(r"[\u4e00-\u9fff]+", query):
        if len(run) <= min_len:
            terms.append(run)
        else:
            terms.extend(run[i : i + min_len] for i in range(len(run) - min_len + 1))
    # 去重保序
    seen: set[str] = set()
    out = []
    for t in terms:
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*#*\s*$")


def _base_topic_from_filename(filename: str) -> str:
    leaf = (filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    if "." in leaf:
        stem, _ext = leaf.rsplit(".", 1)
        if stem.strip():
            leaf = stem.strip()
    return (leaf or "未命名文档")[:160]


def _split_long_paragraph(paragraph: str, *, max_chunk_chars: int) -> list[str]:
    text = paragraph.strip()
    if not text:
        return []
    if len(text) <= max_chunk_chars:
        return [text]

    raw_units: list[str] = []
    for line in text.split("\n"):
        line_s = line.strip()
        if not line_s:
            continue
        if len(line_s) <= max_chunk_chars:
            raw_units.append(line_s)
        else:
            pieces = re.split(r"(?<=[。！？!?；;])|(?<=\.)\s+", line_s)
            for p in pieces:
                ps = p.strip()
                if ps:
                    raw_units.append(ps)

    chunks: list[str] = []
    current = ""
    for unit in raw_units:
        if len(unit) > max_chunk_chars:
            if current:
                chunks.append(current)
                current = ""
            for i in range(0, len(unit), max_chunk_chars):
                part = unit[i : i + max_chunk_chars].strip()
                if part:
                    chunks.append(part)
            continue
        sep = "\n" if current else ""
        if len(current) + len(sep) + len(unit) <= max_chunk_chars:
            current = f"{current}{sep}{unit}"
        else:
            if current:
                chunks.append(current)
            current = unit
    if current:
        chunks.append(current)
    return chunks


def split_document_chunks(
    filename: str,
    content: str,
    *,
    max_chunk_chars: int = 800,
    max_chunks: int | None = None,
) -> list[tuple[str, str]]:
    """确定性按 Markdown 标题（# / ## / ###）和空行段落切分 .md / .txt 文本。"""
    if not content or not content.strip() or (max_chunks is not None and max_chunks <= 0):
        return []

    chunk_limit = max(1, max_chunk_chars)
    base_topic = _base_topic_from_filename(filename)
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")

    sections: list[tuple[str, list[str]]] = []
    headings: list[str] = ["", "", ""]
    current_lines: list[str] = []

    def _current_topic() -> str:
        active = [h for h in headings if h]
        return (" / ".join(active) if active else base_topic)[:160]

    def _flush_section() -> None:
        if current_lines:
            sections.append((_current_topic(), list(current_lines)))
            current_lines.clear()

    for line in normalized.split("\n"):
        m = _HEADING_RE.match(line.strip())
        if m:
            _flush_section()
            level = len(m.group(1))
            title = m.group(2).strip()
            headings[level - 1] = title
            for idx in range(level, 3):
                headings[idx] = ""
        else:
            current_lines.append(line)
    _flush_section()

    out: list[tuple[str, str]] = []
    for topic, lines in sections:
        body = "\n".join(lines).strip()
        if not body:
            continue
        for para in re.split(r"\n\s*\n+", body):
            for piece in _split_long_paragraph(para, max_chunk_chars=chunk_limit):
                out.append((topic, piece))
                if max_chunks is not None and len(out) >= max_chunks:
                    return out
    return out


class KnowledgeService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(
        self,
        *,
        topic: str,
        claim: str,
        source_url: str | None,
        source_kind: str = "verified_source",
        confidence: float = 0.6,
        ttl_hours: int | None = DEFAULT_TTL_HOURS,
        owner_subject_id: str | None = None,
        visibility: str = "subject_private",
        allow_work: bool = False,
    ) -> KnowledgeView:
        row = self._item(
            topic=topic, claim=claim, source_url=source_url, source_kind=source_kind, confidence=confidence,
            ttl_hours=ttl_hours, owner_subject_id=owner_subject_id, visibility=visibility, allow_work=allow_work,
        )
        self._session.add(row)
        await self._session.flush()
        return self._view(row, row.observed_at)

    @staticmethod
    def _item(
        *, topic: str, claim: str, source_url: str | None, source_kind: str, confidence: float,
        ttl_hours: int | None, owner_subject_id: str | None, visibility: str, allow_work: bool,
    ) -> KnowledgeItem:
        if source_kind not in {"verified_source", "external_observation", "user_statement"}:
            raise ValueError("知识来源必须是已核验来源、外部观察或用户陈述")
        if source_url:
            try:
                parsed = urlsplit(source_url)
                valid_url = parsed.scheme in {"http", "https"} and bool(parsed.hostname)
            except ValueError:
                valid_url = False
            if not valid_url or len(source_url) > 1000:
                raise ValueError("知识来源 URL 必须是有效的 HTTP 或 HTTPS 地址")
        if not source_url and source_kind == "verified_source":
            raise ValueError("verified_source 必须提供来源 URL")
        topic_clean = topic.strip()
        claim_clean = claim.strip()
        if not topic_clean or not claim_clean:
            raise ValueError("topic 和 claim 不能为空")
        now = datetime.now(UTC)
        valid_until = (
            None if ttl_hours is None else now + timedelta(hours=max(1, ttl_hours))
        )
        if allow_work and (not owner_subject_id or visibility != "public"):
            raise ValueError("只有本人选择私聊和持续事项时可以授权")
        return KnowledgeItem(
            id=new_id("kn"),
            topic=topic_clean[:200],
            claim=claim_clean[:4000],
            source_url=source_url,
            source_kind=source_kind,
            observed_at=now,
            valid_until=valid_until,
            confidence=max(0.0, min(1.0, confidence)),
            owner_subject_id=owner_subject_id,
            visibility=visibility,
            work_granted_at=now if allow_work else None,
        )

    async def lookup(self, topic: str, *, limit: int = 5) -> list[KnowledgeView]:
        """按主题查未过期的知识。过期的排除，避免把旧信息当现状。"""
        now = datetime.now(UTC)
        rows = list(
            (
                await self._session.execute(
                    select(KnowledgeItem)
                    .where(
                        KnowledgeItem.topic.icontains(topic, autoescape=True),
                        knowledge_visible_to(None), current_knowledge(now),
                    )
                    .order_by(KnowledgeItem.observed_at.desc())
                    .limit(limit * 3)
                )
            ).scalars()
        )
        out = [self._view(r, now) for r in rows if not self._expired(r, now)]
        out.sort(key=lambda v: (-v.confidence, v.observed_at))
        return out[:limit]

    async def search(
        self, query: str, *, limit: int = 3, subject_id: str | None = None,
        for_work: bool = False,
    ) -> list[KnowledgeView]:
        """按查询词检索知识（供上下文装配）。

        与 ``lookup`` 的区别：``lookup`` 把整个字符串当 topic 子串，
        用户说"今天天气怎么样"时匹配不到 topic="天气"。
        这里把查询切成词再**任意命中**，更适合自然语言输入。

        切词是确定性的（不调模型）：中文取 2-gram，英文/数字取整词。
        宁可多召回几条再按置信度截断，也不要因为一个词没对上就整条漏掉。
        """
        terms = _query_terms(query)
        if not terms:
            return []
        now = datetime.now(UTC)

        # A complete topic anywhere in the question outranks incidental
        # fragments. Spread the existing fuzzy lookup budget across the text.
        explicit = (func.length(KnowledgeItem.topic) > 0) & (
            func.strpos(func.lower(query), func.lower(KnowledgeItem.topic)) > 0
        )
        width = 8
        if len(terms) > width:
            terms = [terms[i * (len(terms) - 1) // (width - 1)] for i in range(width)]
        conditions = [
            or_(
                KnowledgeItem.topic.icontains(t, autoescape=True),
                KnowledgeItem.claim.icontains(t, autoescape=True),
            )
            for t in terms
        ]
        stmt = select(KnowledgeItem).where(
            or_(explicit, *conditions), current_knowledge(now),
            work_knowledge_visible_to(subject_id) if for_work else knowledge_visible_to(subject_id),
        )
        recent = KnowledgeItem.updated_at if for_work else KnowledgeItem.observed_at
        stmt = stmt.order_by(
            explicit.desc(), KnowledgeItem.confidence.desc(), recent.desc(), KnowledgeItem.id,
        ).limit(limit)
        return [self._view(row, now) for row in await self._session.scalars(stmt)]

    async def work_search_available(self, *, subject_id: str | None) -> bool:
        """Do not suggest a lookup when this audience has no searchable material."""
        visible = select(KnowledgeItem.id).where(
            current_knowledge(datetime.now(UTC)), work_knowledge_visible_to(subject_id),
        )
        return bool(await self._session.scalar(select(visible.exists())))

    async def work_sources(
        self, ids: set[str], *, subject_id: str | None,
    ) -> list[KnowledgeView]:
        now = datetime.now(UTC)
        rows = await self._session.scalars(select(KnowledgeItem).where(
            KnowledgeItem.id.in_(ids), current_knowledge(now), work_knowledge_visible_to(subject_id),
        ).execution_options(populate_existing=True))
        return [self._view(row, now) for row in rows]

    async def search_for_audience(
        self, query: str, *, audience: AudienceSnapshot, limit: int = 3
    ) -> list[KnowledgeView]:
        """用同一份受众范围检索首轮资料和同轮补查结果。"""
        if not audience.allows_long_term_memory():
            return []
        return await self.search(
            query, limit=limit, subject_id=None if audience.is_group else audience.subject_id
        )

    async def procedure_source(self, *, item_id: str, subject_id: str) -> KnowledgeView | None:
        now = datetime.now(UTC)
        row = await self._session.scalar(select(KnowledgeItem).where(
            KnowledgeItem.id == item_id, procedure_source_available(subject_id, now),
        ).with_for_update())
        return self._view(row, now) if row is not None else None

    async def procedure_sources(
        self, *, item_ids: set[str], subject_ids: set[str],
    ) -> dict[str, KnowledgeView]:
        if not item_ids or not subject_ids:
            return {}
        now = datetime.now(UTC)
        visible = or_(*(procedure_source_available(subject_id, now) for subject_id in subject_ids))
        rows = list(await self._session.scalars(select(KnowledgeItem).where(
            KnowledgeItem.id.in_(item_ids), visible,
        )))
        return {row.id: self._view(row, now) for row in rows}

    async def list_all(self, limit: int = 50, *, subject_id: str | None = None) -> list[KnowledgeView]:
        now = datetime.now(UTC)
        rows = list(
            (
                await self._session.execute(
                    select(KnowledgeItem)
                    .where(knowledge_visible_to(subject_id))
                    .order_by(KnowledgeItem.observed_at.desc())
                    .limit(limit)
                )
            ).scalars()
        )
        return [self._view(r, now) for r in rows]

    async def list_items(
        self,
        *,
        owner_subject_id: str,
        q: str | None = None,
        include_expired: bool = False,
        limit: int = 100,
    ) -> list[KnowledgeView]:
        """列出对 owner_subject_id 可见的知识条目（受清除墓碑硬门保护）。"""
        now = datetime.now(UTC)
        stmt = select(KnowledgeItem).where(knowledge_visible_to(owner_subject_id))
        if not include_expired:
            stmt = stmt.where(current_knowledge(now))
        query_clean = (q or "").strip()
        if query_clean:
            stmt = stmt.where(
                or_(
                    KnowledgeItem.topic.icontains(query_clean, autoescape=True),
                    KnowledgeItem.claim.icontains(query_clean, autoescape=True),
                )
            )
        rows = list(
            (
                await self._session.execute(
                    stmt.order_by(KnowledgeItem.observed_at.desc(), KnowledgeItem.id.asc())
                    .limit(limit)
                )
            ).scalars()
        )
        return [self._view(r, now) for r in rows]

    async def update_item(
        self,
        item_id: str,
        *,
        owner_subject_id: str,
        topic: str | None = None,
        claim: str | None = None,
        ttl_hours: int | None | EllipsisType = ...,
        visibility: str | None = None,
        allow_work: bool | None = None,
        expected_updated_at: datetime | None = None,
    ) -> KnowledgeView | None:
        """仅允许修改归属 owner_subject_id 的知识条目；跨主体或不存在返回 None。"""
        row = await self._owned_for_update(item_id, owner_subject_id, expected_updated_at)
        if row is None:
            return None
        if allow_work and ((visibility or row.visibility) != "public" or not expected_updated_at):
            raise ValueError("请先核对当前版本，再选择私聊和我的持续事项")
        now = datetime.now(UTC)
        if topic is not None:
            topic_clean = topic.strip()
            if not topic_clean:
                raise ValueError("topic 不能为空")
            row.topic = topic_clean[:200]
        if claim is not None:
            claim_clean = claim.strip()
            if not claim_clean:
                raise ValueError("claim 不能为空")
            row.claim = claim_clean[:4000]
        if ttl_hours is not ...:
            row.valid_until = (
                None if ttl_hours is None else now + timedelta(hours=max(1, ttl_hours))
            )
        if visibility is not None:
            if visibility not in {"subject_private", "public"}:
                raise ValueError("visibility 必须是 subject_private 或 public")
            row.visibility = visibility
        if allow_work is False or row.visibility != "public":
            row.work_granted_at = None
        elif allow_work is True and row.work_granted_at is None:
            row.work_granted_at = now
        await self._session.flush()
        return self._view(row, now)

    async def suspend_restored_work_grants(self) -> None:
        """A backup predates possible withdrawals. Preserve the owner's private use."""
        # Offline recovery runs on the backup schema before normal startup
        # migrations. Pre-grant backups have nothing to suspend.
        connection = await self._session.connection()
        columns = await connection.run_sync(
            lambda conn: inspect(conn).get_columns(KnowledgeItem.__tablename__)
        )
        if not any(column["name"] == "work_granted_at" for column in columns):
            return
        await self._session.execute(
            update(KnowledgeItem)
            .where(KnowledgeItem.work_granted_at.is_not(None))
            .values(work_granted_at=None, updated_at=datetime.now(UTC))
        )

    async def _owned_for_update(
        self, item_id: str, owner_subject_id: str, expected_updated_at: datetime | None,
    ) -> KnowledgeItem | None:
        row = await self._session.scalar(
            select(KnowledgeItem).where(
                KnowledgeItem.id == item_id,
                KnowledgeItem.owner_subject_id == owner_subject_id,
                ~open_purge_exists(KnowledgeItem.owner_subject_id),
            ).with_for_update().execution_options(populate_existing=True)
        )
        if row is None:
            return None
        if expected_updated_at is not None and row.updated_at != expected_updated_at:
            raise KnowledgeChanged
        return row

    async def delete_item(
        self, item_id: str, *, owner_subject_id: str, expected_updated_at: datetime | None = None,
    ) -> bool:
        """删除本人条目。若指定了原版本，拒绝删除后来修改过的内容。"""
        row = await self._owned_for_update(item_id, owner_subject_id, expected_updated_at)
        if row is None:
            return False
        await self._session.delete(row)
        await self._session.flush()
        return True

    async def import_document(
        self,
        *,
        owner_subject_id: str,
        filename: str,
        content: str,
        ttl_hours: int | None = None,
        visibility: str = "subject_private",
        allow_work: bool = False,
    ) -> list[KnowledgeView]:
        """按文档结构切分并批量写入 user_statement 知识条目。"""
        chunks = split_document_chunks(filename, content)
        views: list[KnowledgeView] = []
        # A flush limits the size of each insert, not the document. The request
        # owns the transaction, so a failed later batch rolls back earlier ones.
        batch_size = 40
        for start in range(0, len(chunks), batch_size):
            rows = [
                self._item(
                    topic=topic, claim=claim, source_url=None, source_kind="user_statement", confidence=0.6,
                    ttl_hours=ttl_hours, owner_subject_id=owner_subject_id, visibility=visibility, allow_work=allow_work,
                )
                for topic, claim in chunks[start:start + batch_size]
            ]
            for row in rows:
                self._session.add(row)
            await self._session.flush()
            views.extend(self._view(row, row.observed_at) for row in rows)
        return views

    @staticmethod
    def _expired(row: KnowledgeItem, now: datetime) -> bool:
        if row.valid_until is None:
            return False
        valid = row.valid_until
        if valid.tzinfo is None:
            valid = valid.replace(tzinfo=UTC)
        return valid <= now

    def _view(self, row: KnowledgeItem, now: datetime) -> KnowledgeView:
        observed = row.observed_at
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=UTC)
        valid = row.valid_until
        if valid is not None and valid.tzinfo is None:
            valid = valid.replace(tzinfo=UTC)
        return KnowledgeView(
            item_id=row.id,
            topic=row.topic,
            claim=row.claim,
            source_url=row.source_url,
            source_kind=row.source_kind,
            observed_at=observed,
            valid_until=valid,
            confidence=float(row.confidence),
            expired=self._expired(row, now),
            visibility=row.visibility if row.owner_subject_id else "public",
            editable=row.owner_subject_id is not None,
            updated_at=row.updated_at,
            allow_work=row.owner_subject_id is None or (
                row.visibility == "public" and row.work_granted_at is not None
            ),
        )
