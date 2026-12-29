"""Read AstrBot migration files and add eligible records to the personal library."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import islice
from time import perf_counter
from typing import TYPE_CHECKING, Annotated, Any, BinaryIO, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from sqlalchemy import Column, MetaData, Row, String, Table, any_, bindparam, func, select
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.schema import CreateTable
from starlette.concurrency import run_in_threadpool

from ling.contracts.v1 import Origin, Visibility
from ling.domains.memory.archive_speakers import (
    SPEAKER_SOURCES,
    store_timeline_sources,
    timeline_sources,
)
from ling.infra.models import (
    EntityRow,
    MemoryEntityRow,
    MemoryRow,
)
from ling.infra.security import new_id

if TYPE_CHECKING:
    from ling.domains.memory.archive_formats import Inventory

PREVIEW_LIMIT = 12
RECORD_BATCH_SIZE = 128
# Preserve every record accepted by the former 8 MiB archive limit.
MAX_RECORD_BYTES = 8 * 1024 * 1024
TOKEN_TTL = timedelta(minutes=15)
SOURCE = "astrbot_memory_companion"
_PREVIEW_IDS = Table(
    "ling_memory_import_preview_ids",
    MetaData(),
    Column("id", String(64), primary_key=True),
    schema="pg_temp",
    prefixes=["TEMPORARY"],
    postgresql_on_commit="DROP",
)
_SUMMARY_TYPES = {"conversation_summary", "daily_digest", "memory_decay_summary"}
_STATEMENT_TYPES = {"manual_memory", "explicit_memory", "user_profile", "user_preference"}
_QQ_PLATFORMS = {"aiocqhttp", "onebot", "qq"}
_PRIVATE_SESSIONS = {"friendmessage", "privatemessage", "friend", "private"}
_GROUP_SESSIONS = {"groupmessage", "group", "groupchat"}
_ASTRBOT_NON_MEMORY_TYPES = ("identity", "relationship", "timeline", "acl_rule", "acl_policy")
QQ = Annotated[str, Field(pattern=r"^[1-9][0-9]{4,19}$")]
Reference = Annotated[str, Field(min_length=1, max_length=200)]
Label = Annotated[str, Field(max_length=80)]
SkipReason = Literal[
    "invalid_record", "outside_private_pair", "unsupported_memory", "inactive",
    "not_reviewed", "restricted", "not_yet_valid", "expired", "retention_expired",
    "group_not_selected", "forgotten",
]


class ArchiveError(ValueError):
    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class SourcePair(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_qq: QQ | Literal[""]
    owner_qq: QQ
    persona_id: Annotated[str, Field(max_length=120)] = ""


class ArchiveHeader(SourcePair):
    bot_qq: QQ
    format: Literal["ling-astrbot-memory-jsonl"]
    version: Literal[1]


class AstrBotNativeHeader(BaseModel):
    record_type: Literal["header"]
    format: Literal["astrbot-memory-jsonl"]
    version: Literal[1]
    plugin: Literal["astrbot_plugin_memory_companion"] = "astrbot_plugin_memory_companion"
    counts: dict[str, int] | None = None


class ArchiveRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: Reference
    memory_type: Label
    subject_kind: Label
    subject_id: Annotated[str, Field(max_length=160)]
    object_kind: Label
    object_id: Annotated[str, Field(max_length=160)]
    scope: Label
    session_id: Reference
    platform: Label
    group_id: Annotated[str, Field(max_length=160)]
    group_name: Label = ""
    owner_bot_id: Annotated[str, Field(max_length=160)]
    visibility: Label
    sayability: Label
    reality_level: Label
    lifecycle: Label
    sensitivity: Label
    review_status: Label
    validity_status: Label
    content: Annotated[str, Field(min_length=1, max_length=MAX_RECORD_BYTES)]
    confidence: Annotated[float, Field(ge=0, le=1)]
    created_at: AwareDatetime
    updated_at: AwareDatetime
    occurred_at: AwareDatetime | None
    valid_from: AwareDatetime | None
    valid_to: AwareDatetime | None
    source_event_ids: Annotated[list[Reference], Field(max_length=1_000)]
    source_message_ids: Annotated[list[Reference], Field(max_length=1_000)]
    source_plugin: Annotated[str, Field(max_length=120)] = "memory_companion"
    persona_id: Annotated[str, Field(max_length=120)] = ""
    export_format: Literal["portable", "panel", "livingmemory", "csv", "migration"] = "migration"
    document_id: Annotated[str, Field(max_length=64)] = ""
    original_session: Annotated[str, Field(max_length=200)] = ""
    replaces: list[Reference] = Field(default_factory=list)
    topic_offsets: list[int] = Field(default_factory=list)

    @field_validator("content")
    @classmethod
    def _valid_content(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("empty content")
        return value

    @model_validator(mode="after")
    def _storable(self) -> ArchiveRecord:
        # PostgreSQL text, including array items and JSONB, cannot store NUL.
        if any("\0" in v for v in vars(self).values() if isinstance(v, str)) or any(
            "\0" in ref for refs in (self.source_event_ids, self.source_message_ids, self.replaces) for ref in refs
        ):
            raise ValueError("NUL in archive field")
        return self

    @property
    def is_summary(self) -> bool:
        return self.memory_type in _SUMMARY_TYPES

    def _session(self) -> tuple[str, str, str]:
        instance, _, session = self.session_id.partition(":")
        session_kind, _, peer = session.partition(":")
        return instance, session_kind.lower(), peer

    @property
    def is_group(self) -> bool:
        return self.scope == "group"

    def _matches_private(self, owner_qq: str, bot_qq: str) -> bool:
        instance, session_kind, qq = self._session()
        return (
            self.platform in _QQ_PLATFORMS
            and bool(instance)
            and session_kind in _PRIVATE_SESSIONS
            and qq == owner_qq
            and self.scope == "private"
            and not self.group_id
            and self.visibility == "private_pair"
            and self.subject_kind == "user"
            and self.subject_id == owner_qq
            and (self.object_kind, self.object_id) in {
                ("bot", bot_qq), ("user", owner_qq),
            }
            and (self.owner_bot_id == bot_qq or (
                not self.owner_bot_id and self.export_format in {"livingmemory", "csv"}
            ))
        )

    def _matches_group(self, bot_qq: str) -> bool:
        """群聊历史：Bot 在群里看到/总结的共同经历。

        只接受 Bot 自己作为 subject、群作为 object 的群摘要；群成员个人资料
        不以群聊身份混入。来源窗口稍后由导入器绑定到内部群窗口。
        """
        instance, session_kind, peer = self._session()
        return (
            self.platform in _QQ_PLATFORMS
            and bool(instance)
            and session_kind in _GROUP_SESSIONS
            and peer == self.group_id
            and bool(self.group_id)
            and self.scope == "group"
            and self.visibility in {"group_public", "group_scope"}
            and self.subject_kind == "bot"
            and bool(bot_qq)
            and (self.subject_id == bot_qq or (
                not self.subject_id and self.export_format in {"livingmemory", "csv"}
            ))
            and self.object_kind == "group"
            and self.object_id == self.group_id
            and (self.owner_bot_id == bot_qq or (
                not self.owner_bot_id and self.export_format in {"livingmemory", "csv"}
            ))
        )

    def belongs_to(self, source: SourcePair) -> bool:
        if self.persona_id != source.persona_id:
            return False
        if not self.owner_bot_id and self.export_format not in {"livingmemory", "csv"}:
            return False
        return self._matches_private(source.owner_qq, source.bot_qq) or self._matches_group(source.bot_qq)

    def is_document_copy(self) -> bool:
        if not self.document_id or self.export_format not in {"portable", "panel"} or not self.owner_bot_id:
            return False
        return self._matches_private(self.subject_id, self.owner_bot_id) or self._matches_group(self.owner_bot_id)

    def skip_reason(
        self, source: SourcePair, *, reviewed_at: datetime, now: datetime, retention_cutoff: datetime,
    ) -> SkipReason | None:
        if not self.belongs_to(source):
            return "outside_private_pair"
        if self.validity_status != "active":
            return "inactive"
        if self.review_status not in {"auto", "approved"}:
            return "not_reviewed"
        if (
            self.sensitivity not in {"private", "internal", "public"}
            or (self.is_group and self.sensitivity == "private")
            or self.sayability not in {"direct", "indirect"}
        ):
            return "restricted"
        if self.lifecycle != "stable_memory" or not (
            (self.is_summary and self.reality_level in {"llm_summary", "imported_summary"})
            or (
                not self.is_group and self.memory_type in _STATEMENT_TYPES
                and self.reality_level == "real_user_fact"
            )
        ):
            return "unsupported_memory"
        if self.created_at > reviewed_at or (
            self.valid_from and self.valid_to and self.valid_from >= self.valid_to
        ):
            return "invalid_record"
        if self.valid_from and self.valid_from > reviewed_at:
            return "not_yet_valid"
        if self.valid_to and self.valid_to <= now:
            return "expired"
        if self.created_at <= retention_cutoff:
            return "retention_expired"
        return None


@dataclass(frozen=True)
class Archive:
    source: SourcePair
    records: Iterator[ArchiveRecord | None]
    digest: str
    file: BinaryIO
    inventory: Inventory | None = None


def _decode(line: bytes) -> str:
    try:
        return line.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ArchiveError("invalid_encoding") from exc


def _reference_ids(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(
        item for item in value if isinstance(item, str) and 0 < len(item) <= 200
    ))


_GROUP_NAME_RE = re.compile(r"\bName:\s*(.*?)(?=\s+(?:Avatar|Owner ID|Admin IDs|Member)\b|$)", re.S)


def _group_name(value: object) -> str:
    """Read the human group name from Memory Companion's object.name, if present."""
    if not isinstance(value, str):
        return ""
    match = _GROUP_NAME_RE.search(value)
    if match is None:
        return ""
    return " ".join(match.group(1).split())[:80]


