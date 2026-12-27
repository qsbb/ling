"""Decode official plugin exports into the existing streaming import protocol.

The temporary stream contains validated rows and speaker attribution. Its
inventory is complete (including ACLs at EOF) before any samples are read.
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryFile
from typing import BinaryIO

import ijson

from ling.domains.memory.astrbot_import import (
    MAX_RECORD_BYTES,
    ArchiveError,
    ArchiveHeader,
    ArchiveRecord,
    AstrBotNativeHeader,
    SkipReason,
    _decode,
    _migration_record,
    _native_memory,
    read_archive_header,
)
from ling.infra.models import utcnow

LM_SOURCE = "astrbot_livingmemory"
_CSV = (
    "original_id", "content", "importance", "session_id", "persona_id", "memory_type",
    "status", "topics", "key_facts", "metadata", "source_messages",
)
_PRIVATE = {"friendmessage", "privatemessage", "private", "friend"}
_GROUP = {"groupmessage", "group", "groupchat"}
_QQ = re.compile(r"[1-9][0-9]{4,19}")
_PLATFORMS = {"aiocqhttp", "onebot", "qq"}
_OTHER_PLATFORMS = {"discord", "telegram", "wechat", "weixin", "slack", "matrix", "kook"}
_DISABLED = {"false", "0", "off", "no"}


def _off(value: object) -> bool:
    return value is not None and (
        str(value).strip().lower() in _DISABLED or (not isinstance(value, str) and not value)
    )


def _timestamp(value: object) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise ValueError
    if isinstance(value, (int, float)) or re.fullmatch(r"\d+(?:\.\d+)?", str(value)):
        try:
            return datetime.fromtimestamp(float(str(value)), UTC)
        except OSError as exc:
            raise ValueError from exc
    parsed = datetime.fromisoformat(str(value))
    # LivingMemory's storage_created_at can be a SQLite CURRENT_TIMESTAMP.
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _sid(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return ""
    return str(value).strip()


def _ids(value: object) -> list[str]:
    return [_sid(i) for i in value if _sid(i)] if isinstance(value, list) else []


def _topics(text: str, *fields: object) -> list[int]:
    # Ordinary topic links already match phrases of three or more characters.
    # Keep offsets, never a plugin label that is absent from the visible text.
    if not isinstance(text, str):
        raise ValueError
    labels = {s for field in fields for s in _ids(field) if re.fullmatch(r"[\u4e00-\u9fff]{2}", s)}
    return sorted({i for label in labels if (i := text.find(label)) >= 0})


def _restricted(meta: dict) -> bool:
    visibility = str(meta.get("visibility") or "public").strip().lower()
    return visibility not in {"public", "private"} or (
        visibility == "private" and _off(meta.get("disclosed"))
    )


def _inactive(meta: dict) -> bool:
    return str(meta.get("status") or "active").lower() != "active" or any(
        meta.get(k) for k in ("superseded_by", "superseded_at", "archived_at", "deleted_at", "forgotten_at")
    )


def _platform(session: str, hints: list[str]) -> str:
    # A platform instance is configurable. A positive contrary platform
    # declaration takes precedence over a QQ-shaped number.
    adapter = session.partition(":")[0].lower()
    if adapter in _OTHER_PLATFORMS:
        return "unknown"
    values = {s.lower() for s in hints if s and s.lower() != "default"}
    if values and values <= _PLATFORMS:
        return sorted(values)[0]
    if not values and adapter in _PLATFORMS | {"default"}:
        return adapter if adapter in _PLATFORMS else "qq"
    return "unknown"


def _limits(start: datetime | None, end: datetime | None, other_start: datetime | None, other_end: datetime | None):
    return (
        max((v for v in (start, other_start) if v), default=None),
        min((v for v in (end, other_end) if v), default=None),
    )


def _lm(row: dict, *, csv_file: bool = False) -> ArchiveRecord:
    meta = row.get("metadata", {})
    messages = row.get("source_messages", [])
    if not isinstance(meta, dict) or not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
        raise ValueError
    ident = _sid(row.get("original_id"))
    if not re.fullmatch(r"[1-9][0-9]*", ident):
        raise ValueError
    original = _sid(row.get("session_id") or meta.get("session_id"))
    window = meta.get("source_window")
    if not isinstance(window, dict):
        window = {}
    sessions = {_sid(m.get("session_id")) for m in messages if m.get("session_id")}
    sessions.update(_ids([meta.get("source_session_id"), window.get("session_id")]))
    for previous_window in meta.get("source_windows") or ():
        if isinstance(previous_window, dict) and previous_window.get("session_id"):
            sessions.add(_sid(previous_window["session_id"]))
    if original and not original.startswith("livingmemory:"):
        sessions.add(original)
    session = next(iter(sessions)) if len(sessions) == 1 else ""
    if original.startswith("livingmemory:channel:") and not sessions:
        _, _, channel, group_id = original.split(":", 3)
        session = f"{channel}:GroupMessage:{group_id}"
    instance, _, rest = session.partition(":")
    kind, _, peer = rest.partition(":")
    group = kind.lower() in _GROUP
    trusted = bool(instance and _QQ.fullmatch(peer) and kind.lower() in _PRIVATE | _GROUP)
    hints = [_sid(meta.get("platform")), _sid(row.get("platform"))]
    persona = _sid(row.get("persona_id") or meta.get("persona_id"))
    if meta.get("persona_id") and _sid(meta["persona_id"]) != persona:
        trusted = False
    if meta.get("session_id") and _sid(meta["session_id"]) != original:
        trusted = False
    if original.startswith(("livingmemory:user:", "livingmemory:channel:")):
        role, _, scoped_peer = original.rpartition(":")
        if (scoped_peer != peer or group != original.startswith("livingmemory:channel:")
                or role.rsplit(":", 1)[-1].lower() in _OTHER_PLATFORMS):
            trusted = False
    if meta.get("group_id") and (not group or _sid(meta["group_id"]) != peer):
        trusted = False
    times: list[datetime] = []
    for m in messages:
        hints.append(_sid(m.get("platform")))
        details = m.get("metadata") if isinstance(m.get("metadata"), dict) else {}
        is_bot = m.get("role") in {"assistant", "bot", "actor"} or details.get("is_bot_message") is True
        if m.get("group_id") and (not group or _sid(m.get("group_id")) != peer):
            trusted = False
        if not group and not is_bot and _sid(m.get("sender_id")) not in ("", "unknown", peer):
            trusted = False
        if m.get("timestamp") and (stamp := _timestamp(m["timestamp"])):
            times.append(stamp)
    created = _timestamp(meta.get("create_time") or row.get("storage_created_at"))
    if not created and times:
        created = max(times)
    if not created:
        raise ValueError
    bot = _sid(meta.get("owner_bot_id") or row.get("owner_bot_id"))
    if bot and not _QQ.fullmatch(bot):
        trusted = False
    platform = _platform(session, hints) if trusted else "unknown"
    inactive = _inactive(meta) or _inactive(row)
    hidden = _restricted(meta) or _restricted(row) or (
        group and any(str(d.get("visibility")).lower() == "private" for d in (row, meta))
    )
    replacements = _ids(meta.get("superseded_memory_ids")) + _ids(meta.get("consolidated_from"))
    return ArchiveRecord(
        id=ident, source_plugin="livingmemory", document_id=ident, persona_id=persona,
        # A migrated Companion document retains the original user/channel
        # scope. Only the concrete UMO below establishes its audience.
        export_format="csv" if csv_file else "livingmemory", original_session=original or session,
        memory_type="conversation_summary", subject_kind="bot" if group else "user",
        subject_id=bot if group else peer, object_kind="group" if group else "user", object_id=peer,
        scope="group" if group else "private", group_id=peer if group else "",
        platform=platform, session_id=session or original or "unknown", owner_bot_id=bot,
        visibility="group_public" if group else "private_pair", sayability="never" if hidden else "indirect",
        sensitivity="internal", reality_level="imported_summary", lifecycle="stable_memory",
        validity_status="inactive" if inactive else "active", review_status="auto",
        content=row["content"], confidence=0.5, created_at=created,
        updated_at=_timestamp(meta.get("update_time") or row.get("storage_updated_at")) or created,
        occurred_at=_timestamp(meta.get("occurred_at")), valid_from=_timestamp(meta.get("valid_from")),
        valid_to=_timestamp(meta.get("valid_to") or meta.get("expires_at")),
        source_event_ids=[], source_message_ids=list(dict.fromkeys(
            mid for m in messages if (mid := _sid(m.get("id"))) and mid != "0"
        )),
        replaces=replacements, topic_offsets=_topics(row["content"], row.get("topics"), meta.get("topics")),
    )


def _companion(row: dict, *, panel: bool = False) -> ArchiveRecord:
    meta = row.get("metadata") or {}
    if not isinstance(meta, dict):
        raise ValueError
    if panel and not row.get("platform"):
        row["platform"] = _platform(_sid(row.get("session_id")), [_sid(meta.get("platform"))])
    record = _native_memory(row)
    if not record:
        raise ValueError
    migrated = _sid(row.get("source_plugin")) == "livingmemory"
    lm = meta.get("livingmemory_metadata", {})
    if migrated and not isinstance(lm, dict):
        raise ValueError
    data = {
        "export_format": "panel" if panel else "portable",
        "persona_id": _sid(meta.get("source_persona_id") or row.get("persona_id") or meta.get("persona_id")),
        "source_plugin": _sid(row.get("source_plugin")) or "memory_companion",
        "topic_offsets": _topics(record.content, row.get("tags"), meta.get("topics"), lm.get("topics") if migrated else None),
        "replaces": _ids([row.get("supersedes_id")]),
        "original_session": "", "document_id": "",
    }
    if (
        _platform(record.session_id, [record.platform, _sid(meta.get("platform"))]) == "unknown"
        or (row.get("owner_bot_id") and meta.get("owner_bot_id") and
            _sid(meta["owner_bot_id"]) != record.owner_bot_id)
        or (row.get("persona_id") and meta.get("persona_id") and
            _sid(row["persona_id"]) != _sid(meta["persona_id"]))
    ):
        data["platform"] = "unknown"
    if migrated:
        data["original_session"] = _sid(meta.get("livingmemory_original_session_id")) or record.session_id
        if meta.get("source_table") == "documents" and re.fullmatch(r"[1-9]\d*", _sid(meta.get("source_row_id"))):
            data["document_id"] = _sid(meta.get("source_row_id"))
        if _inactive(lm):
            data["validity_status"] = "inactive"
        start, end = _limits(
            record.valid_from, record.valid_to, _timestamp(lm.get("valid_from")),
            _timestamp(lm.get("valid_to") or lm.get("expires_at")),
        )
        data.update(valid_from=start, valid_to=end)
        if _restricted(lm) or meta.get("livingmemory_original_visibility") == "internal":
            data["sayability"] = "never"
    if meta.get("superseded_by") or row.get("superseded_by"):
        data["validity_status"] = "inactive"
    if row.get("mention_policy") == "never" or meta.get("mention_policy") == "never":
        data["sayability"] = "never"
    return ArchiveRecord.model_validate({**record.model_dump(), **data})


def _csv_rows(file: BinaryIO) -> Iterator[dict]:
    # The standard reader defaults to 128 KiB even for a quoted conversation.
    # It exposes a process-wide limit, so only raise it to the importer ceiling.
    if csv.field_size_limit() < MAX_RECORD_BYTES:
        csv.field_size_limit(MAX_RECORD_BYTES)
    reader = io.TextIOWrapper(file, encoding="utf-8-sig", newline="")
    try:
        rows = csv.DictReader(reader, strict=True)
        if tuple(rows.fieldnames or ()) != _CSV:
            raise ArchiveError("unsupported_archive")
        for row in rows:
            try:
                for key in ("content", "session_id", "persona_id", "memory_type", "status"):
                    if len(row[key]) >= 2 and row[key][0] == "'" and row[key][1] in "=+-@\t\r":
                        row[key] = row[key][1:]
                for key in ("metadata", "source_messages", "topics", "key_facts"):
                    row[key] = json.loads(row[key])
                yield row
            except (TypeError, ValueError, RecursionError):
                yield {}
    finally:
        reader.detach()


def _json_header(file: BinaryIO) -> str:
    # Do not rely on property order. Scan the envelope first, then stream
    # individual records with no dependency on the array fitting in memory.
    file.seek(0)
    if file.read(3) != b"\xef\xbb\xbf":
        file.seek(0)
    start = file.tell()
    attrs: dict = {}
    fields: set[str] = set()
    count = 0
    for prefix, event, value in ijson.parse(file, use_float=True):
        if not prefix and event == "map_key":
            if value in fields:
                raise ArchiveError("unsupported_archive")
            fields.add(value)
        if prefix in ("format", "schema", "schema_version", "count", "memory_count"):
            attrs[prefix] = value
        if prefix == "memories" and event == "start_array":
            attrs["array"] = True
        if prefix == "memories.item" and event not in {"end_map", "end_array", "map_key"}:
            count += 1
    if attrs.get("format") == "livingmemory" and type(attrs.get("schema_version")) is int and attrs["schema_version"] == 1:
        kind, declared = "livingmemory", attrs.get("memory_count")
    elif attrs.get("schema") == "memory_companion.memories_export.v1":
        kind, declared = "panel", attrs.get("count")
    else:
        raise ArchiveError("unsupported_archive")
    if not attrs.get("array") or type(declared) is not int or declared != count:
        raise ArchiveError("incomplete_archive")
    file.seek(start)
    return kind


@dataclass
class Inventory:
    formats: Counter[str] = field(default_factory=Counter)
    blocked: set[tuple[str, str]] = field(default_factory=set)
    holds: dict[tuple[str, ...], SkipReason] = field(default_factory=dict)
    withdrawn: list[ArchiveRecord] = field(default_factory=list)
    incomplete: set[str] = field(default_factory=set)
    limits: dict[tuple[str, ...], tuple[datetime | None, datetime | None]] = field(default_factory=dict)
    copies: dict[tuple[str, ...], set[tuple[str, str]]] = field(default_factory=dict)

    @staticmethod
    def _document(record: ArchiveRecord, bot_qq: str) -> tuple[str, ...]:
        peer = record.group_id if record.is_group else record.subject_id
        return record.scope, peer, bot_qq, record.original_session, record.persona_id, record.document_id

    def companion_refs(self, record: ArchiveRecord, bot_qq: str) -> set[tuple[str, str]]:
        if not record.document_id:
            return set()
        return self.copies.get(self._document(record, bot_qq), set())

    @staticmethod
    def _addresses(record: ArchiveRecord) -> Iterator[tuple[str, ...]]:
        if record.document_id:
            yield "lm", record.original_session, record.persona_id, record.document_id
        if record.export_format in {"portable", "panel", "migration"}:
            yield "mc", record.session_id, record.owner_bot_id, record.persona_id, record.id

    def observe(self, record: ArchiveRecord) -> None:
        """An explicit restriction wins over a copy regardless of file order."""
        def hold(item: ArchiveRecord, reason: SkipReason) -> None:
            for address in self._addresses(item):
                self.holds[address] = reason
            # Only retain identity fields needed to compare already imported rows.
            self.withdrawn.append(item.model_copy(update={
                "content": "", "source_event_ids": [], "source_message_ids": [], "replaces": [],
            }))

        # Record only the ids. A later file can prove that an earlier document
        # corresponds to a Companion id imported before Ling kept provenance.
        if record.is_document_copy():
            key = self._document(record, record.owner_bot_id)
            self.copies.setdefault(key, set()).add((record.id, record.session_id))
        if record.valid_from or record.valid_to:
            for key in self._addresses(record):
                self.limits[key] = _limits(*self.limits.get(key, (None, None)), record.valid_from, record.valid_to)
        if record.sayability not in {"direct", "indirect"} or record.sensitivity not in {"internal", "private", "public"}:
            hold(record, "restricted")
        elif record.review_status not in {"auto", "approved"}:
            hold(record, "not_reviewed")
        elif record.validity_status != "active" or record.lifecycle == "archived":
            hold(record, "inactive")
        elif record.valid_to and record.valid_to <= utcnow():
            hold(record, "expired")
        for old in previous(record):
            hold(old, "inactive")

    def dated(self, record: ArchiveRecord) -> ArchiveRecord:
        """An undated copy cannot extend an explicit validity period."""
        if not self.limits:
            return record
        start, end = record.valid_from, record.valid_to
        for key in self._addresses(record):
            if key in self.limits:
                start, end = _limits(start, end, *self.limits[key])
        if (start, end) == (record.valid_from, record.valid_to):
            return record
        return record.model_copy(update={"valid_from": start, "valid_to": end})

    def inspect(self, kind: str, row: dict) -> None:
        if kind == "acl_policy" and _off(row.get("recall_enabled")):
            self.blocked.add((_sid(row.get("window_scope")), _sid(row.get("window_id"))))
        if kind == "acl_rule" and not _off(row.get("enabled")) and row.get("effect") == "deny":
            owner = _sid(row.get("owner_scope")), _sid(row.get("owner_id"))
            reader = _sid(row.get("reader_scope")), _sid(row.get("reader_id"))
            if reader == owner or reader[1] in {"", "*"}:
                self.blocked.add(owner)

    def check(self, record: ArchiveRecord) -> SkipReason | None:
        peer = record.group_id if record.is_group else record.subject_id
        if (record.scope, peer) in self.blocked:
            return "restricted"
        for address in self._addresses(record):
            if address in self.holds:
                return self.holds[address]
        return None


def previous(record: ArchiveRecord) -> Iterator[ArchiveRecord]:
    for old in record.replaces:
        if old == record.id:
            continue
        yield record.model_copy(update={
            "id": old, "document_id": old if record.export_format in {"livingmemory", "csv"} else "",
        })


def _lines(file: BinaryIO, header: AstrBotNativeHeader, index: Inventory, out: BinaryIO) -> Iterator[dict]:
    seen: Counter[str] = Counter()
    while line := file.readline(MAX_RECORD_BYTES + 1):
        if len(line) > MAX_RECORD_BYTES:
            while line and not line.endswith(b"\n"):
                line = file.readline(65536)
            yield {}
            continue
        if not line.strip():
            continue
        decoded = _decode(line)
        try:
            entry = json.loads(decoded)
        except (ValueError, RecursionError):
            yield {}
            continue
        kind = entry.get("record_type") if isinstance(entry, dict) else None
        if not isinstance(kind, str) or not isinstance(entry.get("data"), dict):
            yield {}
            continue
        seen[kind] += 1
        row = entry["data"]
        if kind == "memory":
            yield row
        elif kind == "timeline":
            out.write(line.rstrip(b"\r\n") + b"\n")
        elif kind in {"acl_rule", "acl_policy"}:
            index.inspect(kind, row)
        elif kind not in {"relationship", "identity"}:
            yield {}
    for name, n in (header.counts or {}).items():
        if seen[name] != n:
            if name in {"acl_rule", "acl_policy"}:
                raise ArchiveError("incomplete_archive")
            index.incomplete.add(name)


def _prepared(record: ArchiveRecord, out: BinaryIO, index: Inventory) -> None:
    payload = b'{"record_type":"prepared","data":' + record.model_dump_json().encode() + b"}\n"
    if len(payload) > MAX_RECORD_BYTES:
        raise ValueError
    index.observe(record)
    out.write(payload)


def _migration(file: BinaryIO, header: ArchiveHeader, out: BinaryIO, index: Inventory) -> None:
    index.formats["migration"] += 1
    while line := file.readline(MAX_RECORD_BYTES + 1):
        if len(line) > MAX_RECORD_BYTES:
            while line and not line.endswith(b"\n"):
                line = file.readline(65536)
            out.write(b"null\n")
            continue
        if not line.strip():
            continue
        decoded = _decode(line)
        try:
            entry = json.loads(decoded)
            if isinstance(entry, dict) and entry.get("record_type") == "timeline":
                out.write(line.rstrip(b"\r\n") + b"\n")
                continue
            record = _migration_record(decoded)
            if not record.belongs_to(header):
                record = record.model_copy(update={"platform": "unknown"})
            _prepared(record, out, index)
        except (ValueError, TypeError, RecursionError):
            out.write(b"null\n")


def _convert(file: BinaryIO, out: BinaryIO, index: Inventory) -> None:
    first = file.readline(MAX_RECORD_BYTES + 1).removeprefix(b"\xef\xbb\xbf")
    file.seek(0)
    rows: Iterator[dict]
    if first.startswith(b"original_id,"):
        kind = "csv"
        rows = _csv_rows(file)
    else:
        try:
            header = read_archive_header(file)
        except ArchiveError:
            kind = _json_header(file)
            rows = ijson.items(file, "memories.item", use_float=True)
        else:
            if isinstance(header, ArchiveHeader):
                _migration(file, header, out, index)
                return
            kind = "portable"
            rows = _lines(file, header, index, out)
    index.formats[kind] += 1
    for row in rows:
        try:
            if not isinstance(row, dict):
                raise ValueError
            if kind in {"livingmemory", "csv"}:
                record = _lm(row, csv_file=kind == "csv")
            else:
                record = _companion(row, panel=kind == "panel")
            _prepared(record, out, index)
        except (KeyError, ValueError, TypeError, OverflowError, RecursionError):
            out.write(b"null\n")


def prepare(
    file: BinaryIO, out: BinaryIO, directory: Path | None = None,
) -> tuple[BinaryIO, ArchiveHeader | AstrBotNativeHeader, Inventory]:
    """A collection is a JSON line of byte lengths followed by the exact files."""
    index = Inventory()
    first = file.readline(MAX_RECORD_BYTES + 1)
    file.seek(0)
    try:
        try:
            header = read_archive_header(file)
        except ArchiveError as exc:
            if exc.detail == "invalid_encoding" and len(first) <= MAX_RECORD_BYTES:
                raise
        else:
            if isinstance(header, ArchiveHeader):
                index.formats["migration"] += 1
                return file, header, index
        file.seek(0)
        manifest = None
        if b"ling-astrbot-files" in first:
            with contextlib.suppress(ValueError, RecursionError):
                manifest = json.loads(first)
        if isinstance(manifest, dict) and manifest.get("format") == "ling-astrbot-files":
            file.seek(len(first))
            sizes = manifest.get("sizes")
            if manifest.get("version") != 1 or not isinstance(sizes, list) or not sizes:
                raise ArchiveError("unsupported_archive")
            for size in sizes:
                if type(size) is not int or size <= 0:
                    raise ArchiveError("incomplete_archive")
                with TemporaryFile(dir=directory) as part:
                    while size:
                        chunk = file.read(min(size, 1024 * 1024))
                        if not chunk:
                            raise ArchiveError("incomplete_archive")
                        part.write(chunk)
                        size -= len(chunk)
                    part.seek(0)
                    _convert(part, out, index)
            if file.read(1):
                raise ArchiveError("incomplete_archive")
        else:
            _convert(file, out, index)
        out.seek(0)
        return out, AstrBotNativeHeader(format="astrbot-memory-jsonl", version=1, record_type="header"), index
    except ArchiveError:
        raise
    except UnicodeDecodeError as exc:
        raise ArchiveError("invalid_encoding") from exc
    except (ValueError, TypeError, RecursionError, OverflowError, ijson.JSONError, csv.Error) as exc:
        raise ArchiveError("unsupported_archive") from exc
