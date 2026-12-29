"""Owner API → real PostgreSQL outbox → no-tool model → one private note."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select

from ling import worker
from ling.api.routes import private_practice as api
from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, MemoryRow, OutboxEvent
from ling.infra.private_practice import PrivatePracticeRow
from ling.kernel import private_practice as practice
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk

PATH = "/v1/private-practice"
EXCERPT = "像素动画教程：先限制色盘，然后画两帧。"


class Clock:
    now = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)

    def __call__(self):
        return self.now


class Model:
    def __init__(self):
        self.plan = {"action": "schedule", "after_minutes": 5}
        self.note = {"action": "note", "text": "先限色，再练习两帧。", "sources": ["S1"]}
        self.calls = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    async def stream(self, config, **kwargs):
        assert kwargs["profile"] == "life.action" and kwargs["allow_fallback"] is False
        assert not kwargs.get("tools")
        self.calls.append(kwargs["messages"])
        prompt, user = kwargs["messages"]
        if prompt.content == practice.PLAN_PROMPT:
            assert EXCERPT not in user.content
            result = self.plan
        else:
            assert EXCERPT in user.content
            self.started.set()
            await self.release.wait()
            result = self.note
        yield ModelChunk(delta=json.dumps(result, ensure_ascii=False), done=True), StreamOutcome()


@pytest.fixture
def run(logged_in, monkeypatch):
    clock, model = Clock(), Model()
    monkeypatch.setattr(api, "utcnow", clock)
    monkeypatch.setattr(worker, "utcnow", clock)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)

    async def no_router_refresh():
        pass

    monkeypatch.setattr(worker, "refresh_memory_router_if_stale", no_router_refresh)
    return logged_in.client, clock, model


def body():
    return {
        "request_id": str(uuid4()), "title": "学习一次像素动画",
        "timezone": "Asia/Shanghai", "begins_at": "2026-12-03T14:10:00+08:00",
        "ends_at": "2026-12-03T14:30:00+08:00",
        "sources": [{"label": "主人贴的公开教程片段", "excerpt": EXCERPT}],
    }


async def post(client, request=None):
    r = await client.post(PATH, json=request or body())
    assert r.status_code == 201, r.text
    assert r.headers["Cache-Control"] == "no-store" and EXCERPT not in r.text
    return r.json()["id"]


async def poll(client, task):
    r = await client.get(f"{PATH}/{task}")
    assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store", r.text
    return r.json()


async def drain():
    return await worker.drain_outbox(only_topic=practice.TOPIC)


async def approve(client, task, digest=None, allow=True):
    return await client.post(f"{PATH}/{task}/approve", json={
        "proposal_sha256": digest or (await poll(client, task))["proposal_sha256"],
        "allow_model_to_read_supplied_public_excerpts": allow,
    })


async def begin(run):
    client, clock, model = run
    task = await post(client)
    assert await drain() == 1 and (await approve(client, task)).status_code == 200
    clock.now += timedelta(minutes=15)
    return client, clock, model, task


async def test_approval_one_atomic_artifact_and_replayed_event(run):
    client, clock, model = run
    request = body()
    task = await post(client, request)
    assert await post(client, request) == task
    assert (await client.post(PATH, json=body())).status_code == 409
    assert (await client.post(PATH, json={**request, "title": "另一个目标"})).status_code == 409
    assert await drain() == 1
    proposal = await poll(client, task)
    assert proposal["state"] == "proposed" and proposal["scheduled_at"] == "2026-12-03T14:15:00+08:00"
    assert proposal["artifact_text"] is None and len(model.calls) == 1
    assert (await approve(client, task, "a"*64)).status_code == 409
    assert (await approve(client, task, allow=False)).status_code == 422
    assert (await approve(client, task)).status_code == 200
    assert (await approve(client, task)).status_code == 200
    assert await drain() == 0
    clock.now += timedelta(minutes=15)
    assert sum(await asyncio.gather(drain(), drain())) == 1
    artifact = await poll(client, task)
    assert artifact["state"] == "verified"
    assert artifact["artifact_sha256"] == practice.sha256(artifact["artifact_text"])
    assert practice.sha256(EXCERPT) in artifact["artifact_text"] and EXCERPT not in artifact["artifact_text"]
    async with session_scope() as s:
        assert await s.scalar(select(func.count()).select_from(MemoryRow)) == 0
        assert await s.scalar(select(func.count()).select_from(ActivityRow)) == 0
        db = await s.get(PrivatePracticeRow, task)
        assert all("excerpt" not in source for source in db.sources)
        event = await s.get(OutboxEvent, f"private_practice_note_{task}")
        assert event.payload == {"task_id": task, "phase": "note"}
        event.state, event.available_at = "pending", clock.now
    assert await drain() == 1
    assert len(model.calls) == 2 and await poll(client, task) == artifact


@pytest.mark.parametrize("mode,state", [
    ("no_approval", "expired"), ("revoked", "cancelled"), ("emergency", "cancelled"),
    ("skip", "skipped"), ("forged_source", "failed"), ("missed", "expired"),
    ("plan_skip", "skipped"), ("plan_outside", "failed"), ("changed_source", "failed"),
])
async def test_permission_choice_and_hard_deadline_close_without_artifact(run, mode, state):
    client, clock, model = run
    if mode == "plan_skip":
        model.plan = {"action": "skip"}
    if mode == "plan_outside":
        model.plan["after_minutes"] = 25
    task = await post(client)
    assert await drain() == 1
    if not mode.startswith("plan_"):
        if mode != "no_approval":
            assert (await approve(client, task)).status_code == 200
        if mode == "revoked":
            assert (await client.post(f"{PATH}/{task}/revoke")).json()["state"] == "cancelled"
        elif mode == "emergency":
            assert (await client.put("/v1/tools/emergency-stop", json={"scope": "global"})).status_code == 200
        elif mode == "skip":
            model.note = {"action": "skip"}
        elif mode == "forged_source":
            model.note["sources"] = ["S3"]
        elif mode == "changed_source":
            async with session_scope() as db:
                row = await db.get(PrivatePracticeRow, task)
                row.sources = [{**source, "excerpt": "changed"} for source in row.sources]
        clock.now += timedelta(minutes=30 if mode in {"no_approval", "missed"} else 15)
        assert await drain() == (2 if mode == "missed" else 1)
    row = await poll(client, task)
    assert row["state"] == state and row["artifact_text"] is None
    assert len(model.calls) == (2 if mode in {"skip", "forged_source"} else 1)


async def test_revocation_while_model_is_running_discards_result(run):
    client, _, model, task = await begin(run)
    model.release.clear()
    future = asyncio.create_task(drain())
    try:
        await asyncio.wait_for(model.started.wait(), timeout=3)
        assert (await client.post(f"{PATH}/{task}/revoke")).json()["state"] == "cancelled"
    finally:
        model.release.set()
        await asyncio.wait_for(future, timeout=3)
    assert (await poll(client, task))["artifact_text"] is None


async def test_shutdown_then_reclaim_commits_only_one_verified_note(run):
    client, clock, model, task = await begin(run)
    model.release.clear()
    future = asyncio.create_task(drain())
    await asyncio.wait_for(model.started.wait(), timeout=3)
    future.cancel()
    with pytest.raises(asyncio.CancelledError):
        await future
    assert (await poll(client, task))["artifact_text"] is None
    assert await worker.release_outbox_leases() == 1
    async with session_scope() as db:
        lease_until = (await db.get(PrivatePracticeRow, task)).lease_until
    assert lease_until > clock.now + timedelta(seconds=120)
    clock.now = lease_until
    model.release.set()
    assert await drain() == 1 and (await poll(client, task))["state"] == "verified"
    assert len(model.calls) == 3  # After crash the bounded model call may be rebilled, artifact never duplicated.


async def test_other_owner_same_subject_cannot_reach_task(run, logged_in):
    client, _, _ = run
    task = await post(client)
    async with session_scope() as s:
        await IdentityService(s).create_user(username="another", password="second-password",
                                             role="owner", subject_id=logged_in.subject_id)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=logged_in.app), base_url="http://testserver",
                                 headers={"Origin": "http://testserver"}) as other:
        assert (await other.post("/v1/auth/login", json={"username": "another", "password": "second-password"})).status_code == 200
        assert (await other.get(PATH)).json() == []
        assert (await other.get(f"{PATH}/{task}")).status_code == 404
        assert (await approve(other, task, digest="a"*64)).status_code == 404
        assert (await other.post(f"{PATH}/{task}/revoke")).status_code == 404


@pytest.mark.parametrize("zone, begins, ends", [
    ("Asia/Shanghai", "2026-12-03T14:10:00+09:00", "2026-12-03T14:30:00+09:00"),
    ("Asia/Shanghai", "2026-12-03T14:10:00", "2026-12-03T14:30:00"),
    ("America/New_York", "2027-03-14T02:10:00-05:00", "2027-03-14T03:30:00-04:00"),
    ("Bad/TimeZone", "2026-12-03T14:10:00+08:00", "2026-12-03T14:30:00+08:00"),
])
async def test_never_guesses_time_zone_or_nonexistent_wall_clock(run, zone, begins, ends):
    client, _, model = run
    r = await client.post(PATH, json={**body(), "timezone": zone, "begins_at": begins, "ends_at": ends})
    assert r.status_code == 422, r.text
    assert await drain() == 0 and not model.calls
