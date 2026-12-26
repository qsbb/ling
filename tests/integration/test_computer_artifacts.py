"""End-to-end evidence checks. Only the application and model proposals are scripted."""

import json
from uuid import uuid4

import pytest
import pytest_asyncio
from connectors.desktop.computer_artifacts import ArtifactWitness
from PIL import Image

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
    protocol = c.V2_FRAMES if wire.scope.get("guarded_copy") else c.V2_PROTOCOL
    event = await wire.open(protocols=[protocol] if selected else [])
    assert event["type"] == "websocket.accept"
    assert event.get("subprotocol") == (protocol if selected else None)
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
async def export(logged_in, tmp_path, request):
    env = logged_in
    env.app.state.router = Scripted()
    env.app.state.router.choices = [SAVE]
    pair = await env.client.put(DESK + "/pair", json={"name": "演练电脑"})
    wire = Wire(env, pair.json()["token"], SCOPE)
    root = tmp_path.resolve()
    kind = getattr(request, "param", None)
    if kind == "region":
        source, output = root / "原图.png", root / "本机地图.png"
        Image.new("RGB", (120, 96), "white").save(source)
        witness = ArtifactWitness(
            source, output, "png", area=c.Crop(x=10, y=30, width=25, height=40)
        )
        wire.scope = {**SCOPE, "artifact": "png", "guarded_copy": True, "check_region": True}
    else:
        source = root / "虚构公告.txt"
        source.write_text("舞台时刻表", encoding="utf-8")
        output = root / "本机地图.json"
        witness = ArtifactWitness(source, output, "json")
    if kind in {"project", "region"}:
        base = witness.track(root / "本机项目")
        wire.scope = {**wire.scope, "project": base.model_dump()}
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
        assert (await wire.grant(mode="operate"))["scope"]["artifact"] == witness.format
        yield wire, witness, source, output
    finally:
        await wire.close()


async def released(wire, watch):
    stop = await wire.recv("unwatch")
    assert stop["run_id"] == watch["run_id"]
    if wire.scope.get("guarded_copy"):
        # The negotiated frames protocol needs an explicit release even without an image.
        await wire.send(
            dict(
                type="pulse",
                epoch=wire.epoch,
                ready=True,
                taken=False,
                idle=True,
                request_ref=uuid4().hex,
                released_watch=watch["watch_id"],
            )
        )


async def observe(wire, witness, **patch):
    watch = await wire.watch()
    assert watch["check"] == "artifact" and watch["goal_rev"] > 0
    assert "value" not in watch
    data = wire.observation(
        watch,
        targets=[TARGET],
        output_ref=witness.output_ref,
        artifact=witness.read(watch["run_id"], watch.get("keep_version")).model_dump(),
    )
    await wire.send({**data, **patch})
    return watch


async def issue(wire, witness, *, lost=False):
    run = await wire.start(goal="在工作副本标出西岸并导出", check="artifact", value=None)
    assert run["artifact"]["review"] == "pending"
    watch = await observe(wire, witness)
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
    await released(wire, watch)
    return run


async def review(wire, witness, run):
    watch = await observe(wire, witness)
    await released(wire, watch)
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
    watch = await observe(wire, witness)
    await released(wire, watch)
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
    watch = await observe(wire, witness)
    await released(wire, watch)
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
    watch = await observe(wire, witness)
    await released(wire, watch)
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


@pytest.mark.parametrize("export", ["project"], indirect=True)
@pytest.mark.parametrize("event", ["ordinary", "changed", "busy", "another", "decline"])
async def test_preserve_only_the_approved_version_in_the_selected_project(export, event):
    from connectors.desktop.computer_files import Selection
    from connectors.desktop.computer_versions import Project

    wire, witness, source, output = export
    legacy = (await wire.http.get(ROOT, headers={"Accept": "application/json"})).json()
    assert "project_ref" not in str(legacy)
    run = await issue(wire, witness)
    project = witness.project
    output.write_bytes(b'{"bank": "west"}')
    assert project.list_versions()[0] == 1
    if event == "decline":
        watch = await observe(wire, witness)
        assert not watch.get("keep_version")
        await released(wire, watch)
        current = await wire.detail(run)
        assert (
            await wire.command(current, "reject", decision_id=current["decision"]["id"])
        ).is_success
        assert len(project.list_versions()[1]) == 1
        return
    await review(wire, witness, run)
    assert len(project.list_versions()[1]) == 1
    approved = witness.version_ref
    if event == "changed":
        output.write_bytes(b'{"bank": "east"}')
    if event == "another":
        edit = source.with_name("别人补一笔.txt")
        edit.write_bytes(b"new drawing")
        assert project.record_change(1, Selection(edit)) == (2, False)
    if event == "busy":
        storage = project.db.path
        storage.rename(storage.with_name("saved.db"))
    watch = await observe(wire, witness)
    assert watch["keep_version"] == approved
    await released(wire, watch)
    current = await wire.detail(run)
    if event == "changed":
        assert current["state"] == "waiting" and current["artifact"]["version"] == 2
        assert current["artifact"]["review"] == "waiting"
        assert not current["artifact"].get("saved")
        assert len(project.list_versions()[1]) == 1
        return
    if event == "busy":
        assert current["state"] == "paused" and current["reason"] == "version_unavailable"
        assert current["artifact"]["output"] == "ready"
        assert not current["artifact"].get("saved")
        storage.with_name("saved.db").rename(storage)
        assert len(project.list_versions()[1]) == 1
        assert (await wire.command(current, "resume")).is_success
        await review(wire, witness, run)
        watch = await observe(wire, witness)
        await released(wire, watch)
        current = await wire.detail(run)
        assert len(wire.env.app.state.router.requests) == 1
    assert current["state"] == "ended" and current["artifact"]["review"] == "accepted"
    saved = current["artifact"]["saved"]
    number = 3 if event == "another" else 2
    assert saved == dict(project_ref=project.id, number=number, base=1, separate=event == "another")
    assert approved not in str(current) and str(project.root) not in str(current)
    output.write_bytes(b'{"changed": true}')
    reopened = Project(project.root)
    assert reopened.list_versions()[0] == 2
    copy = Selection(output.with_name("找回的地图.json"))
    reopened.restore(number, copy)
    assert copy.path.read_bytes() == b'{"bank": "west"}'
    assert output.read_bytes() == b'{"changed": true}'


