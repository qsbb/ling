"""End-to-end evidence checks. Only the application and model proposals are scripted."""

import json

import pytest
import pytest_asyncio
from connectors.desktop.computer_artifacts import ArtifactWitness

from ling.contracts import computer_use as c
from ling.domains.desktop import computer_use as cu
from ling.infra.db import session_scope
from tests.integration.test_computer_use import DESK, ROOT, Scripted, Wire, operation

SCOPE = {
    "scope_ref": "atlas",
    "label": "路线图工作区",
    "kind": "window",
    "actions": ["invoke"],
    "artifact": "json",
}
SAVE = {"kind": "invoke", "target_ref": "export"}
TARGET = dict(target_ref="export", state_ref="ok", role="Button", name="导出", actions=["invoke"])


async def hello(wire, *, v2=True, selected=True):
    event = await wire.open(protocols=[c.V2_PROTOCOL] if selected else [])
    assert event["type"] == "websocket.accept"
    assert event.get("subprotocol") == (c.V2_PROTOCOL if selected else None)
    await wire.send(
        dict(
            type="hello",
            version="computer.v2" if v2 else "computer.v1",
            scope=wire.scope,
            arbitration="desktop.v1",
        )
    )


@pytest.mark.parametrize(("v2", "selected"), [(False, True), (True, False), (False, False)])
async def test_v1_never_silently_accepts_unnegotiated_output(logged_in, v2, selected):
    pair = await logged_in.client.put(DESK + "/pair", json={"name": "演练电脑"})
    wire = Wire(logged_in, pair.json()["token"], SCOPE)
    try:
        await hello(wire, v2=v2, selected=selected)
        assert (await wire.read())["type"] == "websocket.close"
    finally:
        await wire.close()


@pytest_asyncio.fixture
async def export(logged_in, tmp_path):
    env = logged_in
    env.app.state.router = Scripted()
    env.app.state.router.choices = [SAVE]
    pair = await env.client.put(DESK + "/pair", json={"name": "演练电脑"})
    wire = Wire(env, pair.json()["token"], SCOPE)
    root = tmp_path.resolve()
    source = root / "虚构公告.txt"
    source.write_text("舞台时刻表", encoding="utf-8")
    output = root / "本机地图.json"
    witness = ArtifactWitness(source, output, "json")
    try:
        await hello(wire)
        welcome = await wire.recv("welcome")
        assert welcome["version"] == "computer.v2"
        wire.epoch = welcome["epoch"]
        await wire.pulse()
        await wire.until(lambda data: data["ready"])
        assert (await env.client.put(DESK + "/control", json={"paused": False})).status_code == 200
        wire.http.headers["Accept"] = c.V2_MEDIA
        status = await wire.http.get(ROOT)
        assert status.headers["Content-Type"] == c.V2_MEDIA
        assert "no-store" in status.headers["Cache-Control"]
        assert (await wire.grant(mode="operate"))["scope"]["artifact"] == "json"
        yield wire, witness, source, output
    finally:
        await wire.close()


async def observe(wire, witness, **patch):
    watch = await wire.watch()
    assert watch["check"] == "artifact" and watch["goal_rev"] > 0
    assert "value" not in watch
    data = wire.observation(
        watch,
        targets=[TARGET],
        output_ref=witness.output_ref,
        artifact=witness.read(watch["run_id"]).model_dump(),
    )
    await wire.send({**data, **patch})
    return watch


async def issue(wire, witness, *, lost=False):
    run = await wire.start(goal="在工作副本标出西岸并导出", check="artifact", value=None)
    assert run["artifact"]["review"] == "pending"
    await observe(wire, witness)
    prepared = await wire.recv("prepare")
    assert prepared["action"] == SAVE
    permit = await wire.issue(prepared)
    await wire.send(
        {
            **operation(permit),
            "type": "receipt",
            "dispatch": "unknown" if lost else "returned",
            "effect": "unknown" if lost else "observed",
            "proof": "" if lost else "scene_changed",
        }
    )
    await wire.recv("unwatch")
    return run