def _native_memory(data: dict) -> ArchiveRecord | None:
    subject, target = data.get("subject"), data.get("object")
    if not isinstance(subject, dict) or not isinstance(target, dict):
        return None
    metadata = data.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}

    record = {key: data[key] for key in ArchiveRecord.model_fields if key in data and key not in {
        "export_format", "document_id", "original_session", "replaces", "topic_offsets",
    }}
    message_ids = _reference_ids([data.get("message_id")]) + _reference_ids(
        metadata.get("source_message_ids")
    )
    sensitivity = data.get("sensitivity") or metadata.get("sensitivity") or "private"
    if (
        "sensitivity" not in data and "sensitivity" not in metadata
        and data.get("scope") == "group" and data.get("visibility") == "group_public"
    ):
        # Legacy portable exports can declare group visibility without a
        # second sensitivity field. Preserve the explicit group scope.
        sensitivity = "internal"
    record.update(
        subject_kind=subject.get("kind"),
        subject_id=subject.get("id"),
        object_kind=target.get("kind"),
        object_id=target.get("id"),
        group_name=_group_name(target.get("name")) if target.get("kind") == "group" else "",
        owner_bot_id=data.get("owner_bot_id") or metadata.get("owner_bot_id")
        or (target.get("id") if target.get("kind") == "bot" else ""),
        # Match the plugin's defaults when portable exports omit these fields.
        validity_status=data.get("validity_status") or metadata.get("validity_status")
        or ("archived" if data.get("lifecycle") == "archived" else "active"),
        sensitivity=sensitivity,
        valid_from=data.get("valid_from") or metadata.get("valid_from") or None,
        valid_to=data.get("valid_to") or metadata.get("valid_to") or None,
        occurred_at=data.get("occurred_at") or None,
        source_event_ids=_reference_ids(metadata.get("source_event_ids")),
        source_message_ids=list(dict.fromkeys(message_ids)),
    )
    return ArchiveRecord.model_validate(record)