@pytest.mark.parametrize("export", ["project"], indirect=True)
@pytest.mark.parametrize("field", ["project", "number", "before"])
async def test_reject_invented_or_unrequested_local_version_confirmation(export, field):
    wire, witness, _, output = export
    run = await issue(wire, witness)
    output.write_bytes(b'{"bank": "west"}')
    if field != "before":
        await review(wire, witness, run)
    watch = await wire.watch()
    artifact = witness.read(run["id"]).model_dump()
    artifact["saved"] = dict(
        project_ref="wrong" if field == "project" else witness.project.id,
        number=1 if field == "number" else 2,
        base=1,
        separate=False,
    )
    await wire.send(
        wire.observation(watch, targets=[TARGET], output_ref=witness.output_ref, artifact=artifact)
    )
    assert (await wire.read())["type"] == "websocket.close"
    assert not (await wire.detail(run)).get("outcome")


@pytest.mark.parametrize("negotiated", [False, True])
async def test_guided_copy_only_reports_protection_to_the_negotiated_owner_view(
    logged_in, negotiated
):
    pair = await logged_in.client.put(DESK + "/pair", json={"name": "演练电脑"})
    wire = Wire(logged_in, pair.json()["token"], {**SCOPE, "guarded_copy": True})
    try:
        protocol = c.V2_FRAMES if negotiated else c.V2_PROTOCOL
        assert (await wire.open(protocols=[protocol]))["subprotocol"] == protocol
        await wire.send(
            dict(type="hello", version="computer.v2", arbitration="desktop.v1", scope=wire.scope)
        )
        if not negotiated:
            assert (await wire.read())["type"] == "websocket.close"
            return
        wire.epoch = (await wire.recv("welcome"))["epoch"]
        await wire.pulse()
        await wire.until(lambda data: data["ready"])
        assert not (await wire.status())["scope"].get("guarded_copy")
        assert (await logged_in.client.put(DESK + "/control", json={"paused": False})).is_success
        wire.http.headers["Accept"] = c.V2_MEDIA
        assert (await wire.grant(mode="operate"))["scope"]["guarded_copy"]
        assert (await wire.status())["scope"]["guarded_copy"]
        wire.http.headers["Accept"] = "application/json"
        old = (await wire.status())["grants"][0]
        assert not old["scope"].get("guarded_copy") and not old["available"]
    finally:
        await wire.close()


@pytest.mark.parametrize("export", ["region"], indirect=True)
async def test_wrong_bank_and_replacement_after_review_both_stop_before_acceptance(export):
    wire, witness, source, output = export
    wire.http.headers["Accept"] = "application/json"
    old = await wire.status()
    assert not old["scope"].get("check_region") and not old["grants"][0]["scope"].get(
        "check_region"
    )
    wire.http.headers["Accept"] = c.V2_MEDIA
    assert (await wire.status())["scope"]["check_region"]
    run = await issue(wire, witness)

    def paint(x):
        with Image.open(source) as image:
            image.putpixel((x, 40), (20, 80, 190))
            image.save(output)

    for index, wrong in enumerate([90, 35]):
        paint(wrong)
        watch = await observe(wire, witness)
        await released(wire, watch)
        paused = await wire.detail(run)
        assert paused["state"] == "paused" and paused["reason"] == "region_outside"
        assert paused["artifact"]["output"] == "ready" and not paused["outcome"]
        assert paused["artifact"]["region"] == "outside" and not paused["decision"]
        assert len(witness.project.list_versions()[1]) == 1
        paint(20 + index)
        assert (await wire.command(paused, "resume")).is_success
        accepted = await review(wire, witness, run)
        assert accepted["artifact"]["region"] == "matches"
    watch = await observe(wire, witness)
    await released(wire, watch)
    final = await wire.detail(run)
    assert final["outcome"] == "achieved" and final["artifact"]["review"] == "accepted"
    assert final["artifact"]["version"] == 4 and final["artifact"]["saved"]["number"] == 2
    assert len(wire.env.app.state.router.requests) == 1
    assert witness.project.list_versions()[0] == 2


@pytest.mark.parametrize("export", ["region", "plain"], indirect=True)
async def test_region_evidence_must_match_the_selected_scope(export):
    wire, witness, source, output = export
    run = await issue(wire, witness)
    if witness.region:
        output.write_bytes(source.read_bytes())
    else:
        output.write_bytes(b"{}")
    report = witness.read(run["id"]).model_dump()
    report["region"] = None if witness.region else "matches"
    await observe(wire, witness, artifact=report)
    assert (await wire.read())["type"] == "websocket.close"
    assert not (await wire.detail(run))["outcome"]
