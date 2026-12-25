"""Read-only entrypoint for a managed API or worker. Never migrates the database."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import runpy
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
APP = Path("/app")


def permission(file: Path, commit: str) -> dict[str, Any]:
    data = json.loads(file.read_bytes())
    if (
        not isinstance(data, dict)
        or data.get("commit") != commit
        or data.get("mode") not in ("check", "open")
    ):
        raise RuntimeError("No startup permission for this snapshot")
    return data


async def check_database(permit: dict[str, Any]) -> None:
    import asyncpg
    from git_schema import FACTS, revision

    url = os.environ["LING_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
    conn = await asyncpg.connect(url, timeout=5)
    try:
        facts = json.loads(await conn.fetchval(FACTS, timeout=5))
        if (
            facts["cluster"],
            facts["database"],
            revision(facts, {permit["schema"]: permit.get("shape")}),
        ) != (
            permit["cluster"],
            "ling",
            permit["schema"],
        ):
            raise RuntimeError("Incompatible database")
    finally:
        await conn.close()


def main(role: str) -> None:
    commit = (APP / ".revision").read_text().strip()
    if role not in ("api", "worker") or len(commit) != 40 or commit != os.getenv("LING_COMMIT"):
        raise RuntimeError("Invalid role or revision")
    if os.environ.get("LING_APP_IMAGE") or os.environ.get("LING_RUN_MIGRATIONS") == "0":
        raise RuntimeError("Unexpected image channel")
    sys.path.insert(0, str(HERE))
    file = HERE / "permit.json"
    permit = permission(file, commit)
    asyncio.run(check_database(permit))
    # Check syntax and installed dependencies without starting a scheduler or listener.
    for name in ("app", "worker", "kernel/turn"):
        path = APP / "src/ling" / (name + ".py")
        compile(path.read_bytes(), str(path), "exec")
    if permit["mode"] == "check":
        print("LING_SOURCE_CHECKED", role, commit, permit["task"], flush=True)
        while True:
            current = permission(file, commit)
            if current == {**permit, "mode": "open"}:
                break
            if current != permit:
                raise RuntimeError("Startup permission changed")
            time.sleep(0.25)
        asyncio.run(check_database(current))
    sys.path[:0] = ["/app/src", "/app"]
    for name, rel in (
        ("ling", "__init__"),
        ("ling.app", "app"),
        ("ling.worker", "worker"),
        ("ling.kernel.turn", "kernel/turn"),
    ):
        spec = importlib.util.find_spec(name)
        if (
            not spec
            or not spec.origin
            or Path(spec.origin).resolve() != APP / "src/ling" / (rel + ".py")
        ):
            raise RuntimeError("Unexpected module origin")
    digest = hashlib.sha256((APP / "src/ling/kernel/turn.py").read_bytes()).hexdigest()
    print("LING_SOURCE_READY", role, commit, "/app/src/ling/__init__.py", digest, flush=True)
    if role == "worker":
        sys.argv = ["ling.worker"]
        runpy.run_module("ling.worker", run_name="__main__")
    else:
        import uvicorn

        uvicorn.run(
            "ling.app:app",
            host="0.0.0.0",
            port=int(os.environ.get("LING_PORT", "6520")),
            proxy_headers=True,
            forwarded_allow_ips=os.environ.get("LING_FORWARDED_ALLOW_IPS", "127.0.0.1"),
            server_header=False,
        )


if __name__ == "__main__":
    main(sys.argv[1])