async def review(wire, witness, run):
    await observe(wire, witness)
    await wire.recv("unwatch")
    current = await wire.detail(run)
    assert current["state"] == "waiting" and current["decision"]["kind"] == "review"
    assert current["artifact"]["review"] == "waiting" and current["artifact"]["output"] == "ready"
    response = await wire.command(current, "approve", decision_id=current["decision"]["id"])
    assert response.status_code == 200
    assert response.json()["state"] == "queued"
    assert response.json()["artifact"]["review"] == "rechecking"
    return current


@pytest.mark.parametrize("changed", ["none", "version", "original", "removed", "lost"])
async def test_human_acceptance_requires_live_recheck_of_the_same_version(export, changed):
    wire, witness, source, output = export
    run = await issue(wire, witness, lost=changed == "lost")
    output.write_text('{"岸别":"西"}', encoding="utf-8")
    pending = await review(wire, witness, run)
    assert pending["artifact"]["version"] == 1
    if changed == "version":
        output.write_text('{"岸别":"东"}', encoding="utf-8")
        second = await review(wire, witness, run)
        assert second["artifact"]["version"] == 2
        assert "变化" in second["decision"]["detail"]
        assert second["decision"]["id"] != pending["decision"]["id"]
    if changed == "original":
        source.write_bytes(b"changed")
    if changed == "removed":
        output.unlink()
    await observe(wire, witness)
    await wire.recv("unwatch")
    item = await wire.detail(run)
    if changed in {"original", "removed"}:
        assert item["state"] == "paused" and not item["outcome"]
        assert item["reason"] == ("original_changed" if changed == "original" else "output_removed")
        assert item["artifact"]["review"] == "pending"
    else:
        assert item["outcome"] == "achieved"
        assert item["artifact"]["original"] == "same" and item["artifact"]["review"] == "accepted"
        if changed == "lost":
            assert "仍未知" in item["summary"]
    assert len(wire.env.app.state.router.requests) == 1
    async with session_scope() as db:
        row = await db.get(cu.Run, run["id"])
        for private in (source.name, output.name, "岸别", witness.version_ref, witness.output_ref):
            if private:
                assert private not in json.dumps([row.evidence, item], ensure_ascii=False)
        assert row.seq == 1


async def test_incomplete_file_can_be_rechecked_without_repeating_export(export):
    wire, witness, _, output = export
    run = await issue(wire, witness)
    output.write_bytes(b"[")
    await observe(wire, witness)
    await wire.recv("unwatch")
    paused = await wire.detail(run)
    assert paused["reason"] == "output_incomplete" and not paused["decision"]
    output.write_bytes(b"[]")
    assert (await wire.command(paused, "resume")).status_code == 200
    await review(wire, witness, run)
    assert len(wire.env.app.state.router.requests) == 1


async def test_v1_can_stop_but_cannot_approve_artifact_and_lost_evidence_never_falls_back(export):
    wire, witness, _, output = export
    run = await issue(wire, witness)
    output.write_bytes(b"[]")
    await observe(wire, witness)
    await wire.recv("unwatch")
    pending = await wire.detail(run)
    del wire.http.headers["Accept"]
    assert (await wire.status())["scope"]["artifact"] is None
    legacy = await wire.detail(run)
    assert legacy["decision"] is None and legacy["artifact"] is None
    assert (
        await wire.command(legacy, "approve", decision_id=pending["decision"]["id"])
    ).status_code == 409
    assert (await wire.command(legacy, "stop")).json()["state"] == "ended"


@pytest.mark.parametrize(
    "patch", [dict(artifact=None), dict(output_ref=None), dict(check_result="copy_created")]
)
async def test_unsupported_evidence_cannot_downgrade_to_a_copy(export, patch):
    wire, witness, _, _ = export
    run = await wire.start(check="artifact", value=None)
    await observe(wire, witness, **patch)
    assert (await wire.read())["type"] == "websocket.close"
    await wire.close()
    assert not (await wire.detail(run))["outcome"]
    assert not wire.env.app.state.router.requests
