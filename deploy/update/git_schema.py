"""PostgreSQL identity, schema checks and transactional forward migrations.

This file also runs in the pinned application image, without importing a
candidate application or accepting a revision, path or SQL from the request.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import runpy
import sys
from pathlib import Path
from typing import Any

BEFORE = "0171_relationship_settings"
AFTER = "0172_daily_planning"
STEP = "migrations/versions/0172_daily_planning.py"
STEP_SHA256 = "2d3285cfeef0d897ad5fb5272b6505d1d5e46baf96bb9fe44178e593095e4fbc"
# Same lock as ling.migrate. A transaction-level lock also dies with the session.
LOCK = 0x6C696E67_6D696772
ID = re.compile(r"[0-9]{4}_[a-z0-9_]{1,27}")


def valid_head(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(ID.fullmatch(value))
        and (value == AFTER or int(value[:4]) > 172)
    )


def _definition(sql: str) -> str:
    # pg_dump reparses varchar IN lists. Only move text casts across complete
    # arrays of simple varchar literals. Preserve all values, order and operators.
    # The pretty deparser also flattens associative ANDs consistently.
    return rf"""(
        WITH RECURSIVE forms(def, depth) AS (
            SELECT {sql}, 0
            UNION ALL
            SELECT replace(def, hit[2], replace(hit[2], '::character varying::text',
                                                '::character varying') || '::text[]'), depth + 1
            FROM forms
            CROSS JOIN LATERAL regexp_match(def,
                $rx$(ANY|ALL) \((ARRAY\['[a-zA-Z0-9_]*'::character varying::text(?:, '[a-zA-Z0-9_]*'::character varying::text)*\])\)$rx$) AS hit
            WHERE hit[2] IS NOT NULL
        )
        SELECT def FROM forms ORDER BY depth DESC LIMIT 1
    )"""


# Independent of relation OIDs and physical order after pg_restore. Check all
# user columns, defaults, keys and index definitions in the application schema.
FACTS = f"""
SELECT json_build_object(
    'cluster', (SELECT system_identifier::text FROM pg_control_system()),
    'database', current_database(),
    'shape', (SELECT encode(sha256(convert_to(
        coalesce(json_agg(item ORDER BY item COLLATE "C")::text, '[]'),'UTF8')), 'hex') FROM (
        SELECT json_build_array('col', c.relname, a.attname, format_type(a.atttypid,a.atttypmod),
               a.attnotnull,a.attidentity,a.attgenerated,pg_get_expr(d.adbin,d.adrelid))::text AS item
        FROM pg_attribute a JOIN pg_class c ON a.attrelid=c.oid
        LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum
        WHERE c.relnamespace='public'::regnamespace AND c.relkind IN ('r','p')
            AND a.attnum>0 AND NOT a.attisdropped
        UNION ALL
        SELECT json_build_array('constraint',c.relname,k.conname,
            {_definition("pg_get_constraintdef(k.oid, true)")})::text
        FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid WHERE c.relnamespace='public'::regnamespace
        UNION ALL
        SELECT json_build_array('index', t.relname, i.relname,
            {_definition("pg_get_indexdef(i.oid, 0, true)")})::text
        FROM pg_index x JOIN pg_class t ON t.oid=x.indrelid JOIN pg_class i ON i.oid=x.indexrelid
        WHERE t.relnamespace='public'::regnamespace
    ) AS objects),
    'heads', (SELECT json_agg(version_num) FROM public.alembic_version),
    'segment_anchor', EXISTS (SELECT FROM information_schema.columns
        WHERE table_schema='public' AND table_name='schedule_segments' AND column_name='anchor_source_key'),
    'tables', to_regclass('public.day_plans') IS NOT NULL
          AND to_regclass('public.schedule_segments') IS NOT NULL,
    'columns', (SELECT json_object_agg(column_name, json_build_array(
        data_type, character_maximum_length, is_nullable, column_default))
        FROM information_schema.columns WHERE table_schema = 'public' AND
        ((table_name = 'day_plans' AND column_name = 'night') OR
         (table_name = 'schedule_segments' AND column_name = 'detail')))
)::text
"""


def revision(facts: dict[str, Any], shapes: dict[str, str] | None = None) -> str:
    if facts.get("tables") is not True or not facts.get("cluster") or not facts.get("database"):
        raise ValueError("database")
    if facts["heads"] == [BEFORE] and facts["columns"] is None:
        return BEFORE
    if len(facts["heads"] or []) == 1 and facts["columns"] == {
        "detail": ["character varying", 120, "YES", None],
        "night": ["json", None, "YES", None],
    }:
        head = facts["heads"][0]
        if head == AFTER:
            return AFTER
        if valid_head(head) and shapes and shapes.get(head) and shapes[head] == facts.get("shape"):
            return str(head)
    raise ValueError("database")


def _upgrade(connection: Any, step: Path) -> None:
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text

    if hashlib.sha256(step.read_bytes()).hexdigest() != STEP_SHA256:
        raise ValueError("unexpected migration")
    script = runpy.run_path(str(step))
    if (script["down_revision"], script["revision"]) != (BEFORE, AFTER):
        raise ValueError("unexpected migration chain")
    with Operations.context(MigrationContext.configure(connection)):
        script["upgrade"]()
    result = connection.execute(
        text("UPDATE public.alembic_version SET version_num = :new WHERE version_num = :old"),
        {"new": AFTER, "old": BEFORE},
    )
    if result.rowcount != 1:
        raise ValueError("unexpected migration starting point")


async def migrate(url: str, cluster: str, database: str, step: Path) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("SET LOCAL lock_timeout = '10s'")
            await conn.exec_driver_sql("SET LOCAL statement_timeout = '60s'")
            await conn.exec_driver_sql(f"SELECT pg_advisory_xact_lock({LOCK})")
            await conn.exec_driver_sql("LOCK TABLE public.alembic_version IN EXCLUSIVE MODE")
            for expected in (BEFORE, AFTER):
                facts = json.loads((await conn.exec_driver_sql(FACTS)).scalar_one())
                if (facts["cluster"], facts["database"], revision(facts)) != (
                    cluster,
                    database,
                    expected,
                ):
                    raise ValueError("database mismatch")
                if expected == BEFORE:
                    await conn.run_sync(_upgrade, step)
    finally:
        await engine.dispose()


def _run_step(connection: Any, entry: dict[str, Any], folder: Path) -> None:
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text

    rev = entry["revision"]
    if not valid_head(rev):
        raise ValueError("unrecognized revision")
    step = folder / (rev + ".py")
    if step.is_symlink() or hashlib.sha256(step.read_bytes()).hexdigest() != entry["digest"]:
        raise ValueError("migration changed")
    if entry["sql"] is None:
        # Only an independently pinned host digest permits a Python migration.
        script = runpy.run_path(str(step))
        if script["revision"] != rev or script["down_revision"] != entry["previous"]:
            raise ValueError("unexpected chain")
        with Operations.context(MigrationContext.configure(connection)):
            script["upgrade"]()
    else:
        for statement in entry["sql"]:
            connection.exec_driver_sql(statement)
    result = connection.execute(
        text("UPDATE public.alembic_version SET version_num=:new WHERE version_num=:old"),
        {"new": rev, "old": entry["previous"]},
    )
    if result.rowcount != 1:
        raise ValueError("unexpected starting point")


def graph_digest(folder: Path) -> str:
    """Hash the exact migration modules before Alembic can import any of them."""
    digest = hashlib.sha256()
    for path in sorted(folder.glob("*.py")):
        if path.is_symlink() or not path.is_file():
            raise ValueError("invalid migration file")
        digest.update(path.name.encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def project_facts(tables: list[str]) -> str:
    """Compare with a clean installation without including unrelated local tables."""
    if not tables or not all(re.fullmatch("[a-z][a-z0-9_]*", t) for t in tables):
        raise ValueError("invalid table list")
    names = ",".join(f"'{name}'" for name in tables)
    query = FACTS
    for alias in ("c", "t"):
        predicate = f"{alias}.relnamespace='public'::regnamespace"
        query = query.replace(predicate, f"{predicate} AND {alias}.relname IN ({names})")
    return query


def _protected_data(conn: Any) -> tuple[Any, ...]:
    # Keep receipts, issued operations and drafts with delivery evidence
    # byte-for-byte stable. Return aggregates only, even for large databases.
    return tuple(
        tuple(
            conn.exec_driver_sql(f"""
            SELECT count(*), sum(hashtextextended(to_jsonb(r)::text, 0))
            FROM {table} r {condition}
        """).one()
        )
        for table, condition in (
            ("operations", ""),
            ("delivery_receipts", ""),
            (
                "proactive_opportunities",
                """
                WHERE delivery_operation_id IS NOT NULL OR delivery_state IS NOT NULL
                OR sent_at IS NOT NULL OR state IN ('dispatching', 'uncertain')
                OR EXISTS (SELECT 1 FROM operations WHERE id=r.id)
                OR EXISTS (SELECT 1 FROM idempotency_keys
                           WHERE scope='proactive_dispatch' AND key=r.id)
            """,
            ),
        )
    )


def _run_graph(
    connection: Any, folder: Path, start: str, steps: list[str], graph: dict[str, Any]
) -> None:
    """Use Alembic's upgrade traversal and version table on the caller's transaction."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory

    if not steps or graph_digest(folder) != graph["digest"]:
        raise ValueError("migration history changed")
    directory = ScriptDirectory(str(folder.parent), version_locations=[str(folder)])
    if directory.get_heads() != [graph["head"]] or steps[-1] != graph["head"]:
        raise ValueError("wrong target")

    def upgrades(heads: tuple[str, ...], context: Any) -> Any:
        if tuple(heads) != (start,):
            raise ValueError("wrong starting revision")
        plan = directory._upgrade_revs(graph["head"], heads)
        if [step.revision.revision for step in plan] != steps:
            raise ValueError("upgrade path changed")
        return plan

    protected = _protected_data(connection)
    if "0178_followup" in steps:
        connection.exec_driver_sql("""
            CREATE TEMP TABLE ling_reset ON COMMIT DROP AS
            SELECT o.id, i.id AS intent_id FROM proactive_opportunities o
            JOIN intents i ON i.actor_id=o.actor_id AND o.source_event_id='intent:' || i.id
            LEFT JOIN proactive_draft_bindings b ON b.opportunity_id=o.id
            WHERE i.kind='reach_out' AND i.source_kind='message' AND o.reason_code='intent_due'
            AND o.kind='reach_out' AND o.state IN ('candidate','bound_candidate','drafting')
            AND o.delivery_operation_id IS NULL AND o.delivery_state IS NULL AND o.sent_at IS NULL
            AND NOT EXISTS (SELECT 1 FROM operations WHERE id=o.id)
            AND NOT EXISTS (SELECT 1 FROM idempotency_keys WHERE scope='proactive_dispatch' AND key=o.id)
            AND (b.state IS NULL OR b.state IN ('preparing','ready','cancelled')
                 OR (b.state='generating' AND b.snapshot->>'choosing'='true'))
        """)
    if "0181_commitment_clock" in steps:
        expected = connection.exec_driver_sql("""
            SELECT (SELECT count(*) FROM outbox_events WHERE topic='commitment.dispatch')
                 + (SELECT count(*) FROM commitments WHERE state='active')
        """).scalar_one()
    context = MigrationContext.configure(connection, opts={"fn": upgrades})
    with Operations.context(context):
        context.run_migrations()
    if protected != _protected_data(connection):
        raise ValueError("delivery evidence changed")
    if (
        "0178_followup" in steps
        and connection.exec_driver_sql("""
        SELECT EXISTS (SELECT 1 FROM ling_reset r
            LEFT JOIN proactive_opportunities o ON o.id=r.id
            LEFT JOIN intents i ON i.id=r.intent_id
            LEFT JOIN proactive_draft_bindings b ON b.opportunity_id=r.id
            WHERE o.state IS DISTINCT FROM 'candidate' OR o.draft_text IS NOT NULL
            OR b.opportunity_id IS NOT NULL OR i.goal IS DISTINCT FROM '' OR i.rationale IS NOT NULL)
    """).scalar_one()
    ):
        raise ValueError("draft reset incomplete")
    if "0181_commitment_clock" in steps:
        actual = connection.exec_driver_sql(
            "SELECT count(*) FROM outbox_events WHERE topic='commitment.dispatch'"
        ).scalar_one()
        if (
            actual != expected
            or connection.exec_driver_sql("""
            SELECT EXISTS (SELECT 1 FROM commitments c
                LEFT JOIN subjects s ON s.id=c.subject_id
                LEFT JOIN outbox_events e ON e.id=c.reminder_event_id
                WHERE (c.state <> 'active' AND c.reminder_event_id IS NOT NULL)
                OR (c.state='active' AND (
                    e.topic IS DISTINCT FROM 'commitment.dispatch'
                    OR e.subject_id IS DISTINCT FROM c.subject_id
                    OR e.forget_generation IS DISTINCT FROM coalesce(s.forget_generation,0)
                    OR e.available_at IS DISTINCT FROM c.due_at
                    OR e.state IS DISTINCT FROM 'pending' OR e.attempts IS DISTINCT FROM 0
                    OR e.payload::jsonb IS DISTINCT FROM jsonb_build_object(
                        'commitment_id', c.id, 'event_id', c.reminder_event_id)
                )))
        """).scalar_one()
        ):
            raise ValueError("incorrect reminder schedule")
    clean = json.loads(connection.exec_driver_sql(project_facts(graph["tables"])).scalar_one())
    # Migration 0051 deliberately makes its GiST exclusion optional. Both
    # shapes come from clean installations, independent of the restored copy.
    if clean["shape"] not in (graph["shape"], graph.get("shape_with_btree_gist")):
        raise ValueError("schema differs from clean installation")