def _records(file: BinaryIO, *, native: bool) -> Iterator[ArchiveRecord | None]:
    while line := file.readline(MAX_RECORD_BYTES + 1):
        if len(line) > MAX_RECORD_BYTES:
            while line and not line.endswith(b"\n"):
                line = file.readline(65_536)
            yield None
            continue
        if not line.strip():
            continue
        record = _decode(line)
        try:
            entry = json.loads(record)
            record_type = entry.get("record_type") if isinstance(entry, dict) else None
            if not native:
                if record_type != "timeline":
                    yield _migration_record(record)
                continue
            if record_type == "prepared":
                yield ArchiveRecord.model_validate(entry["data"])
                continue
            if record_type in _ASTRBOT_NON_MEMORY_TYPES:
                continue
            data = entry.get("data") if record_type == "memory" else None
            yield _native_memory(data) if isinstance(data, dict) else None
        except (ValueError, RecursionError):
            yield None


def _migration_record(record: str) -> ArchiveRecord:
    parsed = ArchiveRecord.model_validate_json(record, strict=True)
    if (parsed.export_format != "migration" or parsed.document_id or parsed.replaces
            or parsed.original_session or parsed.topic_offsets):
        raise ValueError("Invalid migration record")
    return parsed


def read_archive_header(file: BinaryIO) -> ArchiveHeader | AstrBotNativeHeader:
    line = file.readline(MAX_RECORD_BYTES + 1)
    if len(line) > MAX_RECORD_BYTES or line.startswith(b"SQLite format 3\x00"):
        raise ArchiveError("unsupported_archive")
    header_line = _decode(line.removeprefix(b"\xef\xbb\xbf"))
    try:
        return ArchiveHeader.model_validate_json(header_line, strict=True)
    except ValidationError:
        try:
            return AstrBotNativeHeader.model_validate_json(header_line, strict=True)
        except ValidationError as exc:
            raise ArchiveError("unsupported_archive") from exc


def find_native_sources(file: BinaryIO, owner_qqs: set[str]) -> list[SourcePair]:
    """Find QQ pairs belonging to the signed-in owner and rewind to the first record."""
    start = file.tell()
    pairs: dict[tuple[str, str, str], SourcePair] = {}
    try:
        for record in _records(file, native=True):
            if record is None or record.subject_id not in owner_qqs:
                continue
            if not record.owner_bot_id and record.export_format not in {"livingmemory", "csv"}:
                continue
            key = (record.subject_id, record.owner_bot_id, record.persona_id)
            if key in pairs or record.subject_id == record.owner_bot_id:
                continue
            try:
                source = SourcePair(owner_qq=record.subject_id, bot_qq=record.owner_bot_id, persona_id=record.persona_id)
            except ValidationError:
                continue
            if record.belongs_to(source):
                pairs[key] = source
    finally:
        file.seek(start)
    # A LivingMemory export may omit the bot. Match the same owner's
    # selection only when there is one unambiguous destination for this persona.
    for owner, bot, persona in list(pairs):
        if not bot and sum(o == owner and p == persona and bool(b) for o, b, p in pairs) == 1:
            del pairs[owner, bot, persona]
    return [pairs[key] for key in sorted(pairs)]


def open_archive(
    file: BinaryIO, *, digest: str, header: ArchiveHeader | AstrBotNativeHeader, source: SourcePair | None,
    inventory: Inventory | None = None,
) -> Archive:
    native = isinstance(header, AstrBotNativeHeader)
    if isinstance(header, ArchiveHeader):
        source = header
    if source is None:
        raise ArchiveError("preview_invalid")
    if source.bot_qq == source.owner_qq:
        raise ArchiveError("invalid_source_pair")
    return Archive(source, _records(file, native=native), digest, file, inventory)


