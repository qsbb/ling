"""Prove both clean installation and an upgrade from the actual 0173 Git snapshot.

Only disposable PostgreSQL, an immutable local application image and committed
files are used. No credentials, installed sites or user volumes are inputs.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

from deploy.update import git_backup, git_chain, git_environment, git_schema
from deploy.update.git_source import GitSource, run

START = "d4be567381f2a8188cb02dadc2ecc8014485ad26"
REVISION = "0173_intention_window"
SEED = """INSERT INTO commitments
 (id,actor_id,subject_id,text,due_at,timezone,state,source_event_ids,created_at,updated_at)
 SELECT s,'role','audience','fixture',now()-interval '5 minutes','UTC',s,'[]',now(),now()
 FROM unnest(ARRAY['active','cancelled','uncertain','delivered','missed']) s"""
READ = """SELECT
 (SELECT count(*) FROM commitments)=5 AND
 (SELECT count(*) FROM outbox_events WHERE topic='commitment.dispatch')=1 AND
 EXISTS (SELECT 1 FROM commitments c JOIN outbox_events e ON e.id=c.reminder_event_id
     WHERE c.id='active' AND e.subject_id='audience' AND e.available_at=c.due_at)
 AND to_regclass('public.call_voice_versions') IS NOT NULL
 AND to_regclass('public.video_reviews') IS NOT NULL
 AND NOT EXISTS (SELECT anchor_source_key FROM schedule_segments)"""


def migrations(source: GitSource, sha: str) -> Path:
    folder = source.root / sha
    folder.mkdir()
    archive = folder / "versions.tar"
    source.git("archive", "--output", str(archive), sha, "--", "migrations/versions")
    with tarfile.open(archive) as stream:
        for entry in stream:
            if not (entry.isfile() or entry.isdir()):
                raise ValueError("unexpected migration file")
            stream.extract(entry, folder, filter="data")
    return folder / "migrations/versions"


def trial(container: str, image: str, source: GitSource, target: str) -> dict:
    def sql(db: str, statement: str) -> str:
        return git_backup._sql(container, statement, db)

    def facts(db: str) -> dict:
        return json.loads(sql(db, git_schema.FACTS))

    def fresh(db: str, *mounts: str) -> None:
        subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--pull",
                "never",
                "--network",
                "container:" + container,
                "--read-only",
                "--entrypoint",
                "python",
                "-e",
                f"LING_DATABASE_URL=postgresql+asyncpg://ling@127.0.0.1:5432/{db}",
                *mounts,
                image,
                "-B",
                "-m",
                "ling.migrate",
                "upgrade",
            ],
            check=True,
            timeout=600,
            stdout=subprocess.DEVNULL,
        )

    reviewed = git_chain.reviewed_graph(source, target, REVISION)
    if reviewed is None:
        raise ValueError("release migrations do not match the installed upgrade profile")
    steps, graph = reviewed
    before = migrations(source, START)
    after = migrations(source, target)
    sql("ling", "CREATE DATABASE ling_clean")
    sql("ling", "CREATE DATABASE ling_drill")
    fresh("ling_clean")
    clean = facts("ling_clean")
    if clean["heads"] != [graph["head"]] or clean["shape"] not in (
        graph["shape"],
        graph.get("shape_with_btree_gist"),
    ):
        raise ValueError("clean installation mismatch")
    fresh("ling", "-v", f"{before}:/app/migrations/versions:ro")
    sql("ling", SEED)
    old = facts("ling")
    if old["heads"] != [REVISION]:
        raise ValueError("historical installation mismatch")
    run("docker", "exec", container, "pg_dump", "-U", "ling", "-Fc", "-f", "/tmp/old.dump", "ling")
    run(
        "docker",
        "exec",
        container,
        "pg_restore",
        "--exit-on-error",
        "-U",
        "ling",
        "-d",
        "ling_drill",
        "/tmp/old.dump",
    )
    restored_shape = None
    for db in ("ling_drill", "ling"):
        start = facts(db)
        if (start["heads"], start["shape"]) != (old["heads"], old["shape"]):
            raise ValueError("restored schema differs from original")
        git_backup.run_migration(
            image,
            "test-" + container[:12],
            container,
            after,
            "/steps",
            dict(
                url="postgresql+asyncpg://ling@db:5432/ling",
                database=db,
                cluster=start["cluster"],
                before=start["shape"],
                chain=steps,
                graph=graph,
                expected=restored_shape,
            ),
        )
        result = facts(db)
        if (
            result["shape"] != clean["shape"]
            or result["heads"] != clean["heads"]
            or sql(db, READ) != "t"
        ):
            raise ValueError("upgrade result differs from clean installation or sample data")
        restored_shape = result["shape"]
    return dict(
        source="git",
        layout="api+worker+db",
        tool="git-graph-v1",
        origin=START,
        from_revision=REVISION,
        from_shape=old["shape"],
        target=target,
        to_revision=graph["head"],
        to_shape=clean["shape"],
        migrations=graph["digest"],
        steps=[step["revision"] for step in steps],
        postgres=sql("ling", "SHOW server_version"),
        image=image,
        clean_install=True,
        restore_drill=True,
        upgrade=True,
    )


def check(repo: Path, image: str, api: str | None) -> dict:
    if not git_environment.DIGEST.fullmatch(image) or (
        api and not git_environment.DIGEST.fullmatch(api)
    ):
        raise ValueError("immutable image ID and index digest required")
    sha = run("git", "-C", str(repo), "rev-parse", "HEAD")
    info = json.loads(run("docker", "image", "inspect", image))[0]
    if (
        info["Id"] != image
        or info["Config"]["Labels"]["org.opencontainers.image.revision"] != sha
        or (api and f"ghcr.io/qsbb/ling-api@{api}" not in (info["RepoDigests"] or []))
    ):
        raise ValueError("release image mismatch")
    with tempfile.TemporaryDirectory() as tmp:
        source = GitSource(Path(tmp), str(repo), "main", "unused")
        source.git("fetch", "--no-tags", "--no-recurse-submodules", "--", str(repo), sha, START)
        container = run(
            "docker",
            "run",
            "-d",
            "--network",
            "none",
            "-e",
            "POSTGRES_USER=ling",
            "-e",
            "POSTGRES_HOST_AUTH_METHOD=trust",
            "postgres:16-alpine",
            timeout=300,
        )
        try:
            ready = time.monotonic() + 90
            while subprocess.call(
                ["docker", "exec", container, "pg_isready", "-h", "127.0.0.1", "-U", "ling"],
                stdout=subprocess.DEVNULL,
            ):
                if time.monotonic() >= ready:
                    raise RuntimeError("disposable PostgreSQL did not start")
                time.sleep(0.5)
            return {
                **trial(container, image, source, sha),
                "api": api,
                "arch": info["Architecture"],
            }
        finally:
            run("docker", "rm", "-fv", container)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--api-digest")
    args = parser.parse_args()
    print(json.dumps(check(Path.cwd(), args.image, args.api_digest), separators=(",", ":")))
