"""The only PostgreSQL transition approved for the Git channel.

This file also runs in the pinned application image, without importing a
candidate application or accepting a revision, path or SQL from the request.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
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
FACTS = """
SELECT json_build_object(
    'cluster', (SELECT system_identifier::text FROM pg_control_system()),
    'database', current_database(),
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


def revision(facts: dict[str, Any]) -> str:
    if facts.get("tables") is not True or not facts.get("cluster") or not facts.get("database"):
        raise ValueError("database")
    if facts["heads"] == [BEFORE] and facts["columns"] is None:
        return BEFORE
    if facts["heads"] == [AFTER] and facts["columns"] == {
        "detail": ["character varying", 120, "YES", None],
        "night": ["json", None, "YES", None],
    }:
        return AFTER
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
    asyncio.run(
        migrate(
            url.set(host="127.0.0.1").render_as_string(hide_password=False),
            settings["cluster"],
            "ling",
            Path("/step.py"),
        )
    )