class Destination(BaseModel):
    subject_id: str
    display_name: str
    qq: str
    bot_qq: str


@dataclass(frozen=True)
class ImportTarget:
    destination: Destination
    binding_id: str
    binding_revision: str
    forget_generation: int
    actor_id: str
    persona_id: str
    instance_id: str
    include_group: bool = False
    window_id: str | None = None
    window_stamp: str | None = None
    source_persona: str = ""
    library: str = ""
    withdrawals: tuple[str, ...] = ()
    restricted_links: tuple[tuple[str, str], ...] = ()
    inherited_forgets: tuple[str, ...] = ()


def sign_confirmation(
    root_key: bytes, *, user_id: str, target: ImportTarget, digest: str,
    reviewed_at: int, expires: int, retention_days: int,
) -> str:
    payload = json.dumps([
        "ling:astrbot-memory-import:v9", user_id, target.destination.subject_id,
        target.destination.qq, target.destination.bot_qq,
        target.binding_id, target.binding_revision, target.forget_generation,
        target.actor_id, target.persona_id, target.instance_id, target.include_group,
        target.window_id, target.window_stamp, target.library, target.source_persona, target.withdrawals,
        target.restricted_links, target.inherited_forgets, digest, reviewed_at, expires, retention_days,
    ], separators=(",", ":")).encode()
    signature = hmac.digest(root_key, payload, "sha256").hex()
    return f"{reviewed_at}.{expires}.{signature}"


def check_confirmation(
    root_key: bytes,
    *,
    token: str,
    user_id: str,
    target: ImportTarget,
    digest: str,
    now: datetime,
    retention_days: int,
) -> datetime:
    reviewed_at, _, remainder = token.partition(".")
    expires, _, _ = remainder.partition(".")
    if (
        len(token) > 90 or not token.isascii()
        or not reviewed_at.isdecimal() or len(reviewed_at) > 12
        or not expires.isdecimal() or len(expires) > 12
        or int(expires) <= now.timestamp()
    ):
        raise ArchiveError("preview_invalid")
    expected = sign_confirmation(
        root_key, user_id=user_id, target=target, digest=digest,
        reviewed_at=int(reviewed_at), expires=int(expires), retention_days=retention_days,
    )
    if not hmac.compare_digest(token, expected):
        raise ArchiveError("preview_invalid")
    return datetime.fromtimestamp(int(reviewed_at), UTC)


class ImportCounts(BaseModel):
    total: int
    duplicates: int
    skipped: int
    skip_reasons: dict[SkipReason, int]
    scope_counts: dict[str, int] = Field(default_factory=dict)
    scope_skip_reasons: dict[str, dict[SkipReason, int]] = Field(default_factory=dict)
    speaker_links: int = 0
    experiences: int = 0
    needs_model: int = 0
    formats: dict[str, int] = Field(default_factory=dict)
    incomplete: list[str] = Field(default_factory=list)
    source_persona: str = ""
    library: str = ""
    changed: int = 0
    linked_sources: int = 0
    inherited_forgets: int = 0
    withdrawn: int = 0


class ImportSample(BaseModel):
    source_id: str
    kind: Literal["episode", "assertion"]
    text: str
    occurred_at: datetime | None
    created_at: datetime
    valid_until: datetime | None
    scope: Literal["private", "group"] = "private"
    plugin: str = "memory_companion"


@dataclass(frozen=True)
class ImportResult:
    counts: ImportCounts
    accepted: int
    sample: list[ImportSample]

    @property
    def writable(self) -> bool:
        return bool(self.accepted or self.counts.speaker_links or self.counts.linked_sources or self.counts.withdrawn)


ArchiveStage = Literal[
    "upload", "header", "source_discovery", "authorization", "prepare",
    "timeline", "record_parse", "dedup", "write", "speaker_links", "db_commit",
]


@dataclass
class ArchiveTiming:
    """One archive request; durations exclude unrelated work and never capture input values."""

    seconds: dict[ArchiveStage, float] = field(default_factory=dict)
    received_bytes: int = 0

    @contextmanager
    def stage(self, name: ArchiveStage) -> Iterator[None]:
        start = perf_counter()
        try:
            yield
        finally:
            self.seconds[name] = self.seconds.get(name, 0.0) + (perf_counter() - start)


def _memory_id(subject_id: str, source: SourcePair, source_id: str) -> str:
    key = json.dumps([subject_id, source.bot_qq, source.owner_qq, source_id], separators=(",", ":"))
    return "mem_as_" + hashlib.sha256(key.encode()).hexdigest()[:56]


def _import_key(source: SourcePair, source_id: str) -> str:
    return hashlib.sha256(f"astrbot:{source.bot_qq}:{source.owner_qq}:{source_id}".encode()).hexdigest()


async def lock_archive_account(session: AsyncSession, owner_qq: str) -> None:
    """Serialize writes to the same verified archive owner, including after account splits."""
    await session.execute(select(func.pg_advisory_xact_lock(
        func.hashtextextended(f"ling:astrbot-memory:{owner_qq}", 0),
    )))


