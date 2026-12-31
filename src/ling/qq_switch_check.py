"""Compare a stopped 0186/0187 database and its isolated upgrade.

Run once per copy with LING_QQ_CHECK_DATABASE_URL. No connector, outbox,
configuration writes or model calls are required. All results go to stdout.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from sqlalchemy import false, func, or_, select, text, tuple_
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from ling.domains.audience import AudienceSnapshot
from ling.domains.awareness.service import AwarenessService
from ling.domains.consent.service import ConsentService
from ling.domains.memory.recall import cross_window_grants
from ling.domains.memory.service import retained_assertion
from ling.domains.memory_sources import active_source
from ling.domains.private_continuity import Bounds, load_scope
from ling.infra.gist_privacy import available_batch, not_folded
from ling.infra.group_identity import current_sources, group_address
from ling.infra.memory_privacy import has_open_purge, verified_archive
from ling.infra.models import (
    ActorAccount,
    GroupSource,
    MemoryGist,
    MemoryGistBatch,
    MemoryImportForgetMarker,
    MemoryRow,
    Message,
    Subject,
    User,
    Window,
    utcnow,
)
from ling.settings.service import published_memory_policy

_ORIGINS = {"0186_merge_voice_video", "0187_topic_scope"}
_HEAD = "0199_device_attention"
_GROUP_REVISIONS = {"0196_group_transfer", "0197_motive_proofs", "0198_retire_energy", _HEAD}
# Do not compare generated data to itself. Strip only fields created by the
# migrations, and never return a hash of one specific message to the operator.
_TABLES = (
    "users", "subjects", "actor_accounts", "connector_instances", "config_revisions",
    "session_policies", "consent_rules", "windows", "messages", "turns", "phone_states",
    "attention_cursor", "attention_tickets", "operations", "delivery_receipts", "onebot_effect_attempts",
    "outbox_events", "memories", "memory_gist_batches", "memory_gists", "memory_import_forget_markers",
    "message_attachments", "relationship_events", "group_jargon", "core_memories", "memory_episodes",
    "memory_graph_events", "memory_graph_event_sources", "memory_graph_themes", "memory_graph_theme_members",
    "memory_purge_tombstones", "memory_gist_decisions", "memory_entities",
)
_PROJECTION = {
    "phone_states": "to_jsonb(r) - 'opportunity'",
    "attention_cursor": "to_jsonb(r) - 'wait_context' - 'focus_context'",
    "attention_tickets": "to_jsonb(r) - 'wait_context' - 'group_address'",
    "users": "jsonb_build_array(r.id, r.subject_id, r.disabled, r.must_change_password, r.role)",
    "config_revisions": "jsonb_build_array(r.id, r.state, r.revision)",
    "actor_accounts": "to_jsonb(r) - 'private_route'",
    "memories": "to_jsonb(r) - 'import_batch' - 'import_proof'",
    "messages": "to_jsonb(r) - 'platform_received_at'",
    "message_attachments": "to_jsonb(r) #- '{platform_ref,evidence_bound}'",
    "relationship_events": "to_jsonb(r) - 'target_group_id'",
    "group_jargon": "to_jsonb(r) - 'evidence'",
    "onebot_effect_attempts": "to_jsonb(r) - 'group_route'",
}


def _ref(value: str) -> str:
    """Local report key for a database UUID, never a QQ number or a message preview."""
    return hashlib.sha256(value.encode()).hexdigest()[:24]


async def _inventory(db: AsyncSession) -> dict:
    inventory = {}
    for table in _TABLES:
        projection = _PROJECTION.get(table, "to_jsonb(r)")
        # A streaming digest keeps memory bounded and tolerates a different row
        # order after pg_dump/restore. No original content leaves PostgreSQL.
        sql = f"SELECT sha256(convert_to(({projection})::text, 'UTF8')) AS h FROM {table} r ORDER BY h"
        stream = await db.stream_scalars(text(sql))
        fingerprint = hashlib.sha256()
        count = 0
        async for item in stream:
            fingerprint.update(item)
            count += 1
        inventory[table] = {"rows": count, "fingerprint": fingerprint.hexdigest()}
    return inventory


def _old_proof(person: str):
    # The old check tested binding ownership without pinning the proof version.
    registered = select(User.id).where(User.subject_id == Subject.id).correlate(Subject).exists()
    keys = select(
        ActorAccount.external_account_id, func.concat(ActorAccount.connector_instance, ":", ActorAccount.external_account_id),
    ).join(Subject, Subject.id == ActorAccount.subject_id).where(
        ActorAccount.revoked_at.is_(None), ActorAccount.proof.in_(("proven", "admin")),
        or_(Subject.id == person, (Subject.merged_into == person) & ~registered),
    )
    forgotten = select(MemoryImportForgetMarker.source_key).where(
        MemoryImportForgetMarker.source_key == MemoryRow.import_key,
    ).exists()
    return (
        tuple_(MemoryRow.import_source["owner_qq"].as_string(), MemoryRow.source_account).in_(keys)
        & ~forgotten & MemoryRow.archive_reason.is_distinct_from("source_restricted")
    )


async def _verified_gists(
    db: AsyncSession, audience: AudienceSnapshot, now: datetime, days: int, access: Bounds | None,
) -> int:
    """Count eligible events, separately from searchable originals or prompt selection."""
    if not audience.allows_long_term_memory():
        return 0
    batch = MemoryGistBatch
    grants = access.grants if access else await cross_window_grants(
        db, subject_id=audience.subject_id, window_id=audience.window_id,
    )
    query = select(func.count()).select_from(MemoryGist).join(batch, batch.id == MemoryGist.batch_id).where(
        batch.subject_id == audience.subject_id, batch.visibility == audience.window_visibility,
        or_(batch.window_id == audience.window_id, batch.window_id.in_(grants.keys()) & (batch.kind != "confirmed")),
        available_batch(now=now, retention_days=days), MemoryGist.muted.is_(False),
        not_folded(audience.subject_id, days),
    )
    if access:
        query = query.where(access.gist_predicate())
    return await db.scalar(query) or 0


async def _scope_counts(db: AsyncSession, person: str, *, upgraded: bool, max_days: int) -> dict:
    """Set differences over live originals. A scope match does not predict a model response."""
    m = MemoryRow
    now = utcnow()
    policy = await AwarenessService(db).policy(person)
    consent = await ConsentService(db).is_active(person, "memory.cross_device")
    purge = await has_open_purge(db, subject_id=person)
    bounds = await load_scope(db, person) if upgraded else None
    old_proof = _old_proof(person)
    new_proof = verified_archive(person) if upgraded else old_proof
    live = (
        (m.subject_id == person) & m.retracted.is_(False) & m.archived_at.is_(None)
        & m.superseded_by.is_(None) & retained_assertion(max_days, now)
        & (m.valid_from.is_(None) | (m.valid_from <= now)) & (m.valid_until.is_(None) | (m.valid_until > now))
        & (m.source_message_id.is_(None) | select(Message.id).where(
            Message.id == m.source_message_id, Message.window_id == m.source_window_id,
            Message.recalled_at.is_(None), Message.retracted_at.is_(None), Message.memory_hidden_at.is_(None),
        ).exists())
    ) if not purge else false()
    old = m.import_key.is_(None) | old_proof
    new = m.import_key.is_(None) | new_proof

    async def difference(before, after, extra):
        # SQL NULL means an unknown source and must never be counted as allowed.
        # Compare the permission boundary on the same originals. The full 0196
        # source check may additionally exclude a derived pin or a withdrawn file.
        # Its dependencies do not exist on an older installation.
        available = active_source(m, scoped_subject_id=person) if upgraded else false()
        candidate = select(
            func.coalesce(before, false()).label("old"), func.coalesce(after, false()).label("new"),
            available.label("available"), m.kind, m.import_key.is_not(None).label("imported"),
        ).where(live, extra).cte("rights").prefix_with("MATERIALIZED")
        c = candidate.c
        data = (await db.execute(select(
            func.count().filter(c.old).label("before"), func.count().filter(c.new).label("after"),
            func.count().filter(c.old & ~c.new).label("removed"), func.count().filter(c.new & ~c.old).label("added"),
            func.count().filter(c.new & c.available).label("verified_sources"),
            func.count().filter(c.new & c.imported).label("imports"),
            func.count().filter(c.new & c.imported & (c.kind == "assertion")).label("statements"),
        ))).mappings().one()
        return {**data, "verified_sources": data["verified_sources"] if upgraded else None}

    # Login inventory and the private destination are deliberately separate.
    login = await difference(old, new, m.import_key.is_not(None))
    targets = {}
    rows = await db.scalars(select(Window).where(
        Window.subject_id == person, Window.visibility == "subject_private", Window.archived.is_(False),
        Window.recovery_owner_subject_id.is_(None),
    ).order_by(Window.id))
    for window in rows:
        audience = AudienceSnapshot(
            person, window.id, window.visibility, policy.mode, policy.revision, consent,
        )
        access = None
        prior = audience.memory_row_predicate()
        current = prior
        state = "legacy" if not upgraded else "unchanged"
        if bounds:
            endpoint = bounds.endpoints.get(window.id)
            if endpoint is None:
                state, current = "unverified", false()
            else:
                access = bounds.bounds(endpoint)
                state = "with_sources" if access.grants else "local"
                current = replace(audience, private=access).memory_row_predicate()
        counts = await difference(old & prior, new & current, m.source_visibility.in_(("subject_private", "window_private")))
        gists = None
        if upgraded:
            gists = 0 if purge or state == "unverified" else await _verified_gists(db, audience, now, max_days, access)
        targets[_ref(window.id)] = {"state": state, "verified_gists": gists, **counts}
    return {"purge": purge, "mode": policy.mode.value, "consent": consent, "imports": login, "targets": targets}


async def _paths(db: AsyncSession, *, upgraded: bool) -> dict:
    # Account id is the join key. A duplicate title, nickname or receiver alone
    # does not identify a chat. Surface conflicting paths before the cut.
    route = "a.private_route" if upgraded else "NULL::json"
    query = f"""
        SELECT a.id, a.revoked_at IS NOT NULL, a.proof IN ('admin','proven'),
               a.external_account_id ~ '^[1-9][0-9]{{0,31}}$', {route}, coalesce(s.merged_into,s.id),
               paths.n, paths.instance, paths.receiver
        FROM actor_accounts a JOIN subjects s ON s.id=a.subject_id
        CROSS JOIN LATERAL (
            SELECT count(DISTINCT (w.origin_instance_id, w.platform_account_ref)) AS n,
                   min(w.origin_instance_id) AS instance, min(w.platform_account_ref) AS receiver
            FROM windows w
            WHERE w.channel='onebot' AND w.visibility='subject_private' AND w.origin_status='known'
              AND NOT w.origin_manually_bound AND w.platform_account_ref ~ '^[1-9][0-9]{{0,31}}$'
              AND w.subject_id=coalesce(s.merged_into,s.id)
              AND (s.merged_into IS NULL OR NOT EXISTS (SELECT FROM users u WHERE u.subject_id=s.id))
              AND w.connector_window_ref=a.connector_instance || ':private:' || a.external_account_id
        ) paths
        WHERE a.connector_instance LIKE 'onebot%' OR EXISTS (
            SELECT FROM windows w WHERE w.channel='onebot'
            AND w.connector_window_ref=a.connector_instance || ':private:' || a.external_account_id)
        ORDER BY a.id
    """
    result = {}
    for aid, revoked, proven, numeric, actual, owner, n, instance, receiver in await db.execute(text(query)):
        expected = None
        if proven and not revoked and n == 1:
            expected = {"instance": instance, "receiver": receiver, "subject": owner}
        elif proven and numeric:
            expected = {"unverified": True}
        status = ("revoked" if revoked else "needs_owner" if not proven else "conflict" if n > 1
                  else "unverified" if not n else "confirmed" if upgraded else "candidate")
        if upgraded and actual != expected:
            status = "mismatch"
        result[_ref(aid)] = {"status": status, "routes": n}
    return result


async def _groups(db: AsyncSession, *, upgraded: bool) -> dict:
    # Reconstruct the admissible groups from physical evidence independently
    # of the generated group ids. A bad receiver can leave the row count intact.
    imports = set(await db.scalars(text("""
        SELECT DISTINCT w.id FROM windows w
        JOIN memories m ON m.source_window_id=w.id AND m.subject_id=w.subject_id
        JOIN actor_accounts a ON m.source_account=a.connector_instance || ':' || a.external_account_id
        JOIN subjects s ON s.id=a.subject_id
        WHERE w.channel='onebot' AND w.visibility='group_scope' AND w.origin_status <> 'known'
          AND m.visibility='group_scope' AND m.source_visibility='group_scope'
          AND m.import_key IS NOT NULL AND m.import_source ->> 'owner_qq'=a.external_account_id
          AND m.import_source ->> 'bot_qq'=w.platform_account_ref
          AND m.import_source ->> 'group_id'=substring(w.connector_window_ref from ':group:([^:]+)$')
          AND a.proof IN ('admin','proven') AND a.revoked_at IS NULL
          AND (s.id=w.subject_id OR (s.merged_into=w.subject_id AND NOT EXISTS (
              SELECT FROM users u WHERE u.subject_id=s.id)))
          AND NOT m.retracted AND m.archived_at IS NULL AND m.archive_reason IS DISTINCT FROM 'source_restricted'
          AND NOT EXISTS (SELECT FROM memory_import_forget_markers f WHERE f.source_key=m.import_key)
    """)))
    linked = set()
    routes = {}
    if upgraded:
        linked = set(await db.scalars(select(GroupSource.window_id).where(GroupSource.through_sequence.is_(None))))
        for group, source, window in await db.execute(current_sources()):
            if (source.from_sequence == 0 and source.valid_to is None and source.valid_from == window.created_at
                    and not source.excluded):
                routes[window.id] = (group.namespace, group.external_id, source.evidence)
    rows = await db.scalars(select(Window).where(
        Window.visibility == "group_scope", Window.channel.in_(("onebot", "qqbot")),
    ).order_by(Window.id))
    result = {}
    for w in rows:
        address = group_address(w.channel, w.connector_window_ref or "", w.platform_account_ref or "")
        expected = None
        key = None
        state = "no_receiver" if not w.platform_account_ref else "unverified"
        if w.origin_manually_bound or w.recovery_owner_subject_id:
            state = "isolated"
        elif address and w.platform_identity is not None and (w.origin_status == "known" or w.id in imports):
            state = "native" if w.origin_status == "known" else "import"
            expected = (*address, state)
            key = _ref(json.dumps([w.actor_id, *address]))
        if upgraded and (routes.get(w.id) != expected or (w.id in linked) != (expected is not None)):
            state = "mismatch"
        linked.discard(w.id)
        result[_ref(w.id)] = {"state": state, "group": key}
    for wid in linked:
        result[_ref(wid)] = {"state": "mismatch", "group": None}
    return result


async def _backfill_issues(db: AsyncSession) -> dict:
    """Validate newly generated columns even when a missing proof would leave counts unchanged."""
    ledgers = await db.scalar(text("""
        WITH affected AS (
            SELECT subject_id FROM windows WHERE channel='onebot' AND visibility='subject_private'
            UNION SELECT private_route->>'subject' FROM actor_accounts WHERE private_route->>'subject' IS NOT NULL
        )
        SELECT count(*) FROM affected f FULL JOIN private_continuity p USING (subject_id)
        WHERE f.subject_id IS NULL OR p.subject_id IS NULL OR p.revision <> 0 OR p.choices::jsonb <> '{}'::jsonb
    """))
    proofs = await db.scalar(text("""
        WITH bindings AS (
            SELECT a.connector_instance || ':' || a.external_account_id AS account, a.external_account_id AS qq,
                   coalesce(s.merged_into, s.id) AS owner,
                   a.id || '@' || (extract(epoch from a.updated_at)*1000000)::bigint AS proof
            FROM actor_accounts a JOIN subjects s ON s.id=a.subject_id
            WHERE a.revoked_at IS NULL AND a.proof IN ('proven','admin')
              AND (s.merged_into IS NULL OR NOT EXISTS (SELECT FROM users u WHERE u.subject_id=s.id))
        )
        SELECT count(*) FROM memories m LEFT JOIN bindings b
        ON m.source_account=b.account AND m.import_source->>'owner_qq'=b.qq AND m.subject_id=b.owner
        WHERE m.import_proof IS DISTINCT FROM (
            CASE WHEN m.import_key IS NOT NULL AND m.visibility='subject_private'
                 THEN coalesce(b.proof, 'unverified') END)
    """))
    batches = await db.scalar(text("""
        SELECT count(*) FROM memories m WHERE m.import_batch IS DISTINCT FROM (
            CASE WHEN m.import_key IS NOT NULL AND m.source_account IS NOT NULL
                      AND m.visibility='subject_private' AND m.source_visibility='subject_private'
                      AND m.import_source->>'owner_qq' IS NOT NULL AND m.import_source->>'target_actor' IS NOT NULL
                      AND m.import_source->>'target_persona' IS NOT NULL
                 THEN encode(sha256(convert_to(json_build_array(
                    'legacy', m.subject_id, m.source_account, m.import_source->>'owner_qq',
                    coalesce(m.import_source->>'bot_qq', m.import_source->>'selected_bot_qq'),
                    m.import_source->>'library', m.import_source->>'persona_id',
                    m.import_source->>'target_actor', m.import_source->>'target_persona')::text, 'UTF8')), 'hex') END)
    """))
    return {"ledgers": ledgers, "proofs": proofs, "batches": batches}


def _baseline(scopes: dict) -> dict:
    # Reconstruct old permissions at each sample. Retention or expiring
    # consent can change while an operator upgrades the copy.
    return {
        key: (data["purge"], data["mode"], data["consent"], data["imports"]["before"],
              {wid: row["before"] for wid, row in data["targets"].items()})
        for key, data in scopes.items()
    }


async def inspect(session: AsyncSession, before: dict | None = None) -> dict:
    """Use a fresh session, abort the entire report on a mismatched or unrecognized snapshot."""
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    await session.execute(text("SET LOCAL TIME ZONE 'UTC'"))
    await session.execute(text("SET LOCAL jit = off"))
    heads = list(await session.scalars(text("SELECT version_num FROM alembic_version")))
    if len(heads) != 1 or heads[0] not in _ORIGINS | _GROUP_REVISIONS:
        raise ValueError("unsupported database revision")
    head = heads[0]
    # Keep previous targets readable, but do not report success for an incomplete upgrade.
    upgraded = head in _GROUP_REVISIONS
    if before is not None and (head != _HEAD or before.get("head") not in _ORIGINS or before.get("format") != 1):
        raise ValueError("incompatible baseline")
    inventory = await _inventory(session)
    drift = [] if before is None else [
        table for table in _TABLES if inventory[table] != before["inventory"].get(table)
    ]
    report = {"format": 1, "head": head, "inventory": inventory, "changed": drift}
    if drift:
        return {**report, "status": "different_snapshot"}
    policy = await published_memory_policy(session)
    scopes = {}
    users = await session.execute(select(
        User.id, User.subject_id, User.disabled, User.must_change_password,
    ).order_by(User.id))
    for uid, person, disabled, reset in users:
        scope = await _scope_counts(
            session, person, upgraded=upgraded, max_days=max(1, int(policy.max_retention_days)),
        )
        entry = "disabled" if disabled else "password_change" if reset else "active"
        scopes[_ref(uid)] = {"login": entry, **scope}
    backfill = await _backfill_issues(session) if before else {}
    accounts = await _paths(session, upgraded=upgraded)
    groups = await _groups(session, upgraded=upgraded)
    readings = [scope for data in scopes.values() for scope in (data["imports"], *data["targets"].values())]
    growth = any(row["added"] for row in readings)
    unexpected = (any(row["status"] == "mismatch" for row in accounts.values())
                  or any(row["state"] == "mismatch" for row in groups.values()))
    status = "matched" if before else "standalone"
    if before and _baseline(before["logins"]) != _baseline(scopes):
        status = "baseline_changed"
    if unexpected or any(backfill.values()):
        status = "invalid_mapping"
    if growth:
        status = "expanded"
    return {
        **report, "status": status, "accounts": accounts, "groups": groups,
        "logins": scopes, "gist_mode": policy.gist_mode, "backfill_issues": backfill,
    }


async def check(url: str, before: dict | None = None) -> dict:
    target = make_url(url)
    if target.get_backend_name() != "postgresql":
        raise ValueError("PostgreSQL is required")
    engine = create_async_engine(
        target.set(drivername="postgresql+asyncpg"), poolclass=NullPool, hide_parameters=True,
    )
    try:
        async with AsyncSession(engine, autoflush=False) as session:
            return await inspect(session, before)
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description="只读核对 QQ 换接升级。使用环境变量 LING_QQ_CHECK_DATABASE_URL 指定副本。")
    parser.add_argument("--before", type=Path, help="同一旧库升级前导出的 JSON")
    args = parser.parse_args()
    try:
        baseline = json.loads(args.before.read_text(encoding="utf-8")) if args.before else None
        result = asyncio.run(check(os.environ["LING_QQ_CHECK_DATABASE_URL"], baseline))
    except Exception as error:
        # Drivers can include the connection URL or statement details. Keep them off the terminal.
        print(f"核对未完成（{type(error).__name__}）。请检查只读连接、迁移版本和基线文件。", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True, ensure_ascii=False, indent=2))
    return 0 if result["status"] in {"standalone", "matched"} else 2


if __name__ == "__main__":
    sys.exit(main())