async def migrate_chain(
    url: str,
    cluster: str,
    database: str,
    folder: Path,
    chain: list[dict[str, Any]],
    before: str,
    expected: str | None,
    graph: dict[str, Any] | None = None,
) -> str:
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("SET LOCAL lock_timeout = '10s'")
            await conn.exec_driver_sql("SET LOCAL statement_timeout = '120s'")
            await conn.exec_driver_sql(f"SELECT pg_advisory_xact_lock({LOCK})")
            await conn.exec_driver_sql("LOCK TABLE public.alembic_version IN EXCLUSIVE MODE")
            facts = json.loads((await conn.exec_driver_sql(FACTS)).scalar_one())
            if (
                not chain
                or facts["cluster"] != cluster
                or facts["database"] != database
                or facts["shape"] != before
                or not before
            ):
                raise ValueError("database mismatch")
            head = revision(facts, {chain[0]["previous"]: before})
            if graph is not None:
                await conn.run_sync(_run_graph, folder, head, [s["revision"] for s in chain], graph)
                head = graph["head"]
            else:
                for entry in chain:
                    if entry["previous"] != head:
                        raise ValueError("disconnected revisions")
                    await conn.run_sync(_run_step, entry, folder)
                    head = entry["revision"]
            after = json.loads((await conn.exec_driver_sql(FACTS)).scalar_one())
            if (
                not after["shape"]
                or revision(after, {head: after["shape"]}) != head
                or (expected is not None and after["shape"] != expected)
            ):
                raise ValueError("schema differs from rehearsal")
            return str(after["shape"])
    finally:
        await engine.dispose()


if __name__ == "__main__":
    from sqlalchemy.engine import make_url

    # Use the selected database container's network namespace and loopback only.
    settings = json.load(sys.stdin)
    url = make_url(settings["url"])
    if (url.drivername, url.host, url.database, url.port, url.query) != (
        "postgresql+asyncpg",
        "db",
        "ling",
        5432,
        {},
    ):
        raise ValueError("unsupported database configuration")
    database = settings.get("database", "ling")
    if database not in ("ling", "ling_drill"):
        raise ValueError("unexpected database")
    local_url = url.set(host="127.0.0.1", database=database).render_as_string(hide_password=False)
    if "chain" in settings:
        if database == "ling" and not settings.get("expected"):
            raise ValueError("missing rehearsal")
        asyncio.run(
            migrate_chain(
                local_url,
                settings["cluster"],
                database,
                Path("/steps"),
                settings["chain"],
                settings["before"],
                settings.get("expected"),
                settings.get("graph"),
            )
        )
    else:
        asyncio.run(migrate(local_url, settings["cluster"], "ling", Path("/step.py")))