async def process_archive(
    session: AsyncSession,
    *,
    archive: Archive,
    target: ImportTarget,
    now: datetime,
    retention_days: int,
    reviewed_at: datetime | None = None,
    write: bool = False,
    timing: ArchiveTiming | None = None,
) -> ImportResult:
    timing = timing if timing is not None else ArchiveTiming()
    cutoff = now - timedelta(days=retention_days)
    review_time = reviewed_at or now
    skip_reasons: Counter[SkipReason] = Counter()
    scope_skip_reasons: dict[str, Counter[SkipReason]] = {}
    sample: list[ImportSample] = []
    from ling.domains.memory import archive_lineage as lineage
    from ling.domains.memory.archive_gists import MAX_SUMMARY, queue_import

    total = duplicates = accepted = speaker_links = experiences = needs_model = 0
    changed = 0
    seen_mappings = {key for key, _ in target.restricted_links} | set(target.inherited_forgets)
    linked_sources = len(seen_mappings)
    accepted_scopes: Counter[str] = Counter()
    with timing.stage("prepare"):
        if write:
            await lock_archive_account(session, archive.source.owner_qq)
            await lineage.withdraw(session, target)
        else:
            await session.execute(CreateTable(_PREVIEW_IDS))
    from ling.infra.group_identity import archive_cutoffs

    owner = target.destination.subject_id
    cutoffs = await archive_cutoffs(session, target.actor_id, owner) if target.include_group else {}
    touched_groups: set[str] = set()
    replaced = await lineage.earlier_replacements(session, target.destination.subject_id)
    with timing.stage("timeline"):
        has_speakers = await _stage_speaker_sources(session, archive, target)
    while True:
        with timing.stage("record_parse"):
            batch = await run_in_threadpool(list, islice(archive.records, RECORD_BATCH_SIZE))
        if not batch:
            break
        total += len(batch)
        with timing.stage("dedup"):
            candidates: dict[str, ArchiveRecord] = {}
            roots: dict[str, str] = {}
            accepted_rows: list[tuple[ArchiveRecord, lineage.Addresses]] = []
            lookup: set[str] = set()
            for record in batch:
                if record is not None and archive.inventory:
                    record = archive.inventory.dated(record)
                reason = "invalid_record" if record is None else record.skip_reason(
                    archive.source, now=now, reviewed_at=review_time, retention_cutoff=cutoff,
                )
                if reason is None and record is not None and record.is_group:
                    if not target.include_group:
                        reason = "group_not_selected"
                    elif (before := cutoffs.get(record.group_id)) and (
                        record.occurred_at is None or min(record.created_at, record.occurred_at) <= before
                    ):
                        reason = "forgotten"
                    else:
                        touched_groups.add(record.group_id)
                if reason is None and record is not None and archive.inventory:
                    reason = archive.inventory.check(record)
                if reason is not None:
                    skip_reasons[reason] += 1
                    scope = record.scope if record is not None and record.scope in {"private", "group"} else "unknown"
                    scope_skip_reasons.setdefault(scope, Counter())[reason] += 1
                    continue
                assert record is not None
                addresses = lineage.addresses(archive, target.library, record)
                accepted_rows.append((record, addresses))
                lookup.update(addresses.lookup())
            resolved = await lineage.resolve(session, target.destination.subject_id, lookup)
            mappings: dict[str, str] = {}
            for record, addresses in accepted_rows:
                chain = addresses.confirmed(resolved)
                root = resolved.root(chain)
                if resolved.forgotten.intersection((*chain, root)):
                    skip_reasons["forgotten"] += 1
                    scope_skip_reasons.setdefault(record.scope, Counter())["forgotten"] += 1
                    continue
                if replaced.intersection((*chain, root)):
                    skip_reasons["inactive"] += 1
                    scope_skip_reasons.setdefault(record.scope, Counter())["inactive"] += 1
                    continue
                known = resolved.existing.get(root)
                mid = known.id if known else lineage.row_id(archive.source, target, record, root)
                for alias in chain:
                    if alias == root or alias in resolved.aliases or alias in seen_mappings:
                        continue
                    if alias in resolved.existing:
                        continue
                    mappings[alias] = root
                    seen_mappings.add(alias)
                if known and known.text_hash != hashlib.sha256(record.content.encode()).hexdigest():
                    changed += 1
                if mid in candidates:
                    duplicates += 1
                    if not known and candidates[mid].content != record.content:
                        changed += 1
                    continue
                candidates[mid] = record
                roots[mid] = root
            if not candidates:
                continue
            linked_sources += len(mappings)
            if write:
                await lineage.remember(session, mappings)
        if write:
            with timing.stage("write"):
                inserted_ids, inserted_scopes = await _insert_memories(
                    session, source=archive.source, target=target, candidates=candidates,
                    retention_days=retention_days, roots=roots, digest=archive.digest,
                )
            inserted = len(inserted_ids)
            summaries = [
                mid for mid in inserted_ids if candidates[mid].is_summary and not candidates[mid].is_group
            ]
            direct = [mid for mid in summaries if len(candidates[mid].content) <= MAX_SUMMARY]
            experiences += len(direct)
            needs_model += len(summaries) - len(direct)
            if target.window_id and target.window_stamp:
                await queue_import(
                    session, target.destination.subject_id, target.window_id, target.window_stamp, direct,
                )
            accepted += inserted
            accepted_scopes.update(inserted_scopes)
            duplicates += len(candidates) - inserted
            if has_speakers:
                with timing.stage("speaker_links"):
                    speaker_links += await _speaker_links(session, archive.source, target, candidates, write=True)
            continue

        with timing.stage("dedup"):
            # The transaction's temporary index deduplicates across batches without retaining all IDs in the API process.
            fresh = set(await session.scalars(
                insert(_PREVIEW_IDS).on_conflict_do_nothing().returning(_PREVIEW_IDS.c.id),
                [{"id": memory_id} for memory_id in candidates],
            ))
            duplicates += len(candidates) - len(fresh)
            if not fresh:
                continue
            existing = set(await session.scalars(
                select(MemoryRow.id).where(MemoryRow.id.in_(fresh))
            ))
            duplicates += len(existing)
            accepted += len(fresh) - len(existing)
            for memory_id in fresh - existing:
                item = candidates[memory_id]
                accepted_scopes[item.scope] += 1
                if item.is_summary and not item.is_group:
                    if len(item.content) <= MAX_SUMMARY:
                        experiences += 1
                    else:
                        needs_model += 1
        if has_speakers:
            with timing.stage("speaker_links"):
                speaker_links += await _speaker_links(
                    session, archive.source, target, {mid: candidates[mid] for mid in fresh},
                    existing_ids=existing,
                )
        if len(sample) < PREVIEW_LIMIT:
            for memory_id, record in candidates.items():
                if memory_id in fresh and memory_id not in existing:
                    sample.append(_sample(record))
                    if len(sample) == PREVIEW_LIMIT:
                        break
    if write and touched_groups:
        current = await archive_cutoffs(session, target.actor_id, owner, touched_groups, final=True)
        if any(current.get(gid) != cutoffs.get(gid) for gid in touched_groups):
            raise ArchiveError("导入期间群遗忘范围有变化，请重新预览")
    return ImportResult(
        counts=ImportCounts(
            total=total,
            duplicates=duplicates,
            skipped=sum(skip_reasons.values()),
            skip_reasons=dict(skip_reasons),
            scope_counts=dict(accepted_scopes),
            scope_skip_reasons={scope: dict(reasons) for scope, reasons in scope_skip_reasons.items()},
            speaker_links=speaker_links, experiences=experiences, needs_model=needs_model,
            changed=changed, linked_sources=linked_sources, inherited_forgets=len(target.inherited_forgets),
            withdrawn=len(target.withdrawals),
            formats=dict(archive.inventory.formats) if archive.inventory else {},
            incomplete=sorted(archive.inventory.incomplete) if archive.inventory else [],
            source_persona=target.source_persona, library=target.library,
        ),
        accepted=accepted,
        sample=sample,
    )


