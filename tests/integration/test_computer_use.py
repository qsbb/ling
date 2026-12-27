"""Real ASGI routes + PostgreSQL. Every control and observation is synthetic."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from ling.domains.desktop import computer_use as cu
from ling.domains.desktop.service import lock_device
from ling.infra.db import session_scope
from ling.infra.models import utcnow
from ling.kernel import computer_use
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk

pytestmark = pytest.mark.w0_web

DESK = "/v1/desktop"
ROOT = DESK + "/computer"
GOAL = "把这一稿填进渡口的说明栏"
MATERIAL = "东岸渡口 · 样稿三号"
FIELD = {"scope_ref": "scope_a", "label": "示例编辑区", "kind": "field", "actions": ["set_value"]}
EDIT = {"kind": "set_value", "target_ref": "field_a", "material": "selected"}


class Scripted:
    def __init__(self):
        self.choices = [EDIT]
        self.requests = []

    async def stream(self, cfg, **kwargs):
        assert kwargs["allow_fallback"] is False
        await kwargs["recheck_authorization"]()
        self.requests.append(kwargs)
        value = self.choices.pop(0)
        if callable(value):
            value = await value()
        target = kwargs["pinned_target"]
        reply = json.dumps(value) if isinstance(value, dict) else value
        yield ModelChunk(delta=reply), StreamOutcome(target=target)
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(target=target)


class Wire:
    def __init__(self, env, token, scope=FIELD):
        self.env, self.http, self.token, self.scope = env, env.client, token, scope
        self.sent, self.received = asyncio.Queue(), asyncio.Queue()
        self.task = None
        self.seq = 0
        self.epoch = 0

    async def open(self, query=b"", *, protocols=()):
        self.sent, self.received = asyncio.Queue(), asyncio.Queue()
        path = DESK + "/companion/computer"
        self.task = asyncio.create_task(
            self.env.app(
                {
                    "type": "websocket",
                    "asgi": {"version": "3.0"},
                    "scheme": "wss",
                    "subprotocols": list(protocols),
                    "path": path,
                    "raw_path": path.encode(),
                    "query_string": query,
                    "headers": [(b"authorization", ("Bearer " + self.token).encode())],
                    "client": ("127.0.0.1", 52000),
                    "server": ("testserver", 443),
                    "root_path": "",
                },
                self.sent.get,
                self.received.put,
            )
        )
        await self.sent.put({"type": "websocket.connect"})
        return await self.read()

    async def connect(self, *, wake=False):
        assert (await self.open())["type"] == "websocket.accept"
        await self.send(
            dict(
                type="hello",
                version="computer.v1",
                arbitration="desktop.v1",
                scope=self.scope,
                **({"wake": True} if wake else {}),
            )
        )
        self.epoch = (await self.recv("welcome"))["epoch"]
        await self.pulse()
        await self.until(lambda data: data["ready"])

    async def close(self):
        if self.task:
            await self.sent.put({"type": "websocket.disconnect", "code": 1000})
            await asyncio.wait_for(self.task, 4)
            self.task = None

    async def send(self, frame):
        await self.sent.put({"type": "websocket.receive", "text": json.dumps(frame)})

    async def read(self):
        try:
            return await asyncio.wait_for(self.received.get(), 4)
        except TimeoutError:
            if self.task.done():
                self.task.result()
            raise

    async def recv(self, kind):
        msg = await self.read()
        assert msg["type"] == "websocket.send", msg
        frame = json.loads(msg["text"])
        assert frame["type"] == kind, frame
        return frame

    async def pulse(self, taken=False, idle=True):
        await self.send(
            dict(
                type="pulse",
                epoch=self.epoch,
                request_ref=uuid4().hex,
                ready=True,
                taken=taken,
                idle=idle,
            )
        )

    async def status(self):
        r = await self.http.get(ROOT)
        assert r.status_code == 200, r.text
        return r.json()

    async def until(self, condition):
        async with asyncio.timeout(4):
            while True:
                data = await self.status()
                if condition(data):
                    return data
                await asyncio.sleep(0.01)

    async def grant(self, key="grant_a", **kwargs):
        status = await self.status()
        assert status["action_model"], status
        data = dict(
            scope_ref=self.scope["scope_ref"],
            expected_revision=0,
            mode="field",
            purposes=["manual"],
            action_model=status["action_model"]["key"],
        )
        r = await self.http.put(f"{ROOT}/grants/{key}", json={**data, **kwargs})
        assert r.status_code == 200, r.text
        return r.json()

    async def start(self, **kwargs):
        request = dict(
            request_id=str(uuid4()),
            goal=GOAL,
            grant_id="grant_a",
            grant_revision=1,
            check="value",
            value=MATERIAL,
        )
        r = await self.http.post(ROOT + "/runs", json={**request, **kwargs})
        assert r.status_code == 202, r.text
        return r.json()

    async def detail(self, run):
        return (await self.http.get(ROOT + "/runs/" + run["id"])).json()

    async def command(self, run, kind, **kwargs):
        body = dict(command_id=str(uuid4()), expected_revision=run["revision"], kind=kind)
        return await self.http.post(f"{ROOT}/runs/{run['id']}/commands", json={**body, **kwargs})

    async def watch(self):
        await self.pulse()
        return await self.recv("watch")

    def observation(self, watch, state="state_a", **kwargs):
        self.seq += 1
        return {
            **only(watch, "epoch", "run_id", "run_revision", "watch_id", "scope_ref"),
            "type": "observation",
            "obs_id": uuid4().hex,
            "capture_seq": self.seq,
            "scene_ref": "doc_a",
            "targets": [
                dict(
                    target_ref="field_a",
                    state_ref=state,
                    role="Edit",
                    name="示例说明",
                    actions=["set_value"],
                )
            ],
            **kwargs,
        }

    async def prepare(self):
        watch = await self.watch()
        assert watch["value"] == MATERIAL
        await self.send(self.observation(watch))
        return await self.recv("prepare")

    async def issue(self, prepare):
        await self.send({**operation(prepare), "type": "ready", "ready_id": "ready_a"})
        result = await self.recv("permit")
        assert result["ready_id"] == "ready_a" and 0 < result["remaining_ms"] <= 10000
        return result

    def proof(self, permit):
        return {
            **operation(permit),
            "type": "receipt",
            "dispatch": "returned",
            "effect": "verified",
            "proof": "value_matches",
        }


def only(msg, *keys):
    return {k: msg[k] for k in keys}


def operation(msg):
    return only(msg, "epoch", "run_id", "run_revision", "op_id", "seq")


@pytest_asyncio.fixture
async def wire(logged_in):
    env = logged_in
    env.app.state.router = Scripted()
    r = await env.client.put(DESK + "/pair", json={"name": "示例设备"})
    w = Wire(env, r.json()["token"])
    await w.connect()
    r = await env.client.put(DESK + "/control", json={"paused": False})
    assert r.status_code == 200
    try:
        yield w
    finally:
        await w.close()


async def test_field_from_request_through_real_wire_and_verified_evidence(wire):
    grant = await wire.grant()
    assert grant["available"], grant
    key = str(uuid4())
    run = await wire.start(request_id=key)
    assert (await wire.start(request_id=key))["id"] == run["id"]
    collision = await wire.http.post(
        ROOT + "/runs",
        json=dict(
            request_id=key, grant_id="grant_a", grant_revision=1, goal="换目标", check="explore"
        ),
    )
    assert collision.status_code == 409
    prepare = await wire.prepare()
    assert prepare["action"] == EDIT
    assert MATERIAL not in wire.env.app.state.router.requests[0]["messages"][-1].content
    permit = await wire.issue(prepare)
    async with session_scope() as db:
        step = await db.get(cu.Step, permit["op_id"])
        assert step.phase == "issued" and not step.effect
        running = await db.get(cu.Run, run["id"])
        assert GOAL not in running.sealed and MATERIAL not in str(running.__dict__)
    assert (await wire.detail(run))["state"] == "running"
    await wire.send(wire.proof(permit))
    await wire.recv("unwatch")
    await wire.send(wire.proof(permit))
    status = await wire.status()
    assert len(status["runs"]) == 1
    result = status["runs"][0]
    assert (result["state"], result["outcome"], result["seq"]) == ("ended", "achieved", 1)
    assert MATERIAL not in json.dumps(status, ensure_ascii=False)
    async with session_scope() as db:
        assert (await db.get(cu.Step, permit["op_id"])).effect == "verified"
        assert (await lock_device(db, wire.env.settings.actor_id)).computer_input is None


async def test_handshake_requires_header_pairing_and_no_query(wire):
    for token, query in [("z" * 43, b""), (wire.token, b"token=wrong")]:
        peer = Wire(wire.env, token)
        assert (await peer.open(query))["type"] == "websocket.close"
        await peer.close()
    assert (await wire.status())["ready"]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=wire.env.app), base_url="https://testserver"
    ) as anonymous:
        r = await anonymous.get(ROOT, headers={"authorization": "Bearer " + wire.token})
        assert r.status_code == 401
        assert (await anonymous.get(ROOT + "/attention")).status_code == 401
    r = await wire.http.post(
        ROOT + "/runs",
        json=dict(
            request_id=str(uuid4()),
            goal="伪造来源",
            grant_id="grant_a",
            grant_revision=1,
            source="life",
            check="explore",
        ),
    )
    assert r.status_code == 422


async def test_withdraw_after_ready_and_before_permit_writes_nothing(wire):
    await wire.grant()
    run = await wire.start()
    prepare = await wire.prepare()
    assert (await wire.http.delete(ROOT + "/grants/grant_a")).status_code == 204
    await wire.send({**operation(prepare), "type": "ready", "ready_id": "stale"})
    await wire.recv("unwatch")
    async with session_scope() as db:
        step = await db.get(cu.Step, prepare["op_id"])
        assert step.effect == "not_called" and step.phase == "settled"
        assert (await db.get(cu.Run, run["id"])).sealed == ""
    assert (await wire.detail(run))["state"] == "ended"


async def test_confirm_single_use_rechecks_target_and_version(wire):
    await wire.grant(confirm_input=True)
    run = await wire.start()
    assert (await wire.http.get(ROOT + "/attention")).json() is False
    await wire.send(wire.observation(await wire.watch()))
    await wire.recv("unwatch")
    waiting = await wire.detail(run)
    decision = waiting["decision"]["id"]
    assert waiting["decision"]["text"] == MATERIAL
    hint = await wire.http.get(ROOT + "/attention")
    assert hint.headers["cache-control"] == "no-store"
    assert hint.json() is True
    key = str(uuid4())
    for _ in range(2):
        approved = await wire.command(waiting, "approve", decision_id=decision, command_id=key)
        assert approved.json()["state"] == "queued"
    assert (await wire.http.get(ROOT + "/attention")).json() is False
    assert (await wire.command(waiting, "reject", decision_id=decision)).status_code == 409
    await wire.send(wire.observation(await wire.watch(), state="changed_by_user"))
    await wire.recv("unwatch")
    result = await wire.detail(run)
    assert (result["reason"], result["seq"]) == ("target_changed", 0)


async def test_attention_stays_reachable_after_newer_jobs_fill_the_list(wire):
    await wire.grant(confirm_input=True)
    first = await wire.start()
    await wire.send(wire.observation(await wire.watch()))
    await wire.recv("unwatch")
    newer = [await wire.start(goal=f"排队任务 {i}") for i in range(20)]
    assert (await wire.http.get(ROOT + "/attention")).json() is True
    runs = (await wire.status())["runs"]
    assert len(runs) == 20
    assert runs[0]["id"] == first["id"] and runs[0]["decision"]
    focus = newer[0]["id"]
    selected = (await wire.http.get(ROOT, params={"focus": focus})).json()["runs"]
    assert [item["id"] for item in selected[:2]] == [focus, first["id"]]


@pytest.mark.parametrize("case", ["owner", "admin", "expired"])
async def test_attention_requires_current_owner_and_valid_authority(wire, case):
    from tests.integration.test_voice_reply_acceptance import _create_and_login

    await wire.grant(confirm_input=True)
    run = await wire.start()
    await wire.send(wire.observation(await wire.watch()))
    await wire.recv("unwatch")
    assert (await wire.http.get(ROOT + "/attention")).json() is True
    if case == "expired":
        async with session_scope() as db:
            (await db.get(cu.Run, run["id"])).expires_at = utcnow() - timedelta(seconds=1)
    else:
        await _create_and_login(wire.env, role=case)
    hint = await wire.http.get(ROOT + "/attention")
    if case == "admin":
        assert hint.status_code == 403
    else:
        assert hint.json() is False


async def test_takeover_cancels_inference_and_requires_new_observation(wire):
    await wire.grant()
    run = await wire.start()
    started, ended = asyncio.Event(), asyncio.Event()

    async def slow():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()

    wire.env.app.state.router.choices = [slow]
    await wire.send(wire.observation(await wire.watch()))
    await asyncio.wait_for(started.wait(), 3)
    await wire.pulse(taken=True)
    await wire.recv("unwatch")
    await asyncio.wait_for(ended.wait(), 3)
    paused = await wire.detail(run)
    assert paused["state"] == "paused" and paused["seq"] == 0
    assert (await wire.command(paused, "resume")).status_code == 409
    await wire.pulse()
    await wire.until(lambda s: not s["taken"])
    assert (await wire.command(paused, "resume")).status_code == 200
    await wire.send(wire.observation(await wire.watch(), check_result="value_matches"))
    await wire.recv("unwatch")
    assert (await wire.detail(run))["outcome"] == "already_satisfied"


async def test_lost_receipt_reconnect_looks_up_original_never_reissues(wire):
    await wire.grant()
    run = await wire.start()
    permit = await wire.issue(await wire.prepare())
    await wire.close()
    old = await wire.detail(run)
    assert old["state"] == "paused"
    async with session_scope() as db:
        device = await lock_device(db, wire.env.settings.actor_id)
        device.computer_input = {
            **device.computer_input,
            "until": (utcnow() - timedelta(seconds=1)).timestamp(),
        }
    await wire.connect()
    query = await wire.recv("status")
    assert query["op_id"] == permit["op_id"] and query["original_epoch"] == permit["epoch"]
    await wire.send({**query, "receipt": None})
    await wire.recv("ack")
    await wire.pulse()
    await wire.until(lambda s: "尚待核实" in s["runs"][0]["summary"])
    assert (await wire.command(old, "resume")).status_code == 200
    await wire.send(wire.observation(await wire.watch()))
    await wire.recv("unwatch")
    waiting = await wire.detail(run)
    assert waiting["decision"]["kind"] == "uncertain" and waiting["seq"] == 1
    assert len(wire.env.app.state.router.requests) == 1
    async with session_scope() as db:
        assert (await db.scalars(select(cu.Step))).one().effect == "unknown"


async def test_pause_after_issue_until_late_receipt_never_implies_local_takeover(wire):
    await wire.grant()
    run = await wire.start()
    permit = await wire.issue(await wire.prepare())
    paused = (await wire.command(run, "pause")).json()
    assert paused["state"] == "paused" and paused["reason"] == "task_paused"
    assert "尚待核实" in paused["summary"]
    assert (await wire.command(paused, "resume")).status_code == 409
    await wire.send(wire.proof(permit))
    await wire.recv("unwatch")
    result = await wire.detail(run)
    assert result["state"] == "paused" and not result["outcome"]
    assert "内容一致" in result["summary"]
    assert (await wire.command(result, "resume")).status_code == 200
    await wire.send(wire.observation(await wire.watch(), check_result="value_matches"))
    await wire.recv("unwatch")
    assert (await wire.detail(run))["outcome"] == "already_satisfied"
    assert len(wire.env.app.state.router.requests) == 1


async def test_stop_after_issue_preserves_outcome_without_restarting(wire):
    await wire.grant()
    run = await wire.start()
    permit = await wire.issue(await wire.prepare())
    r = await wire.command(run, "stop")
    assert r.json()["state"] == "stopping"
    assert "尚待核实" in r.json()["summary"]
    await wire.send(wire.proof(permit))
    await wire.recv("unwatch")
    result = await wire.detail(run)
    assert result["state"] == "ended" and result["reason"] == "stopped"
    assert "内容一致" in result["summary"]
    assert (await wire.command(result, "resume")).status_code == 409


async def test_old_grant_and_stale_model_decision_cannot_change_target(wire, monkeypatch):
    await wire.grant()
    run = await wire.start()
    watch = await wire.watch()
    monkeypatch.setattr(computer_use, "gate", lambda *args: "new_generation")
    await wire.send(wire.observation(watch))
    await wire.recv("unwatch")
    assert not wire.env.app.state.router.requests
    assert (await wire.detail(run))["reason"] == "emergency_stop"


async def note_online(wire):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=wire.env.app),
        base_url="https://testserver",
        headers={"Authorization": "Bearer " + wire.token, "X-Ling-Input": "desktop.v1"},
    ) as companion:
        assert (await companion.post(DESK + "/companion/poll", json={"ready": True})).json() == {
            "task": None
        }


async def test_computer_only_does_not_advertise_notepad(wire):
    payload = dict(request_id=str(uuid4()), text="记事本需要自己的伴生端")
    device = (await wire.http.get(DESK)).json()["device"]
    assert device["state"] == "ready" and not device["notepad_ready"]
    assert (await wire.http.post(DESK + "/tasks", json=payload)).status_code == 409
    await note_online(wire)
    assert (await wire.http.get(DESK)).json()["device"]["notepad_ready"]
    assert (await wire.http.post(DESK + "/tasks", json=payload)).status_code == 201


async def test_notepad_and_qq_must_not_pick_up_during_computer_input(wire):
    from connectors.desktop.qq_actions import other_input_busy

    await wire.grant()
    await wire.start()
    permit = await wire.issue(await wire.prepare())
    await note_online(wire)
    note = dict(request_id=str(uuid4()), text="记事本回归")
    assert (await wire.http.post(DESK + "/tasks", json=note)).status_code == 201
    async with session_scope() as db:
        assert await other_input_busy(db, wire.env.settings.actor_id)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=wire.env.app),
        base_url="https://testserver",
        headers={"Authorization": "Bearer " + wire.token},
    ) as companion:
        path = DESK + "/companion/poll"
        assert (await companion.post(path, json={"ready": True})).json() == {"task": None}
        await wire.send(wire.proof(permit))
        await wire.recv("unwatch")
        assert (await companion.post(path, json={"ready": True})).json()["task"]["text"] == note[
            "text"
        ]
    assert (await wire.http.get(DESK + "?device_only=true")).json()["tasks"] == []
    assert note["text"] not in json.dumps(await wire.status(), ensure_ascii=False)


@pytest.mark.parametrize("origin", ["notepad", "qq"])
async def test_other_client_claims_during_preflight_invalidate_candidate(wire, origin):
    await wire.grant()
    run = await wire.start()
    prepare = await wire.prepare()
    if origin == "notepad":
        await note_online(wire)
        payload = dict(request_id=str(uuid4()), text="另一任务")
        assert (await wire.http.post(DESK + "/tasks", json=payload)).status_code == 201
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=wire.env.app), base_url="https://testserver"
        ) as companion:
            claim = await companion.post(
                DESK + "/companion/poll",
                json={"ready": True},
                headers={"Authorization": "Bearer " + wire.token},
            )
            assert claim.json()["task"]
    else:
        from connectors.desktop.qq_actions import epoch

        async with session_scope() as db:
            device = await lock_device(db, wire.env.settings.actor_id)
            device.qq_grant = {
                "epoch": epoch(device),
                "job": {
                    "state": "crossed",
                    "until": (utcnow() + timedelta(seconds=10)).timestamp(),
                },
            }
    await wire.send({**operation(prepare), "type": "ready", "ready_id": "busy"})
    await wire.recv("unwatch")
    assert (await wire.detail(run))["reason"] == "input_busy"
    async with session_scope() as db:
        assert (await db.get(cu.Step, prepare["op_id"])).effect == "not_called"


@pytest.mark.parametrize(
    "proposal",
    [
        '{"kind":"set_value","kind":"finish"}',
        '{"kind":"finish"}{"kind":"set_value"}',
        {"kind": "type_text", "target_ref": "field_a", "text": "旁路"},
        {"kind": "set_value", "target_ref": "field_a", "text": "替换稿件"},
        {"kind": "set_value", "target_ref": "unrelated", "material": "selected"},
        {"kind": "set_value", "target_ref": "field_a", "material": "selected", "extra": 1},
    ],
)
async def test_model_cannot_override_material_target_or_ambiguous_stream(wire, proposal):
    await wire.grant()
    run = await wire.start()
    wire.env.app.state.router.choices = [proposal]
    await wire.send(wire.observation(await wire.watch()))
    await wire.recv("unwatch")
    assert (await wire.detail(run))["seq"] == 0


async def test_approval_preserves_target_and_only_executes_once(wire):
    await wire.grant(confirm_input=True)
    run = await wire.start()
    await wire.send(wire.observation(await wire.watch()))
    await wire.recv("unwatch")
    waiting = await wire.detail(run)
    response = await wire.command(waiting, "approve", decision_id=waiting["decision"]["id"])
    assert response.status_code == 200
    permit = await wire.issue(await wire.prepare())
    await wire.send(wire.proof(permit))
    await wire.recv("unwatch")
    assert len(wire.env.app.state.router.requests) == 1
    assert (await wire.detail(run))["outcome"] == "achieved"


async def test_native_proposal_with_finished_call_and_exact_identity(wire, monkeypatch):
    from ling.ports.model import ToolCall

    await wire.grant()
    await wire.start()
    router = wire.env.app.state.router
    monkeypatch.setattr(router, "native_tools_support", lambda *_: True, raising=False)

    async def propose(cfg, **kwargs):
        target = kwargs["pinned_target"]
        assert "computer_set_value" in {t.name for t in kwargs["tools"]}
        event = ToolCall(
            provider_call_id="call_a",
            name="computer_set_value",
            arguments=json.dumps(only(EDIT, "target_ref", "material")),
        )
        yield (
            ModelChunk(tool_call=event, provider_call_id="call_a", tool_call_complete=True),
            StreamOutcome(target=target, tool_call_proposed=True),
        )
        yield (
            ModelChunk(done=True, finish_reason="tool_calls"),
            StreamOutcome(target=target, tool_call_proposed=True),
        )

    monkeypatch.setattr(router, "stream", propose)
    assert (await wire.prepare())["action"] == EDIT


async def test_device_pause_and_repair_do_not_resurrect_grants(wire):
    await wire.grant()
    run = await wire.start()
    await wire.watch()
    assert (await wire.http.put(DESK + "/control", json={"paused": True})).status_code == 200
    await wire.pulse()
    await wire.recv("unwatch")
    assert (await wire.detail(run))["state"] == "paused"
    renewed = await wire.http.put(DESK + "/pair", json={"name": "另一台"})
    assert renewed.status_code == 200
    assert not (await wire.status())["grants"]
    assert (await wire.detail(run))["state"] == "ended"
    await wire.pulse()
    assert (await wire.read())["type"] == "websocket.close"


@pytest.mark.parametrize("dispatch", ["unknown", "partial"])
async def test_later_matching_field_does_not_rewrite_the_original_effect(wire, dispatch):
    await wire.grant()
    run = await wire.start()
    permit = await wire.issue(await wire.prepare())
    await wire.send(
        {**operation(permit), "type": "receipt", "dispatch": dispatch, "effect": dispatch}
    )
    await wire.recv("unwatch")
    # Another writer may have completed the field between the two observations.
    await wire.send(wire.observation(await wire.watch(), check_result="value_matches"))
    await wire.recv("unwatch")
    assert (await wire.detail(run))["outcome"] == "already_satisfied"
    async with session_scope() as db:
        original = await db.get(cu.Step, permit["op_id"])
        assert (original.dispatch, original.effect) == (dispatch, dispatch)
        assert (await db.get(cu.Run, run["id"])).evidence["op_effect"] == dispatch
    # Current evidence settles the user's goal. A genuinely new edit is still possible.
    wire.env.app.state.router.choices = [EDIT]
    next_run = await wire.start(value="下一版")
    await wire.send(wire.observation(await wire.watch(), state="state_b"))
    assert (await wire.recv("prepare"))["run_id"] == next_run["id"]


@pytest.mark.parametrize("same", [True, False])
async def test_reselecting_field_does_not_bypass_uncertain_effect_or_block_other_fields(wire, same):
    await wire.grant()
    first = await wire.start()
    permit = await wire.issue(await wire.prepare())
    await wire.send(
        {**operation(permit), "type": "receipt", "dispatch": "unknown", "effect": "unknown"}
    )
    await wire.recv("unwatch")
    assert (await wire.command(first, "stop")).json()["outcome"] == "unresolved"
    await wire.close()

    wire.scope = {**FIELD, "scope_ref": "reselected"}
    await wire.connect()
    await wire.grant(key="grant_b")
    second = await wire.start(grant_id="grant_b")
    target = "field_a" if same else "field_b"
    wire.env.app.state.router.choices = [{**EDIT, "target_ref": target}, EDIT]
    obs = wire.observation(await wire.watch())
    obs["targets"][0]["target_ref"] = target
    await wire.send(obs)
    if not same:
        assert (await wire.recv("prepare"))["run_id"] == second["id"]
        return
    await wire.recv("unwatch")
    waiting = await wire.detail(second)
    assert waiting["seq"] == 0 and waiting["decision"]["kind"] == "uncertain"
    assert (
        await wire.command(waiting, "approve", decision_id=waiting["decision"]["id"])
    ).is_success
    permit2 = await wire.issue(await wire.prepare())
    assert permit2["op_id"] != permit["op_id"]
    await wire.send(wire.proof(permit2))
    await wire.recv("unwatch")
    assert (await wire.detail(second))["outcome"] == "achieved"
    assert (await wire.detail(first))["outcome"] == "unresolved"


@pytest.mark.parametrize("same_output", [True, False])
async def test_uncertain_download_follows_output_across_two_save_dialogs(wire, same_output):
    await wire.close()
    wire.scope = dict(
        scope_ref="map", label="路线图", kind="window", verify_copy=True, actions=["invoke"]
    )
    await wire.connect()
    await wire.grant(mode="operate")
    wire.env.app.state.router.choices = [
        dict(kind="invoke", target_ref=ref) for ref in ("save_1", "save_2")
    ]

    async def save(dialog, output):
        run = await wire.start(goal="另存本次地图", check="copy", value=None)
        target = dict(
            role="Button",
            target_ref="save_" + dialog,
            actions=["invoke"],
            state_ref="visible",
            name="保存",
        )
        await wire.send(
            wire.observation(
                await wire.watch(),
                targets=[target],
                surface_ref="dialog_" + dialog,
                output_ref=output,
            )
        )
        return run

    first = await save("1", "file_a")
    permit = await wire.issue(await wire.recv("prepare"))
    await wire.send(
        {**operation(permit), "type": "receipt", "dispatch": "unknown", "effect": "unknown"}
    )
    await wire.recv("unwatch")
    await wire.command(first, "stop")
    second = await save("2", "file_a" if same_output else "file_b")
    if same_output:
        await wire.recv("unwatch")
        assert (await wire.detail(second))["decision"]["kind"] == "uncertain"
    else:
        assert (await wire.recv("prepare"))["run_id"] == second["id"]
    for call in wire.env.app.state.router.requests:
        payload = call["messages"][-1].content
        assert "file_a" not in payload and "dialog_1" not in payload


async def test_local_wake_after_commit_requests_only_a_fresh_pulse(wire):
    await wire.close()
    await wire.connect(wake=True)
    await wire.grant(confirm_input=True)
    run = await wire.start()
    assert await wire.recv("wake") == {"type": "wake", "epoch": wire.epoch}
    assert (await wire.detail(run))["state"] == "queued"
    assert not wire.env.app.state.router.requests and wire.received.empty()
    await wire.send(wire.observation(await wire.watch()))
    await wire.recv("unwatch")
    waiting = await wire.detail(run)
    assert (await wire.command(waiting, "approve", decision_id="stale")).status_code == 409
    assert wire.received.empty()
    response = await wire.command(waiting, "approve", decision_id=waiting["decision"]["id"])
    assert response.is_success
    await wire.recv("wake")
    assert (await wire.detail(run))["seq"] == 0
    await wire.pulse(taken=True)
    status = await wire.until(lambda s: s["taken"])
    assert status["runs"][0]["state"] == "paused" and wire.received.empty()
    await wire.close()
    assert wire.env.app.state.computer_wake is None
