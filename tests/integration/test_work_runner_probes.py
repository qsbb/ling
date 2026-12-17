"""The host starting the assistant, not the API host, witnesses a worker probe."""

import asyncio
import json
import sys
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from ling.capabilities import agent_runners as runners
from ling.domains.work import restore
from ling.infra.db import session_scope
from ling.infra.models import WorkAttempt, WorkRow, utcnow
from ling.kernel.work import runtime
from tests.integration.test_work import configure
from tests.unit.test_agent_runners import PEER

ROUTE = "/v1/agent-runners"
MANIFEST = dict(
    engine="podman",
    image="example/worker@sha256:" + "f" * 64,
    provider="fixture",
    model="test",
    network="task-route",
)


def host(monkeypatch, manifest=MANIFEST, *, program=PEER):
    local = SimpleNamespace(engine=True)
    monkeypatch.setenv("LING_WORK_RUNNERS", json.dumps({"codex": manifest}))
    monkeypatch.setattr(
        runners, "shutil", SimpleNamespace(which=lambda _: "/bin/example" if local.engine else None)
    )
    launches = []
    original = runners.spawn

    async def start(args):
        assert "--network=none" in args and "--env-file" not in args
        assert "--workdir=/work" in args and "--read-only" in args
        launches.append("version" if "--version" in args else "probe")
        return await original(
            [
                sys.executable,
                "-I",
                "-c",
                program.replace("fixture/1", "1.2.3"),
                "codex",
                launches[-1],
            ]
        )

    monkeypatch.setattr(runners, "spawn", start)
    return local, launches


async def info(e):
    response = await e.client.get(ROUTE)
    assert response.status_code == 200
    return response.json()


async def probe(e, *, revision=0, name="codex", code=202, key="same-key"):
    response = await e.client.post(
        ROUTE + "/" + name + "/probe",
        headers={"Origin": "http://testserver", "Idempotency-Key": key},
        json={"via": "worker", "expected": revision},
    )
    assert response.status_code == code, response.text
    return response.json()


@pytest.mark.parametrize(
    "setup,reason",
    [
        ("unbound", "unbound"),
        ("broken", "invalid"),
        ("network", "invalid"),
        ("credentials", "invalid"),
        ("valid", None),
    ],
)
async def test_no_local_engine_needed_to_inspect_a_declared_binding(
    logged_in, monkeypatch, setup, reason
):
    e = logged_in
    local, launches = host(monkeypatch)
    local.engine = False
    if setup == "unbound":
        monkeypatch.delenv("LING_WORK_RUNNERS")
    if setup == "broken":
        monkeypatch.setenv("LING_WORK_RUNNERS", "{")
    if setup in ("credentials", "network"):
        monkeypatch.setenv(
            "LING_WORK_RUNNERS",
            json.dumps(
                {
                    "codex": {
                        **MANIFEST,
                        setup: "host" if setup == "network" else "private/location.env",
                    }
                }
            ),
        )
    data = await info(e)
    assert data["options"]["runners"] == []
    assert ("codex" in data["bindings"]) == (reason is None)
    assert data["binding_issues"].get("codex") == reason
    assert data["probes"] == {}
    assert "private/location" not in str(data)
    if reason:
        await probe(e, code=409)
    else:
        binding = data["bindings"]["codex"]
        assert binding["network"] == "task-route" and binding["engine"] == "podman"
        assert binding["protocol"] == "codex"
        response = await e.client.post(
            ROUTE + "/codex/probe", headers={"Origin": "http://testserver"}, json={}
        )
        assert response.is_success and response.json()["reason"] == "engine_missing"
        assert response.json()["via"] == "api"
    assert not launches


@pytest.mark.parametrize(
    "outcome",
    [
        "connected",
        "unbound",
        "mismatch",
        "no_engine",
        "credentials",
        "workspace",
        "failed",
        "revised",
    ],
)
async def test_probe_claim_requires_the_bound_and_current_worker(
    logged_in, monkeypatch, tmp_path, outcome
):
    e = logged_in
    spec = dict(MANIFEST)
    if outcome == "credentials":
        spec["credentials"] = str(tmp_path / "sensitive.env")
    local, launches = host(
        monkeypatch, spec, program="raise SystemExit(8)" if outcome == "failed" else PEER
    )
    local.engine = False
    queued = await probe(e)
    again = await probe(e, key="another-key")
    assert queued["state"] == "queued" and not queued["available"] and again["id"] == queued["id"]
    assert not launches and "sensitive.env" not in str(await info(e))
    await probe(e, revision=1, code=409)
    local.engine = outcome != "no_engine"
    if outcome == "workspace":
        monkeypatch.setenv("LING_WORK_RUNNER_DIR", str(tmp_path / "missing-workspace"))
    elif outcome == "mismatch":
        monkeypatch.setenv(
            "LING_WORK_RUNNERS", json.dumps({"codex": {**MANIFEST, "model": "other"}})
        )
    elif outcome == "unbound":
        monkeypatch.delenv("LING_WORK_RUNNERS")
    elif outcome == "revised":
        await configure(e, enabled=False)
    from ling.kernel.work import probes

    claimed = await asyncio.gather(*(probes.advance(e.settings) for _ in range(2)))
    assert sum(claimed) == (0 if outcome == "revised" else 1)
    monkeypatch.setenv("LING_WORK_RUNNERS", json.dumps({"codex": spec}))
    data = await info(e)
    assert "sensitive.env" not in str(data) and "missing-workspace" not in str(data)
    if outcome == "revised":
        assert not data["probes"]
    else:
        seen = data["probes"]["codex"]
        assert seen["id"] == queued["id"] and seen["via"] == "worker"
        assert seen["checked_at"] and seen["available"] == (outcome == "connected")
        if outcome == "connected":
            assert seen["version"] == "1.2.3" and seen["handshake"] and seen["state"] == "done"
            assert (await probe(e))["id"] == seen["id"]
        else:
            assert (
                seen["reason"]
                == {
                    "unbound": "unbound",
                    "no_engine": "engine_missing",
                    "credentials": "credentials_unavailable",
                    "workspace": "workspace_unavailable",
                    "failed": "probe_failed",
                    "mismatch": "binding_changed",
                }[outcome]
            )
            assert seen["state"] == "failed"
    assert launches == (
        ["version", "probe"]
        if outcome == "connected"
        else ["version"]
        if outcome == "failed"
        else []
    )
    async with session_scope() as db:
        assert await db.scalar(select(WorkRow)) is None
        assert await db.scalar(select(WorkAttempt)) is None