async def _stage_speaker_sources(session: AsyncSession, archive: Archive, target: ImportTarget) -> bool:
    iterator = timeline_sources(
        archive.file, bot_qq=archive.source.bot_qq, owner_qq=archive.source.owner_qq,
        include_group=target.include_group, max_record_bytes=MAX_RECORD_BYTES,
    )
    try:
        batch = await run_in_threadpool(list, islice(iterator, 1000))
        if not batch:
            return False
        await session.execute(CreateTable(SPEAKER_SOURCES))
        statement = store_timeline_sources()
        while batch:
            await session.execute(statement, batch)
            batch = await run_in_threadpool(list, islice(iterator, 1000))
        return True
    finally:
        iterator.close()


async def _speaker_links(
    session: AsyncSession, source: SourcePair, target: ImportTarget,
    candidates: dict[str, ArchiveRecord], *, write: bool = False,
    existing_ids: set[str] | None = None,
) -> int:
    summaries = {mid: r for mid, r in candidates.items() if r.is_summary and r.source_event_ids}
    if not summaries:
        return 0
    owner = target.destination.subject_id
    existing = set(summaries) if write else summaries.keys() & (existing_ids or set())
    if existing:
        # Group/private evidence and retraction checks remain in SQL. Limit their
        # input by primary key first so stale stats cannot choose a subject- or
        # archived_at-first scan of the whole library once per batch.
        keyed = select(
            MemoryRow.id, MemoryRow.text, MemoryRow.source_event_ids, MemoryRow.import_source,
            MemoryRow.visibility, MemoryRow.source_visibility, MemoryRow.subject_id,
            MemoryRow.retracted, MemoryRow.archived_at, MemoryRow.supersedes, MemoryRow.source_account,
        ).where(
            MemoryRow.id == any_(bindparam("summary_ids", list(existing), type_=ARRAY(String))),
        ).cte("batch_summaries").prefix_with("MATERIALIZED")
        c = keyed.c
        rows = (await session.execute(select(
            c.id, c.text, c.source_event_ids, c.import_source, c.visibility, c.source_visibility,
        ).where(
            c.subject_id == owner, c.retracted.is_(False), c.archived_at.is_(None),
            c.supersedes.is_(None), c.source_account == f"{target.instance_id}:{source.owner_qq}",
        ))).all()
        allowed = {
            row.id for row in rows
            if row.text == summaries[row.id].content
            and row.import_source and row.import_source.get("source") == SOURCE
            and row.import_source.get("session_id") == summaries[row.id].session_id
            and row.import_source.get("scope") == summaries[row.id].scope
            and row.import_source.get("platform") == summaries[row.id].platform
            and row.visibility == row.source_visibility == (
                Visibility.group_scope if summaries[row.id].is_group else Visibility.subject_private
            )
            and all(
                f"{_ref_prefix(source, target, summaries[row.id])}:event:{ref}" in row.source_event_ids
                for ref in summaries[row.id].source_event_ids
            )
        }
        summaries = {mid: r for mid, r in summaries.items() if mid not in existing or mid in allowed}
    references = sorted({ref for record in summaries.values() for ref in record.source_event_ids if ref.isprintable()})
    if not references:
        return 0
    timeline = SPEAKER_SOURCES.c
    params = bindparam("source_ids", value=references, type_=ARRAY(String))
    evidence = {
        row.id: row for row in (await session.execute(select(SPEAKER_SOURCES).where(
            timeline.id == any_(params), timeline.ambiguous.is_(False), timeline.account.is_not(None),
        ))).all()
    }
    links: dict[tuple[str, str], Row[Any]] = {}
    for mid, record in summaries.items():
        for ref in record.source_event_ids:
            observation = evidence.get(ref)
            if observation is None or (
                (observation.scope, observation.session_id, observation.platform)
                != (record.scope, record.session_id, record.platform)
            ) or observation.label not in record.content:
                continue
            parts = [source.bot_qq, target.instance_id, record.platform, record.session_id, observation.account]
            if target.library or record.persona_id:
                parts.extend([target.library, record.persona_id])
            identity = "\x1f".join(parts)
            key = "archive_speaker:" + hashlib.sha256(identity.encode()).hexdigest()
            links.setdefault((mid, key), observation)
    if not links:
        return 0
    keys = list({key for _, key in links})
    if write:
        await session.execute(insert(EntityRow).on_conflict_do_nothing(
            constraint="uq_entities_subject_source",
        ), [
            {"id": new_id("ent"), "subject_id": owner, "source_key": key, "kind": "person", "name": ""}
            for key in keys
        ])
    entity_rows = (await session.execute(select(EntityRow.source_key, EntityRow.id).where(
        EntityRow.subject_id == owner, EntityRow.source_key == any_(bindparam("keys", keys, type_=ARRAY(String))),
    ))).tuples().all()
    entity_ids = {key: entity_id for key, entity_id in entity_rows if key is not None}
    if write:
        stmt = insert(MemoryEntityRow).on_conflict_do_nothing().returning(MemoryEntityRow.memory_id)
        created = await session.scalars(stmt, [
            {"memory_id": mid, "entity_id": entity_ids[key], "role": "speaker",
             "source_reference": observation.id, "source_label": observation.label}
            for (mid, key), observation in links.items()
        ])
        return len(list(created))
    if not entity_ids:
        return len(links)
    # Prefer the memory-leading primary key over the entity index: a popular
    # speaker can have links throughout the archive, not just in this batch.
    batch_links = select(
        MemoryEntityRow.memory_id, MemoryEntityRow.entity_id, MemoryEntityRow.record_type,
    ).where(
        MemoryEntityRow.memory_id == any_(bindparam("linked_mids", list(summaries), type_=ARRAY(String))),
    ).cte("batch_links").prefix_with("MATERIALIZED")
    c_links = batch_links.c
    joined_links = (await session.execute(select(c_links.memory_id, c_links.entity_id).where(
        c_links.record_type == "memory",
        c_links.entity_id == any_(bindparam("entity_ids", list(entity_ids.values()), type_=ARRAY(String))),
    ))).tuples().all()
    existing_links = {(memory_id, entity_id) for memory_id, entity_id in joined_links}
    return sum((mid, entity_ids.get(key)) not in existing_links for mid, key in links)


