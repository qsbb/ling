"""PostgreSQL + ASGI owner controls for the Git update channel."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path

import pytest

from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.updates import git_channel as channel
from ling.updates import protocol
from tests.integration.conftest import TestEnv

pytestmark = pytest.mark.w0_web
GET = "/v1/version/git-update"
POST = GET + "-requests"
HEADERS = {"Origin": "http://testserver", "X-Ling-Update": "1"}
CURRENT = "a" * 40
TARGET = "b" * 40
PREVIOUS = "c" * 40


@pytest.fixture
def git_env(logged_in: TestEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestEnv:
    monkeypatch.setenv("LING_COMMIT", CURRENT)
    monkeypatch.delenv("LING_RUN_MIGRATIONS", raising=False)
    monkeypatch.delenv("LING_APP_IMAGE", raising=False)
    status = tmp_path / "status"
    status.mkdir()
    (tmp_path / "requests").mkdir()
    web = tmp_path / "web"
    web.mkdir()
    manifest = web / ".ling-web-manifest.json"
    manifest.write_text('{"schema":1}')
    logged_in.app.state.settings = dataclasses.replace(
        logged_in.settings,
        git_update_enabled=True,
        update_enabled=False,
        update_requests_dir=tmp_path / "requests",
        update_status_dir=status,
        web_dist=web,
    )
    instance = protocol.new_request_id()
    protocol.atomic_write_json(
        status / channel.HEARTBEAT, {"instance": instance, "at": protocol.iso_now()}
    )
    protocol.atomic_write_json(
        status / channel.STATE,
        {
            "instance": instance,
            "generation": protocol.new_request_id(),
            "current": CURRENT,
            "previous": PREVIOUS,
            "target": TARGET,
            "state": "available",
            "manifest": hashlib.sha256(manifest.read_bytes()).hexdigest(),
            "count": 1,
            "subjects": ["修复显示"],
            "branch": "main",
            "repository": "not-public",
        },
    )
    return logged_in


@pytest.mark.parametrize(
    ("action", "target"), [("check", None), ("apply", TARGET), ("rollback", PREVIOUS)]
)
async def test_queue(git_env: TestEnv, tmp_path: Path, action: str, target: str | None):
    client = git_env.client
    probe = (await client.get("/v1/version/image-update")).json()
    assert probe["git_mode"] is True and probe["image_mode"] is False
    res = await client.get(GET)
    assert res.headers["cache-control"] == "no-store" and "not-public" not in res.text
    view = res.json()
    assert view["can_apply"] and view["can_rollback"] and view["subjects"] == ["修复显示"]
    body = dict(action=action, current=CURRENT, target=target, generation=view["generation"])
    assert (await client.post(POST, json=body, headers=HEADERS)).status_code == 202
    again = await client.post(POST, json=body, headers=HEADERS)
    if action == "check":
        assert again.status_code == 409
    else:
        assert again.status_code == 200
        assert again.json() == {"queued": True, "task_id": body["generation"], "state": "queued"}
        different = {**body, "target": PREVIOUS if target == TARGET else TARGET}
        assert (await client.post(POST, json=different, headers=HEADERS)).status_code == 409
    saved = json.loads((tmp_path / "requests" / channel.REQUEST).read_text())
    assert protocol.parse_iso_timestamp(saved.pop("created_at")) and saved == body
    queued = (await client.get(GET)).json()
    assert queued["queued"] and not any(
        queued["can_" + key] for key in ("check", "apply", "rollback")
    )


async def test_refuse_unconfirmed_or_stale(
    git_env: TestEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    client = git_env.client
    view = (await client.get(GET)).json()
    body = dict(action="apply", current=CURRENT, target=TARGET, generation=view["generation"])
    for key, code in (("Origin", 403), ("X-Ling-Update", 422)):
        request = client.build_request("POST", POST, json=body, headers=HEADERS)
        del request.headers[key]
        assert (await client.send(request)).status_code == code
    assert (
        await client.post(POST, json=body, headers={**HEADERS, "Origin": "http://foreign.example"})
    ).status_code == 403
    for extra in (
        {"target": PREVIOUS},
        {"current": PREVIOUS},
        {"generation": protocol.new_request_id()},
        {"action": "rollback"},
        {"action": []},
        {"action": "check"},
        {"branch": "other"},
    ):
        assert (await client.post(POST, json={**body, **extra}, headers=HEADERS)).status_code in (
            409,
            422,
        )
    raw = json.dumps(body).replace("{", '{"target":null,', 1)
    assert (
        await client.post(
            POST, content=raw, headers={**HEADERS, "Content-Type": "application/json"}
        )
    ).status_code == 422
    monkeypatch.setenv("LING_COMMIT", PREVIOUS)
    assert not (await client.get(GET)).json()["matches"]
    monkeypatch.setenv("LING_COMMIT", CURRENT)
    (tmp_path / "web" / ".ling-web-manifest.json").write_text('{"schema":1,"extra":1}')
    assert not (await client.get(GET)).json()["can_apply"]
    assert (await client.post(POST, json=body, headers=HEADERS)).status_code == 409
    (tmp_path / "status" / channel.HEARTBEAT).unlink()
    assert (await client.get(GET)).json()["online"] is False
    assert not list((tmp_path / "requests").iterdir())


async def test_modes_mutually_exclusive(git_env: TestEnv, monkeypatch: pytest.MonkeyPatch):
    client = git_env.client
    settings = git_env.app.state.settings
    for replacement in ({"git_update_enabled": False}, {"update_enabled": True}):
        git_env.app.state.settings = dataclasses.replace(settings, **replacement)
        assert (await client.get(GET)).status_code == 409
    git_env.app.state.settings = settings
    monkeypatch.setenv("LING_RUN_MIGRATIONS", "0")
    assert (await client.get(GET)).status_code == 409
    assert not (await client.get("/v1/version/image-update")).json()["git_mode"]


async def test_member_cannot_read_branch_or_write(git_env: TestEnv):
    async with session_scope() as session:
        await IdentityService(session).create_user(
            username="member-git", password="test-password", role="member"
        )
    client = git_env.client
    assert (
        await client.post(
            "/v1/auth/login", json={"username": "member-git", "password": "test-password"}
        )
    ).status_code == 200
    assert (await client.get(GET)).status_code == 403
    assert (await client.post(POST, headers=HEADERS, json={})).status_code == 403
    assert (await client.post(GET + "-settings", headers=HEADERS, json={})).status_code == 403


async def test_web_request_to_git_and_back(
    git_env: TestEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from tests.test_git_executor import Installation

    inst = Installation(tmp_path / "deployment", monkeypatch)
    target = inst.commit("src/app.py", "same version, new commit")
    client = git_env.client

    def serve(rev):
        monkeypatch.setenv("LING_COMMIT", rev)
        git_env.app.state.settings = dataclasses.replace(
            git_env.app.state.settings,
            update_status_dir=inst.status,
            update_requests_dir=inst.requests,
            web_dist=inst.runtime.path(rev) / "web",
        )

    serve(inst.base)
    for action, expected, destination in [
        ("check", "available", None),
        ("apply", "succeeded", target),
        ("rollback", "rolled_back", inst.base),
    ]:
        before = (await client.get(GET)).json()
        assert before["can_" + action]
        body = dict(
            action=action,
            target=destination,
            current=before["current"],
            generation=before["generation"],
        )
        assert (await client.post(POST, json=body, headers=HEADERS)).status_code == 202
        assert inst.worker.once()
        if destination:
            stale = (await client.get(GET)).json()
            assert not stale["matches"] and not stale["can_rollback"]
            assert inst.runtime.live == destination
            serve(inst.runtime.live)
        after = (await client.get(GET)).json()
        assert after["matches"] and after["state"] == expected
        assert after["current"] == inst.runtime.live and after["version"] == before["version"]
        if destination:
            assert after["jobs"][0]["task_id"] == body["generation"]
            repeated = await client.post(POST, json=body, headers=HEADERS)
            assert repeated.status_code == 200
            assert repeated.json() == dict(queued=False, state=expected, task_id=body["generation"])
            assert not inst.worker.once()
    assert inst.runtime.switches == [inst.base, target, inst.base]


async def test_change_source_uses_separate_owner_operation(git_env: TestEnv, tmp_path: Path):
    endpoint = GET + "-settings"
    client = git_env.client
    status = tmp_path / "status" / channel.STATE
    view = (await client.get(GET)).json()
    assert not view["can_configure"]  # Old executor.
    body = dict(
        action="source",
        generation=view["generation"],
        current=CURRENT,
        url="https://git.example.org/team/ling.git",
        trusted=True,
    )
    assert (await client.post(endpoint, json=body, headers=HEADERS)).status_code == 409
    state = json.loads(status.read_text())
    state["source_url"] = "https://github.com/qsbb/ling.git"
    protocol.atomic_write_json(status, state)
    assert (await client.get(GET)).json()["can_configure"]
    for extra, code in [
        ({"target": TARGET}, 422),
        ({"url": "https://demo:pass@git.example.org/ling"}, 422),
        ({"trusted": False}, 422),
        ({"trusted": 1}, 422),
        ({"current": PREVIOUS}, 409),
        ({"generation": protocol.new_request_id()}, 409),
    ]:
        res = await client.post(endpoint, json={**body, **extra}, headers=HEADERS)
        assert res.status_code == code
        assert "demo:pass" not in res.text
    assert (await client.post(POST, json=body, headers=HEADERS)).status_code == 422
    assert (
        await client.post(endpoint, json=body, headers={"Origin": HEADERS["Origin"]})
    ).status_code == 422
    bad = {**HEADERS, "Origin": "http://other.example.org"}
    assert (await client.post(endpoint, json=body, headers=bad)).status_code == 403
    assert not list((tmp_path / "requests").iterdir())
    assert (await client.post(endpoint, json=body, headers=HEADERS)).status_code == 202
    saved = json.loads((tmp_path / "requests" / channel.REQUEST).read_text())
    assert saved.pop("created_at") and saved == body
    assert not (await client.get(GET)).json()["can_configure"]
    assert (await client.post(endpoint, json=body, headers=HEADERS)).status_code == 409


async def test_rollback_only_allows_registered_history(git_env: TestEnv, tmp_path: Path):
    client = git_env.client
    status = tmp_path / "status" / channel.STATE
    state = json.loads(status.read_text())
    older = "d" * 40
    state["history"] = [
        {"commit": PREVIOUS},
        {"commit": older, "source_url": "https://demo:secret@git.example.org/ling"},
        {"commit": CURRENT},
        {"commit": older},
        {"commit": "invalid"},
    ]
    protocol.atomic_write_json(status, state)
    view = (await client.get(GET)).json()
    assert [row["commit"] for row in view["history"]] == [PREVIOUS, older]
    assert view["history"][1]["source_url"] is None
    body = dict(action="rollback", generation=view["generation"], current=CURRENT, target=TARGET)
    assert (await client.post(POST, json=body, headers=HEADERS)).status_code == 409
    body["target"] = older
    assert (await client.post(POST, json=body, headers=HEADERS)).status_code == 202
    assert json.loads((tmp_path / "requests" / channel.REQUEST).read_text())["target"] == older


async def test_prepare_setting_never_becomes_install(git_env: TestEnv, tmp_path: Path):
    client = git_env.client
    status = tmp_path / "status" / channel.STATE
    state = json.loads(status.read_text())
    state.update(source_url="https://github.com/qsbb/ling.git", auto_prepare=False)
    protocol.atomic_write_json(status, state)
    body = dict(action="preparation", generation=state["generation"], current=CURRENT, enabled=True)
    endpoint = GET + "-settings"
    for extra in ({"enabled": 1}, {"target": TARGET}, {"action": "apply"}):
        assert (
            await client.post(endpoint, json={**body, **extra}, headers=HEADERS)
        ).status_code == 422
    assert (await client.post(POST, json=body, headers=HEADERS)).status_code == 422
    receipt = await client.post(endpoint, json=body, headers=HEADERS)
    assert receipt.status_code == 202 and receipt.json() == {"queued": True}
    queued = json.loads((tmp_path / "requests" / channel.REQUEST).read_text())
    assert queued["action"] == "preparation" and "target" not in queued


@pytest.mark.parametrize("action", ["catalog", "stage", "restore"])
async def test_only_catalogued_release_can_be_prepared_and_confirmed(
    git_env: TestEnv,
    tmp_path: Path,
    action: str,
):
    client = git_env.client
    status = tmp_path / "status" / channel.STATE
    state = json.loads(status.read_text())
    body = dict(
        action=action,
        current=CURRENT,
        generation=state["generation"],
        target=None if action == "catalog" else TARGET,
    )
    assert (await client.post(POST, json=body, headers=HEADERS)).status_code == 409
    state["releases"] = [
        {"tag": "v0.1.0", "commit": TARGET, "eligible": True},
        {"tag": "v0.0.9", "commit": "d" * 40, "eligible": False},
        {"tag": "unreleased", "commit": "e" * 40, "eligible": True},
    ]
    if action == "restore":
        state["state"] = "staged"
    protocol.atomic_write_json(status, state)
    view = (await client.get(GET)).json()
    assert view["can_" + action] and len(view["releases"]) == 2
    for other in ("d" * 40, "e" * 40):
        rejected = await client.post(POST, json={**body, "target": other}, headers=HEADERS)
        assert rejected.status_code == 409
    assert (await client.post(POST, json=body, headers=HEADERS)).status_code == 202
    saved = json.loads((tmp_path / "requests" / channel.REQUEST).read_text())
    assert saved["action"] == action and saved["target"] == body["target"]


async def test_migration_requires_distinct_owner_confirmation(git_env: TestEnv, tmp_path: Path):
    client = git_env.client
    status = tmp_path / "status" / channel.STATE
    state = protocol.read_json_file(status)
    assert state
    body = dict(action="upgrade", current=CURRENT, target=TARGET, generation=state["generation"])
    assert (await client.post(POST, json=body, headers=HEADERS)).status_code == 409
    for name, migration in [
        ("available", channel.DAILY),
        ("upgrade_ready", "unknown"),
        ("upgrade_ready", None),
        ("maintenance", channel.DAILY),
    ]:
        protocol.atomic_write_json(status, {**state, "state": name, "migration": migration})
        view = (await client.get(GET)).json()
        assert not view["can_apply"] and not view["can_upgrade"]
        assert (await client.post(POST, json=body, headers=HEADERS)).status_code == 409
    protocol.atomic_write_json(
        status,
        {
            **state,
            "state": "upgrade_ready",
            "migration": channel.DAILY,
            "bridge": {"target": TARGET, "private": "not-shared"},
        },
    )
    view = (await client.get(GET)).json()
    assert view["can_upgrade"] and not view["can_apply"] and view["bridge"] is True
    for change in (
        {"action": "apply"},
        {"target": PREVIOUS},
        {"generation": protocol.new_request_id()},
    ):
        assert (
            await client.post(POST, json={**body, **change}, headers=HEADERS)
        ).status_code == 409
    assert not (tmp_path / "requests" / channel.REQUEST).exists()
    assert (await client.post(POST, json=body, headers=HEADERS)).status_code == 202
    queued = tmp_path / "requests" / channel.REQUEST
    initial = queued.read_bytes()
    repeated = await client.post(POST, json=body, headers=HEADERS)
    assert repeated.status_code == 200
    assert repeated.json() == {"task_id": body["generation"], "state": "queued", "queued": True}
    assert queued.read_bytes() == initial
    different = {**body, "action": "apply"}
    assert (await client.post(POST, json=different, headers=HEADERS)).status_code == 409


async def test_mixed_history_blocks_only_unproven_database_pair(git_env: TestEnv, tmp_path: Path):
    status = tmp_path / "status" / channel.STATE
    state = protocol.read_json_file(status)
    assert state
    state.update(
        state="current",
        target=CURRENT,
        schema=channel.DAILY,
        history=[{"commit": PREVIOUS, "rollback_blocked": True}, {"commit": TARGET}],
    )
    protocol.atomic_write_json(status, state)
    client = git_env.client
    view = (await client.get(GET)).json()
    assert view["can_rollback"] and view["history"][0]["rollback_blocked"]
    body = dict(action="rollback", current=CURRENT, target=PREVIOUS, generation=view["generation"])
    assert (await client.post(POST, json=body, headers=HEADERS)).status_code == 409
    assert (
        await client.post(POST, json={**body, "target": TARGET}, headers=HEADERS)
    ).status_code == 202
