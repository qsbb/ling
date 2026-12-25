"""Real transition on a disposable, migrated PostgreSQL database."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from deploy.update import git_schema as schema
from sqlalchemy.engine import make_url

from ling.migrate import MIGRATE_ADVISORY_LOCK_KEY
from ling.updates import git_channel
from tests.integration.test_migrations import PROJECT_ROOT, _execute, _fetch, _fresh_db_at


def test_git_daily_upgrade_is_atomic_and_matches_existing_rows(tmp_path, monkeypatch):
    assert schema.LOCK == MIGRATE_ADVISORY_LOCK_KEY and schema.AFTER == git_channel.DAILY
    step = PROJECT_ROOT / schema.STEP
    with _fresh_db_at(schema.BEFORE) as url:
        database = make_url(url).database

        def facts():
            return json.loads(asyncio.run(_fetch(url, schema.FACTS))[0][0])

        def migrate(path: Path = step, cluster: str = ""):
            asyncio.run(schema.migrate(url, cluster or facts()["cluster"], database, path))

        assert schema.revision(facts()) == schema.BEFORE
        asyncio.run(
            _execute(
                url,
                """
            INSERT INTO day_plans
            (id,actor_id,plan_day,timezone,window_start_at,window_end_at,created_at,updated_at)
            VALUES ('day','actor','2026-01-01','UTC','2026-01-01','2026-01-02',now(),now())
        """,
            )
        )
        asyncio.run(
            _execute(
                url,
                """
            INSERT INTO schedule_segments
            (id,plan_id,actor_id,layer,kind,title,start_at,end_at,source_event_ids,created_at,updated_at)
            VALUES ('seg','day','actor','block','rest','今晚','2026-01-01 23:30','2026-01-02 07:00',
                    '[]',now(),now())
        """,
            )
        )
        with pytest.raises(ValueError, match="database mismatch"):
            migrate(cluster="different")
        changed = tmp_path / step.name
        changed.write_bytes(step.read_bytes() + b"\n# changed\n")
        with pytest.raises(ValueError, match="unexpected migration"):
            migrate(changed)
        original = schema._upgrade

        def interrupt(conn, file):
            original(conn, file)
            raise RuntimeError("before commit")

        with monkeypatch.context() as patch:
            patch.setattr(schema, "_upgrade", interrupt)
            with pytest.raises(RuntimeError, match="before commit"):
                migrate()
        assert schema.revision(facts()) == schema.BEFORE
        migrate()
        assert schema.revision(facts()) == schema.AFTER
        query = """SELECT s.title, s.detail, p.night->>'choice',
                          s.end_at - s.start_at = interval '7 hours 30 minutes'
                   FROM day_plans p JOIN schedule_segments s ON s.plan_id = p.id
                   WHERE s.id = 'seg'"""
        assert asyncio.run(_fetch(url, query)) == [("今晚", None, None, True)]
        asyncio.run(_execute(url, """UPDATE day_plans SET night='{"choice":"rest"}'"""))
        asyncio.run(_execute(url, "UPDATE schedule_segments SET detail='关灯'"))
        with pytest.raises(ValueError, match="database mismatch"):
            migrate()
        assert asyncio.run(_fetch(url, query)) == [("今晚", "关灯", "rest", True)]
        asyncio.run(_execute(url, "ALTER TABLE schedule_segments ALTER COLUMN detail TYPE text"))
        with pytest.raises(ValueError):
            schema.revision(facts())


def test_ordered_upgrade_rehearsal_shape_and_atomic_failure(tmp_path):
    from deploy.update import git_chain
    from deploy.update.git_source import Refused

    first = "0173_note"
    last = "0174_search"
    chain = []
    for rev, prev, operation in [
        (
            first,
            schema.AFTER,
            'op.add_column("day_plans", sa.Column("note", sa.String(100), nullable=True))',
        ),
        (last, first, 'op.create_index("ix_plan_note", "day_plans", ["note"], unique=False)'),
    ]:
        path = tmp_path / (rev + ".py")
        script = f"""from alembic import op
import sqlalchemy as sa
revision = {rev!r}
down_revision = {prev!r}
def upgrade() -> None:
    {operation}
def downgrade() -> None:
    pass