def _sample(record: ArchiveRecord) -> ImportSample:
    return ImportSample(
        plugin=record.source_plugin,
        source_id=record.id,
        kind="episode" if record.is_summary else "assertion",
        text=record.content[:400],
        occurred_at=record.occurred_at,
        created_at=record.created_at,
        valid_until=record.valid_to,
        scope="group" if record.is_group else "private",
    )


async def _ensure_group_window(
    session: AsyncSession,
    *,
    target: ImportTarget,
    record: ArchiveRecord,
) -> str:
    """The explicitly reviewed archive agrees on account, but never establishes a send route."""
    from ling.infra.platform_window import resolve_platform_window

    ref = f"{target.instance_id}:group:{record.group_id}"
    window, _ = await resolve_platform_window(
        session, actor_id=target.actor_id, persona_id=target.persona_id,
        subject_id=target.destination.subject_id, channel="onebot", reference=ref,
        account=target.destination.bot_qq, instance_key=None,
    )
    return window.id


def _ref_prefix(source: SourcePair, target: ImportTarget, record: ArchiveRecord) -> str:
    living = record.export_format in {"livingmemory", "csv"}
    if not living and not target.library and not record.persona_id:
        return f"astrbot:{source.bot_qq}:{source.owner_qq}"
    # Local event numbers are meaningful only within the original archive.
    namespace = json.dumps(["lm" if living else "mc", target.library, record.owner_bot_id,
                            source.owner_qq, record.session_id, record.persona_id])
    return "astrbot:" + hashlib.sha256(namespace.encode()).hexdigest()[:24]


