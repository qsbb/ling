"""Archive identities are stable across exports, spelling changes and corrections."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace

from sqlalchemy import String, any_, bindparam, or_, select
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory.astrbot_import import (
    Archive,
    ArchiveRecord,
    ImportTarget,
    SourcePair,
    _import_key,
    _memory_id,
)
from ling.infra.models import MemoryImportAlias as Alias
from ling.infra.models import MemoryImportForgetMarker as Forgotten
from ling.infra.models import MemoryRow


def _hash(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def _companion_key(source: SourcePair, library: str, identifier: str) -> str:
    if library or source.persona_id:
        return _hash("companion", library, source.owner_qq, source.bot_qq, source.persona_id, identifier)
    return _import_key(source, identifier)


def _document_key(source: SourcePair, library: str, session: str, document_id: str) -> str:
    # Only a migrated documents row carries the same identity as original_id.
    # Atom and graph ids are local to their own tables.
    return _hash("livingmemory", library, source.owner_qq, session, source.persona_id, "documents", document_id)


def key_chain(source: SourcePair, library: str, record: ArchiveRecord) -> tuple[str, ...]:
    own = _companion_key(source, library, record.id)
    if not record.document_id:
        return (own,)
    origin = _document_key(source, library, record.original_session, record.document_id)
    return (origin,) if record.export_format in {"livingmemory", "csv"} else (origin, own)


def row_id(source: SourcePair, target: ImportTarget, record: ArchiveRecord, key: str) -> str:
    subject = target.destination.subject_id
    if key == _import_key(source, record.id):
        return _memory_id(subject, source, record.id)
    return "mem_as_" + _hash(subject, key)[:56]


@dataclass(frozen=True)
class Known:
    id: str
    text_hash: str
    corrected: bool
    source: dict


@dataclass
class Resolution:
    existing: dict[str, Known]
    forgotten: set[str]
    aliases: dict[str, str]

    def root(self, chain: tuple[str, ...]) -> str:
        if self.forgotten:
            for key in chain:
                root = self.aliases.get(key, key)
                if root in self.forgotten:
                    return root
        for key in chain:
            if key in self.aliases:
                return self.aliases[key]
            if key in self.existing:
                return key
        return chain[0]


@dataclass(frozen=True)
class Addresses:
    current: tuple[str, ...]
    legacy: tuple[tuple[str, str], ...]

    def lookup(self) -> tuple[str, ...]:
        return (*self.current, *(key for key, _ in self.legacy))

    def confirmed(self, resolved: Resolution) -> tuple[str, ...]:
        # A current import that explicitly had no persona shares the old
        # key format. Do not claim it for a different persona.
        if not self.legacy:
            return self.current
        keys = list(self.current)
        for key, session in self.legacy:
            old = resolved.existing.get(key)
            if key in resolved.forgotten or (
                old and "persona_id" not in old.source and old.source.get("session_id") == session
            ):
                keys.append(key)
        return tuple(keys)


def _expand(
    source: SourcePair, library: str, chain: tuple[str, ...], refs: set[tuple[str, str]],
) -> Addresses:
    if refs:
        companions = (_companion_key(source, library, key) for key, _ in sorted(refs))
        chain = tuple(dict.fromkeys((*chain, *companions)))
    if library or not source.persona_id:
        return Addresses(chain, ())
    legacy = tuple((_import_key(source, key), session) for key, session in sorted(refs))
    return Addresses(chain, legacy)


def addresses(archive: Archive, library: str, record: ArchiveRecord) -> Addresses:
    """Use the entire upload's explicit copy links before processing a single batch."""
    source = archive.source
    chain = key_chain(source, library, record)
    refs = archive.inventory.companion_refs(record, source.bot_qq) if archive.inventory else set()
    if record.export_format in {"portable", "panel"} and not refs and source.persona_id and not library:
        return Addresses(chain, ((_import_key(source, record.id), record.session_id),))
    return _expand(source, library, chain, refs)


def _documents(archive: Archive, target: ImportTarget) -> set[Addresses]:
    """Only consider copy proofs inside the selected audience and persona."""
    documents: set[Addresses] = set()
    if archive.inventory:
        source = archive.source
        for (scope, peer, bot, session, persona, doc), refs in archive.inventory.copies.items():
            if bot != source.bot_qq or persona != source.persona_id:
                continue
            if (scope == "group" and not target.include_group) or (scope == "private" and peer != source.owner_qq):
                continue
            origin = _document_key(source, target.library, session, doc)
            documents.add(_expand(source, target.library, (origin,), refs))
    return documents


async def resolve(db: AsyncSession, subject: str, keys: set[str]) -> Resolution:
    if not keys:
        return Resolution({}, set(), {})
    aliases = dict((await db.execute(select(Alias.alias_key, Alias.source_key).where(
        Alias.alias_key == any_(bindparam("alias_keys", list(keys), type_=ARRAY(String))),
    ))).tuples().all())
    all_keys = keys | set(aliases.values())
    forgotten = set(await db.scalars(select(Forgotten.source_key).where(
        Forgotten.source_key == any_(bindparam("marker_keys", list(all_keys), type_=ARRAY(String))),
    )))
    # Materialize the small indexed lookup before checking subject ownership.
    # PostgreSQL stats can lag during a large atomic import.
    indexed = select(
        MemoryRow.import_key, MemoryRow.id, MemoryRow.subject_id, MemoryRow.import_source,
        MemoryRow.supersedes, MemoryRow.retracted,
        _text_digest().label("digest"),
    ).where(
        MemoryRow.import_key == any_(bindparam("source_keys", list(all_keys), type_=ARRAY(String))),
    ).cte("batch_import_keys").prefix_with("MATERIALIZED")
    rows = await db.execute(select(indexed).where(indexed.c.subject_id == subject).order_by(
        indexed.c.retracted.desc(), indexed.c.id,
    ))
    existing = {
        r.import_key: Known(r.id, r.digest, bool(r.supersedes), r.import_source or {}) for r in rows
    }
    return Resolution(existing, forgotten, aliases)


