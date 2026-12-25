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


async def migrate_chain(
    url: str,
    cluster: str,
    database: str,
    folder: Path,
    chain: list[dict[str, Any]],
    before: str,
    expected: str | None,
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
            )
        )
    else:
        asyncio.run(migrate(local_url, settings["cluster"], "ling", Path("/step.py")))