async def _insert_memories(
    session: AsyncSession,
    *,
    source: SourcePair,
    target: ImportTarget,
    candidates: dict[str, ArchiveRecord],
    retention_days: int,
    roots: dict[str, str],
    digest: str,
) -> tuple[list[str], Counter[str]]:
    rows = []
    from ling.domains.memory.archive_formats import LM_SOURCE
    from ling.domains.memory.archive_lineage import replaced_keys
    from ling.domains.memory.entities import EntityService

    entity_service = EntityService(session)
    batch = hashlib.sha256(json.dumps([
        digest, target.destination.subject_id, target.binding_id, target.binding_revision, source.owner_qq, source.bot_qq,
        target.library, target.source_persona, target.actor_id, target.persona_id, target.window_id,
    ]).encode()).hexdigest()
    bound = datetime.fromisoformat(target.binding_revision)
    proof = f"{target.binding_id}@{int(bound.timestamp()) * 1_000_000 + bound.microsecond}"
    group_windows: dict[str, str] = {}
    group_entities: dict[str, str] = {}
    for record in candidates.values():
        if not record.is_group:
            continue
        if record.group_id not in group_windows:
            group_windows[record.group_id] = await _ensure_group_window(
                session, target=target, record=record,
            )
        if record.group_id not in group_entities:
            entity = await entity_service.upsert_group(
                subject_id=target.destination.subject_id,
                window_id=group_windows[record.group_id],
                group_id=record.group_id,
                display_name=record.group_name,
                aliases=[record.group_name, record.group_id, record.session_id],
            )
            group_entities[record.group_id] = entity.id
    for memory_id, record in candidates.items():
        is_group = record.is_group
        living = record.export_format in {"livingmemory", "csv"}
        ref = _ref_prefix(source, target, record)
        visibility = Visibility.group_scope.value if is_group else Visibility.subject_private.value
        rows.append({
            "id": memory_id,
            "subject_id": target.destination.subject_id,
            "kind": "episode" if record.is_summary else "assertion",
            "text": record.content,
            "origin": Origin.model_inference.value if record.is_summary else Origin.user_statement.value,
            "visibility": visibility,
            "source_account": f"{target.instance_id}:{source.owner_qq}",
            "source_visibility": visibility,
            "source_window_id": group_windows.get(record.group_id) if is_group else None,
            "confidence": record.confidence,
            "source_event_ids": [
                f"{ref}:memory:{record.id}",
                *(f"{ref}:event:{item}" for item in record.source_event_ids),
                *(f"{ref}:message:{item}" for item in record.source_message_ids),
            ],
            "valid_from": record.valid_from,
            "valid_until": record.valid_to,
            "created_at": record.created_at,
            "updated_at": record.updated_at,
            "retention_days": retention_days,
            "import_key": roots[memory_id],
            "import_batch": batch,
            "import_proof": proof if not is_group else None,
            "import_source": {
                "batch_version": "1",
                "source": LM_SOURCE if living else SOURCE,
                "source_plugin": record.source_plugin,
                "export_format": record.export_format,
                **({"topic_offsets": record.topic_offsets} if record.topic_offsets else {}),
                "persona_id": record.persona_id,
                "library": target.library,
                "original_session": record.original_session or None,
                "document_id": record.document_id or None,
                "replaces": replaced_keys(source, target.library, record),
                "target_actor": target.actor_id,
                "target_persona": target.persona_id,
                "target_window": target.window_id if not is_group else None,
                "sayability": record.sayability,
                "record_id": record.id,
                "memory_type": record.memory_type,
                "scope": record.scope,
                "group_id": record.group_id,
                "group_name": record.group_name,
                "visibility": record.visibility,
                "platform": record.platform,
                "session_id": record.session_id,
                "bot_qq": record.owner_bot_id,
                # The selected scope is not proof of a missing exporter field.
                **({"selected_bot_qq": source.bot_qq} if source.bot_qq and not record.owner_bot_id else {}),
                "owner_qq": source.owner_qq,
                "occurred_at": record.occurred_at.isoformat() if record.occurred_at else None,
                "created_at": record.created_at.isoformat(),
                "updated_at": record.updated_at.isoformat(),
                "valid_from": record.valid_from.isoformat() if record.valid_from else None,
                "valid_to": record.valid_to.isoformat() if record.valid_to else None,
            },
        })
    stmt = insert(MemoryRow).on_conflict_do_nothing(index_elements=[MemoryRow.id]).returning(MemoryRow.id)
    inserted_ids = list(await session.scalars(stmt, rows))
    scopes: Counter[str] = Counter()
    links = []
    for memory_id in inserted_ids:
        record = candidates[memory_id]
        scopes[record.scope] += 1
        if record.is_group and record.group_id in group_entities:
            links.append({
                "memory_id": memory_id,
                "entity_id": group_entities[record.group_id],
                "role": "with",
            })
    if links:
        await session.execute(
            insert(MemoryEntityRow).on_conflict_do_nothing(),
            links,
        )
    return inserted_ids, scopes