def _text_digest():
    from sqlalchemy import func

    return func.encode(func.sha256(func.convert_to(MemoryRow.text, "UTF8")), "hex")


async def remember(db: AsyncSession, mappings: dict[str, str]) -> None:
    if mappings:
        await db.execute(insert(Alias).on_conflict_do_nothing(), [
            {"alias_key": key, "source_key": source} for key, source in mappings.items()
        ])


async def family(db: AsyncSession, source_key: str) -> set[str]:
    root = await db.scalar(select(Alias.source_key).where(Alias.alias_key == source_key)) or source_key
    siblings = await db.scalars(select(Alias.alias_key).where(or_(
        Alias.source_key == root, Alias.alias_key == source_key,
    )))
    return {source_key, root, *siblings}


def replaced_keys(source: SourcePair, library: str, record: ArchiveRecord) -> list[str]:
    from ling.domains.memory.archive_formats import previous

    return sorted({key for old in previous(record) for key in key_chain(source, library, old)})


async def earlier_replacements(db: AsyncSession, subject: str) -> set[str]:
    from sqlalchemy import func

    return set(await db.scalars(select(func.json_array_elements_text(MemoryRow.import_source["replaces"])).where(
        MemoryRow.subject_id == subject, MemoryRow.import_key.is_not(None),
        MemoryRow.import_source["replaces"].is_not(None),
    )))


async def plan_restrictions(db: AsyncSession, archive: Archive, target: ImportTarget) -> ImportTarget:
    """Bind newly proven copies of withdrawn or forgotten rows to the owner's confirmation."""
    from sqlalchemy import and_, false, func

    from ling.infra.memory_privacy import verified_archive

    index = archive.inventory
    if not index or not (index.withdrawn or index.blocked or index.copies):
        return target
    pending = {
        addresses(archive, target.library, record) for record in index.withdrawn
        if record.belongs_to(archive.source) and (target.include_group or not record.is_group)
    }
    proofs = pending | _documents(archive, target)
    resolved = await resolve(db, target.destination.subject_id, {k for item in proofs for k in item.lookup()})
    keys: set[str] = set()
    markers: set[str] = set()
    links: dict[str, str] = {}
    for item in proofs:
        chain = item.confirmed(resolved)
        root = resolved.root(chain)
        family_keys = set(chain) | {resolved.aliases[k] for k in chain if k in resolved.aliases}
        if root in resolved.forgotten:
            # Keep independent content-free tombstones, never rebuild an
            # erased link or keep evidence text about the forgotten family.
            markers.update(family_keys - resolved.forgotten)
        elif item in pending and root in resolved.existing:
            for alias in chain:
                if alias not in resolved.existing and alias not in resolved.aliases:
                    links[alias] = root
        else:
            continue
        keys.update(family_keys)
    if not keys and not index.blocked:
        return target
    info = MemoryRow.import_source
    peer_filter = []
    for scope, peer in index.blocked:
        if scope == "private" and peer == archive.source.owner_qq:
            peer_filter.append(info["scope"].as_string() == "private")
        elif scope == "group" and target.include_group:
            peer_filter.append(and_(info["scope"].as_string() == scope, info["group_id"].as_string() == peer))
    scope_bot = func.coalesce(info["selected_bot_qq"].as_string(), info["bot_qq"].as_string())
    by_policy = and_(
        or_(false(), *peer_filter), scope_bot == archive.source.bot_qq,
        info["owner_qq"].as_string() == archive.source.owner_qq,
        func.coalesce(info["library"].as_string(), "") == target.library,
        func.coalesce(info["persona_id"].as_string(), "") == archive.source.persona_id,
    )
    stmt = select(MemoryRow.id).where(
        MemoryRow.subject_id == target.destination.subject_id, MemoryRow.import_key.is_not(None),
        verified_archive(target.destination.subject_id), MemoryRow.archived_at.is_(None),
        or_(MemoryRow.import_key == any_(bindparam("retire_keys", list(keys), type_=ARRAY(String))), by_policy),
    ).order_by(MemoryRow.id)
    return replace(
        target, withdrawals=tuple(await db.scalars(stmt)), inherited_forgets=tuple(sorted(markers)),
        restricted_links=tuple(sorted((k, v) for k, v in links.items() if k not in markers)),
    )


async def withdraw(db: AsyncSession, target: ImportTarget) -> None:
    from sqlalchemy import update

    from ling.domains.memory.archive_gists import invalidate
    from ling.domains.memory.graph import clear_memory_graph
    from ling.infra.models import utcnow

    await remember(db, dict(target.restricted_links))
    if target.inherited_forgets:
        at = utcnow()
        await db.execute(insert(Forgotten).on_conflict_do_nothing(), [
            {"source_key": key, "subject_id": target.destination.subject_id, "forgotten_at": at}
            for key in target.inherited_forgets
        ])
    ids = list(target.withdrawals)
    if ids:
        await invalidate(db, ids)
        await db.execute(update(MemoryRow).where(
            MemoryRow.id == any_(bindparam("withdraw_ids", ids, type_=ARRAY(String))),
            MemoryRow.subject_id == target.destination.subject_id,
        ).values(archived_at=utcnow(), archive_reason="source_restricted").execution_options(synchronize_session=False))
        await clear_memory_graph(db, subject_id=target.destination.subject_id)