"""
        path.write_text(script)
        chain.append(git_chain.parse(path.read_bytes(), path.name, {}))
        with pytest.raises(Refused):
            git_chain.parse(
                script.replace(operation, 'op.execute("DELETE FROM day_plans")').encode(),
                path.name,
                {},
            )

    with _fresh_db_at(schema.AFTER) as url:
        db = make_url(url).database

        def facts():
            return json.loads(asyncio.run(_fetch(url, schema.FACTS))[0][0])

        base = facts()
        asyncio.run(
            _execute(
                url,
                """
            INSERT INTO day_plans
            (id,actor_id,plan_day,timezone,window_start_at,window_end_at,created_at,updated_at)
            VALUES ('keep','a','2026-01-01','UTC','2026-01-01','2026-01-02',now(),now())""",
            )
        )

        def run(steps, expected=None, before=base["shape"]):
            return asyncio.run(
                schema.migrate_chain(url, base["cluster"], db, tmp_path, steps, before, expected)
            )

        for steps in (chain[::-1], chain[:1] * 2, [chain[0], {**chain[1], "digest": "0" * 64}]):
            with pytest.raises(ValueError):
                run(steps)
            assert facts() == base
        with pytest.raises(ValueError, match="rehearsal"):
            run(chain, "0" * 64)
        assert facts() == base
        shape = run(chain)
        assert shape != base["shape"] and schema.revision(facts(), {last: shape}) == last
        with pytest.raises(ValueError):
            run(chain)
        assert asyncio.run(_fetch(url, "SELECT id,note FROM day_plans"))[0][0] == "keep"
        asyncio.run(_execute(url, "UPDATE day_plans SET note='new' WHERE id='keep'"))
        assert asyncio.run(_fetch(url, "SELECT note FROM day_plans"))[0][0] == "new"
        asyncio.run(_execute(url, "DROP INDEX ix_plan_note"))
        with pytest.raises(ValueError):
            schema.revision(facts(), {last: shape})

    with _fresh_db_at(schema.AFTER) as url:
        db = make_url(url).database
        base = facts()
        mid = run(chain[:1], before=base["shape"])
        assert run(chain[1:], shape, mid) == shape


def test_parallel_backup_has_identical_shape_for_rehearsal(tmp_path):
    import os
    import shutil
    import subprocess

    from tests.integration.test_migrations import _temporary_database

    if not all(shutil.which(tool) for tool in ("pg_dump", "pg_restore")):
        pytest.skip("PostgreSQL client tools required for the backup round trip")
    archive = tmp_path / "backup.dump"

    def client(url, *args):
        target = make_url(url)
        assert target.host in {"127.0.0.1", "localhost", "::1"}
        assert target.database.startswith("ling_mig_")
        subprocess.run(
            [*args, "--file", str(archive)] if args[0] == "pg_dump" else [*args, str(archive)],
            check=True,
            timeout=120,
            env={
                **os.environ,
                "PGHOST": target.host,
                "PGPORT": str(target.port),
                "PGUSER": target.username,
                "PGPASSWORD": target.password or "",
                "PGDATABASE": target.database,
            },
        )

    def facts(url):
        return json.loads(asyncio.run(_fetch(url, schema.FACTS))[0][0])

    with _fresh_db_at(schema.AFTER) as live, _temporary_database() as drill:
        # Physical identities differ after restore. The logical objects must agree.
        sql = "SELECT marker FROM update_probe"
        asyncio.run(
            _execute(
                live,
                "CREATE TABLE update_probe(marker varchar(40) NOT NULL UNIQUE, CONSTRAINT ck_probe CHECK(marker IN ('preserved','other')))",
            )
        )
        asyncio.run(_execute(live, "INSERT INTO update_probe VALUES ('preserved')"))
        before = facts(live)
        client(live, "pg_dump", "--no-owner", "--no-privileges", "--format=custom", "-Z1")
        client(
            drill,
            "pg_restore",
            "--exit-on-error",
            "--jobs=2",
            "--no-owner",
            "--no-privileges",
            "--dbname",
            make_url(drill).database,
        )
        restored = facts(drill)
        assert before["database"] != restored["database"]
        assert schema.revision(restored) == schema.AFTER
        assert before["shape"] == restored["shape"]
        assert asyncio.run(_fetch(drill, sql)) == [("preserved",)]
        asyncio.run(_execute(drill, "ALTER TABLE update_probe ALTER COLUMN marker DROP NOT NULL"))
        assert facts(drill)["shape"] != before["shape"]
        asyncio.run(_execute(drill, "ALTER TABLE update_probe ALTER COLUMN marker SET NOT NULL"))
        assert facts(drill)["shape"] == before["shape"]
        asyncio.run(
            _execute(
                drill,
                """ALTER TABLE update_probe DROP CONSTRAINT ck_probe,
            ADD CONSTRAINT ck_probe CHECK(marker IN ('preserved','different'))""",
            )
        )
        assert facts(drill)["shape"] != before["shape"]
        assert facts(live) == before