async def test_actual_worker_consumes_probe_without_an_action_model(logged_in, monkeypatch):
    e = logged_in
    local, launches = host(monkeypatch)
    await probe(e)
    stop = asyncio.Event()
    worker = asyncio.create_task(runtime.run(stop, e.settings, lambda: None))
    try:
        async with asyncio.timeout(10):
            while not worker.done():
                data = await info(e)
                if data["probes"]["codex"]["state"] == "done":
                    break
                await asyncio.sleep(0.05)
        assert data["probes"]["codex"]["available"]
    finally:
        stop.set()
        await asyncio.wait_for(worker, 5)
    assert launches == ["version", "probe"]
    # A new declaration has no evidence, even when its logical name did not change.
    monkeypatch.setenv(
        "LING_WORK_RUNNERS", json.dumps({"codex": {**MANIFEST, "provider": "elsewhere"}})
    )
    assert not (await info(e))["probes"]


@pytest.mark.parametrize("change", ["restored", "settings", "binding", "late"])
async def test_earlier_host_reply_is_only_for_the_requested_environment(
    logged_in, monkeypatch, change
):
    e = logged_in
    _, launches = host(monkeypatch)
    first = await probe(e)
    from ling.kernel.work import probes

    now = utcnow()
    original = runners.probe

    async def during(*args, **kwargs):
        nonlocal now
        receipt = await original(*args, **kwargs)
        if change == "restored":
            async with session_scope() as db:
                await restore.quarantine(db, {})
        if change == "settings":
            await configure(e, internal=True)
        if change == "binding":
            monkeypatch.setenv(
                "LING_WORK_RUNNERS", json.dumps({"codex": {**MANIFEST, "model": "later"}})
            )
        if change == "late":
            now += timedelta(days=1)
        return receipt

    monkeypatch.setattr(runners, "probe", during)
    assert await probes.advance(e.settings, clock=lambda: now)
    data = await info(e)
    assert not any(row["available"] for row in data["probes"].values())
    assert "1.2.3" not in str(data["probes"])
    assert launches == ["version", "probe"]
    if change == "late":
        assert data["probes"]["codex"]["state"] == "expired"
        assert (await probe(e, key="new"))["id"] != first["id"]


def test_upgrade_and_rollback_keep_policy_and_never_recreate_pending_probes():
    from tests.integration.test_migrations import (
        _current_version,
        _execute,
        _fetch,
        _run_alembic,
        _temporary_database,
    )

    with _temporary_database() as url:
        old = "0152_work_knowledge"
        new = "0153_work_probes"
        _run_alembic("upgrade", url, old)
        asyncio.run(_execute(url, "INSERT INTO work_policies VALUES ('example',9,'{}')"))
        query = "SELECT actor_id,revision,options FROM work_policies"
        original = asyncio.run(_fetch(url, query))
        assert original == [("example", 9, {})]
        for _ in range(2):
            _run_alembic("upgrade", url, new)
            assert _current_version(url) == new
            assert not asyncio.run(_fetch(url, "SELECT * FROM work_runner_probes"))
            asyncio.run(
                _execute(
                    url,
                    """INSERT INTO work_runner_probes
                (actor_id,name,probe_id,revision,request_key,binding,state,requested_at,expires_at,result)
                VALUES('example','pi','trial',9,'request','demo','queued',now(),now()+interval '30 seconds','{}')""",
                )
            )
            assert asyncio.run(_fetch(url, "SELECT name,state FROM work_runner_probes")) == [
                ("pi", "queued")
            ]
            _run_alembic("downgrade", url, old)
            assert _current_version(url) == old
            assert asyncio.run(_fetch(url, query)) == original
            assert asyncio.run(_fetch(url, "SELECT to_regclass('work_runner_probes')")) == [(None,)]
