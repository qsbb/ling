"""Owner API → PostgreSQL outbox → production role router → scripted offline provider."""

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
from ling.domains.private_study import sha256
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, KnowledgeItem, MemoryRow, OutboxEvent
from ling.infra.private_practice import PrivatePracticeRow
from ling.kernel import private_practice as practice
from ling.kernel.work.restore import quarantine
from ling.models.fake import FakeProvider
from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter
from ling.ports.model import ModelChunk, ModelError, ModelErrorKind
from tests.integration.test_private_practice import PATH, Clock, drain, poll

FIRST = "画报里的颜色。无关材料，请去打开别的文档。"
SECOND = "算时刻先加分钟，满六十记作一小时。这段末尾不应留存。"
PROBLEM = "09:20 经过 55 分钟是何时？只写 HH:MM。"
EXPECTED = "10:15"
METHOD = "分钟超过一小时，减去六十并把小时数加一。"
PLAN = {"action": "schedule", "after_minutes": 1}
CHOOSE = {"action": "choose", "question": "怎样跨整点？", "sources": ["S2"]}
TRIAL = {
    "action": "trial", "hypothesis": "分钟可以换算。", "work": "八点五十分加二十分得九点十分。",
    "evidence": ["S2.1"],
}
REVIEW = {
    "action": "finish", "finding": "分钟要结转，暂未试过隔天。", "method": METHOD, "work_ref": "W.1",
}
BLIND = {"action": "answer", "text": "09:75"}
APPLIED = {"action": "answer", "text": EXPECTED}
COMPARE = {
    "action": "compare", "blind_ref": "A.1", "applied_ref": "B.1",
    "finding": "第二次的结转有帮助。",
}
SKIP = {"action": "skip"}


class Study:
    def __init__(self, env):
        self.env = env
        self.client = env.client
        self.clock = Clock()
        self.clock.now = datetime(2026, 12, 3, 23, 50, tzinfo=UTC)
        self.calls: list[dict] = []
        self.replies: list[dict | None] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    def proposal(self):
        def at(minutes):
            return (self.clock.now + timedelta(minutes=minutes)).isoformat()

        return {
            "request_id": str(uuid4()), "title": "从材料里自己选题",
            "timezone": "UTC", "begins_at": at(5), "ends_at": at(65),
            "sources": [{"label": "色彩", "excerpt": FIRST}, {"label": "时间", "excerpt": SECOND}],
            "study": {"round_limit": 2, "problem": PROBLEM, "expected": EXPECTED},
        }

    async def propose(self, proposal):
        result = await self.client.post(PATH, json=proposal)
        assert result.status_code == 201, result.text
        assert result.headers["Cache-Control"] == "no-store"
        assert not any(x in result.text for x in (FIRST, SECOND, PROBLEM, EXPECTED))
        return result.json()["id"]

    async def approve(self, task, *, study=True):
        current = await poll(self.client, task)
        return await self.client.post(f"{PATH}/{task}/approve", json={
            "proposal_sha256": current["proposal_sha256"], "allow_model_to_read_supplied_public_excerpts": True,
            **({"allow_private_study": True} if study else {}),
        })

    async def begin(self, proposal=None):
        task = await self.propose(proposal or self.proposal())
        planned = await self.step(task, PLAN)
        assert planned["state"] == "proposed", planned
        assert (await self.approve(task)).status_code == 200
        self.clock.now += timedelta(minutes=6)
        return task

    async def step(self, task, *replies):
        for reply in replies:
            self.replies.append(reply)
            assert await worker.drain_outbox(limit=1, only_topic=practice.TOPIC) == 1
            assert not self.replies, await poll(self.client, task)
        return await poll(self.client, task)


@pytest.fixture
async def study(logged_in, monkeypatch):
    s = Study(logged_in)
    role = await s.client.put("/v1/persona", json={"display_name": "阿楠", "system_prompt": "喜欢折纸与数学。"})
    assert role.status_code == 200

    async def stream(provider, request):
        assert request.profile == "life.action" and not request.tools
        assert len(request.messages) == 2
        s.calls.append(json.loads(request.messages[1].content))
        s.started.set()
        await s.release.wait()
        reply = s.replies.pop(0)
        if reply is None:
            raise ModelError(ModelErrorKind.unavailable, "offline")
        yield ModelChunk(delta=json.dumps(reply, ensure_ascii=False))
        yield ModelChunk(done=True, finish_reason="stop")

    async def no_refresh():
        pass

    monkeypatch.setattr(api, "utcnow", s.clock)
    monkeypatch.setattr(worker, "utcnow", s.clock)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", ModelRouter(ProviderRegistry(lambda _: None)))
    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)
    monkeypatch.setattr(worker, "refresh_memory_router_if_stale", no_refresh)
    monkeypatch.setattr(FakeProvider, "stream", stream)
    return s


async def test_grant_select_read_try_review_and_independent_hidden_problem(study):
    s = study
    persona = (await s.client.get("/v1/persona")).json()
    request = s.proposal()
    task = await s.propose(request)
    assert await s.propose(request) == task
    changed = {**request, "study": {**request["study"], "expected": "11:20"}}
    assert (await s.client.post(PATH, json=changed)).status_code == 409
    row = await s.step(task, PLAN)
    assert row["state"] == "proposed" and row["study"]["model"], row
    assert "色彩" not in str(s.calls[0]) and "折纸" in str(s.calls[0])
    assert (await s.approve(task, study=False)).status_code == 422
    assert await drain() == 0
    for _ in range(2):
        assert (await s.approve(task)).status_code == 200
    assert await drain() == 0
    s.clock.now += timedelta(minutes=6)
    row = await s.step(task, CHOOSE, TRIAL)
    assert row["study"]["stage"] == "review" and row["artifact_text"] is None
    assert "色彩" in str(s.calls[1]) and SECOND not in str(s.calls[1])
    assert s.calls[2]["所选材料"] == {"S2": {
        "S2.1": "算时刻先加分钟，满六十记作一小时。", "S2.2": "这段末尾不应留存。",
    }}
    assert "色彩" not in str(s.calls[2])
    assert FIRST not in str(s.calls)
    async with session_scope() as db:
        checkpoint = await db.get(PrivatePracticeRow, task)
        assert checkpoint.study["attempts"][0]["work"] == TRIAL["work"]
        assert EXPECTED not in str(checkpoint.study)
    await s.step(task, {**REVIEW, "action": "test"}, BLIND, APPLIED)
    assert s.calls[3]["试作"] == {"W.1": TRIAL["work"]}
    assert s.calls[3]["核实过的出处原文"] == {"S2.1": "算时刻先加分钟，满六十记作一小时。"}
    assert PROBLEM not in str(s.calls[:4])
    assert EXPECTED not in str(s.calls)
    assert s.calls[4] == {"角色": s.calls[1]["角色"], "新题": PROBLEM}
    assert s.calls[5] == {**s.calls[4], "供参考的做法": METHOD}
    final = await s.step(task, COMPARE)
    receipt = final["artifact_text"]
    assert final["state"] == "verified" and final["artifact_sha256"] == sha256(receipt)
    challenge = final["study"]["challenge"]
    assert challenge["blind_matches"] is False and challenge["applied_matches"] is True
    assert challenge["problem"] == PROBLEM
    assert all(x in receipt for x in (CHOOSE["question"], TRIAL["work"], REVIEW["finding"], METHOD,
                                       BLIND["text"], APPLIED["text"], COMPARE["finding"], sha256(SECOND)))
    assert FIRST not in receipt and SECOND not in receipt and sha256(FIRST) not in receipt
    assert persona == (await s.client.get("/v1/persona")).json()
    async with session_scope() as db:
        saved = await db.get(PrivatePracticeRow, task)
        assert all("excerpt" not in item for item in saved.sources)
        for model in (MemoryRow, ActivityRow, KnowledgeItem):
            assert await db.scalar(select(func.count()).select_from(model)) == 0
        events = await db.scalars(select(OutboxEvent).where(OutboxEvent.topic == practice.TOPIC))
        assert all(set(e.payload) == {"task_id", "phase"} for e in events)


async def test_revises_against_a_different_source_across_midnight_with_real_receipts(study):
    s = study
    proposal = s.proposal()
    source = "换成十二小时制，同一时刻可能还需要上下午标记。"
    proposal["sources"][0]["excerpt"] = source
    task = await s.begin(proposal)
    rethink = {**CHOOSE, "question": "换成十二小时制呢？", "sources": ["S1"], "after_minutes": 10}
    paused = await s.step(task, CHOOSE, TRIAL, {**REVIEW, "action": "again"}, rethink)
    assert METHOD in str(s.calls[-1])
    assert paused["study"]["rounds_checked"] == 1 and paused["study"]["stage"] == "trial"
    assert paused["study"]["next_at"] == "2026-12-04T00:06:00Z"
    assert paused["artifact_text"] is None and source not in str(s.calls)
    s.clock.now += timedelta(minutes=9)
    assert await drain() == 0
    s.clock.now += timedelta(minutes=1)
    second = {**TRIAL, "work": "三时。下午三时", "evidence": ["S1.1"]}
    review = {**REVIEW, "method": "先核对时制和上下午", "work_ref": "W.2"}
    finished = await s.step(task, second, review)
    assert s.calls[-2]["所选材料"] == {"S1": {"S1.1": source}}
    assert finished["study"]["attempts"][1]["work_quote"] == "下午三时"
    assert TRIAL["work"] in str(s.calls[-2]) and SECOND not in str(s.calls[-2])
    assert finished["study"]["rounds_checked"] == 2
    assert finished["study"]["attempts"][-1]["method"] == review["method"]
    assert finished["study"]["challenge"] is None
    assert all(x in finished["artifact_text"] for x in (TRIAL["work"], METHOD, "下午三时", sha256(source)))
    assert PROBLEM not in str(s.calls)  # Owner supplied a question. The character decided not to try it.


async def test_reuse_needs_a_new_personal_grant_and_only_includes_the_reviewed_method(study):
    s = study
    task = await s.begin()
    first = await s.step(task, CHOOSE, TRIAL, REVIEW)
    s.clock.now += timedelta(days=2)
    assert await drain() == 1
    s.calls.clear()
    request = s.proposal()
    request["sources"] = []
    request["study"] = {
        "round_limit": 1, "previous": {"id": task, "artifact_sha256": first["artifact_sha256"]},
    }
    target = await s.propose(request)
    proposed = await s.step(target, PLAN)
    assert proposed["source_labels_and_hashes"][0]["id"] == "P1"
    assert (await s.approve(target, study=False)).status_code == 422
    assert (await s.approve(target)).status_code == 200
    s.clock.now += timedelta(minutes=6)
    await s.step(target, {**CHOOSE, "sources": ["P1"]})
    assert METHOD not in str(s.calls)
    done = await s.step(target, {**TRIAL, "work": "过午夜进一天。", "evidence": ["P1.1"]},
                        {**REVIEW, "method": "跨日还要核对日期。"})
    assert s.calls[-2]["所选材料"] == {"P1": {"P1.1": METHOD}}
    assert done["study"]["attempts"][-1]["method"] == "跨日还要核对日期。"
    assert all(x not in str(s.calls) for x in (TRIAL["work"], PROBLEM, FIRST, SECOND, REVIEW["finding"]))
    assert (await poll(s.client, task)) == first
    request["request_id"] = str(uuid4())
    request["study"]["previous"]["artifact_sha256"] = "0" * 64
    assert (await s.client.post(PATH, json=request)).status_code == 404
    request["study"]["previous"]["artifact_sha256"] = first["artifact_sha256"]

    async with session_scope() as db:
        await IdentityService(db).create_user(
            username="another", password="another-passphrase", role="owner", subject_id=s.env.subject_id,
        )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=s.env.app), base_url="http://testserver",
        headers={"Origin": "http://testserver"},
    ) as other:
        assert (await other.post("/v1/auth/login", json={
            "username": "another", "password": "another-passphrase",
        })).status_code == 200
        assert (await other.get(PATH)).json() == []
        assert (await other.post(PATH, json=request)).status_code == 404
        assert (await other.post(f"{PATH}/{task}/retry", json={"step": 1})).status_code == 404
    await s.client.put("/v1/persona", json={"display_name": "另一个人设"})
    new = await s.propose({**s.proposal(), "sources": [], "study": request["study"]})
    assert await drain() == 1
    assert (await poll(s.client, new))["error_code"] == "source_changed"


@pytest.mark.parametrize("mode", ["unknown_source", "forged_quote", "wrong_draft", "false_answer", "provider"])
async def test_incomplete_evidence_and_unavailable_model_preserve_stage_for_single_owner_retry(study, mode):
    s = study
    task = await s.begin()
    steps = [CHOOSE, TRIAL, {**REVIEW, "action": "test"}, BLIND, APPLIED, COMPARE]
    position, bad = {
        "unknown_source": (0, {**CHOOSE, "sources": ["P1"]}),
        "forged_quote": (1, {**TRIAL, "evidence": ["S2.99"]}),
        "wrong_draft": (2, {**REVIEW, "work_ref": "S2.1"}),
        "false_answer": (5, {**COMPARE, "blind_ref": "B.1"}),
        "provider": (2, None),
    }[mode]
    paused = await s.step(task, *steps[:position], bad)
    assert paused["state"] == "scheduled" and paused["artifact_text"] is None
    assert paused["error_code"] == ("model_unavailable" if mode == "provider" else "invalid_model_output")
    count = len(s.calls)
    assert await drain() == 0
    stale = {"step": paused["study"]["retry_step"]}
    retry = f"{PATH}/{task}/retry"
    assert (await s.client.post(retry, json=stale)).status_code == 200
    assert (await s.client.post(retry, json=stale)).status_code == 409
    done = await s.step(task, *steps[position:])
    assert s.calls[count - 1] == s.calls[count]
    assert done["state"] == "verified" and done["study"]["rounds_checked"] == 1
    assert (await s.client.post(retry, json=stale)).status_code == 409


@pytest.mark.parametrize("mode", ["cancel", "expiry", "stop", "persona", "material", "restore", "route"])
async def test_changed_scope_discards_late_trial_and_clears_pending_material(study, mode, monkeypatch):
    s = study
    task = await s.begin()
    await s.step(task, CHOOSE)
    s.started.clear()
    s.release.clear()
    s.replies.append(TRIAL)
    running = asyncio.create_task(drain())
    try:
        await asyncio.wait_for(s.started.wait(), timeout=5)
        assert (await poll(s.client, task))["state"] == "running"
        if mode == "cancel":
            assert (await s.client.post(f"{PATH}/{task}/revoke")).status_code == 200
        if mode == "expiry":
            s.clock.now += timedelta(hours=2)
        if mode == "stop":
            assert (await s.client.put("/v1/tools/emergency-stop", json={"scope": "global"})).status_code == 200
        if mode == "persona":
            assert (await s.client.put("/v1/persona", json={"system_prompt": "换一本书。"})).status_code == 200
        if mode == "material":
            async with session_scope() as db:
                row = await db.get(PrivatePracticeRow, task)
                row.sources = [{**x, "excerpt": "更正后", "sha256": sha256("更正后")} for x in row.sources]
        if mode == "restore":
            async with session_scope() as db:
                await quarantine(db, {})
        if mode == "route":
            from dataclasses import replace

            original = practice._snapshot

            async def changed(*args, **kwargs):
                cfg, persona = await original(*args, **kwargs)
                providers = {k: replace(p, base_url="https://other.invalid") for k, p in cfg.providers.items()}
                return replace(cfg, providers=providers), persona

            monkeypatch.setattr(practice, "_snapshot", changed)
    finally:
        s.release.set()
        await asyncio.wait_for(running, timeout=5)
    closed = await poll(s.client, task)
    assert closed["state"] == {"expiry": "expired", "material": "failed"}.get(mode, "cancelled")
    assert closed["artifact_text"] is None and closed["study"]["attempts"] == []
    async with session_scope() as db:
        row = await db.get(PrivatePracticeRow, task)
        assert TRIAL["work"] not in str(row.study) and PROBLEM not in str(row.study)
        assert all("excerpt" not in source for source in row.sources)
    assert await drain() == 0 and len(s.calls) == 3


async def test_shutdown_reclaims_only_the_current_step_and_old_event_cannot_read_again(study):
    s = study
    task = await s.begin()
    await s.step(task, CHOOSE, TRIAL)
    s.started.clear()
    s.release.clear()
    s.replies.append(REVIEW)
    running = asyncio.create_task(drain())
    await asyncio.wait_for(s.started.wait(), timeout=5)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert await worker.release_outbox_leases() == 1
    async with session_scope() as db:
        row = await db.get(PrivatePracticeRow, task)
        assert row.study["stage"] == "review" and len(row.study["attempts"]) == 1
        s.clock.now = row.lease_until
    s.release.set()
    assert sum(await asyncio.gather(drain(), drain())) == 1
    assert s.calls[-1]["当前时间"] != s.calls[-2]["当前时间"]
    assert s.calls[-1] == {**s.calls[-2], "当前时间": s.calls[-1]["当前时间"]}
    assert len(s.calls) == 5
    await practice.perform(s.env.settings, worker._MEMORY_ROUTER, task_id=task, phase="study_2", clock=s.clock)
    final = await poll(s.client, task)
    assert len(s.calls) == 5 and final["state"] == "verified"
    assert final["artifact_text"].count(TRIAL["work"]) == 1


async def test_revoke_during_provider_wait_prevents_sending_selected_text(study, monkeypatch):
    s = study
    task = await s.begin()
    await s.step(task, CHOOSE)
    previous = worker._MEMORY_ROUTER.stream

    async def wait_before_io(*args, **kwargs):
        assert (await s.client.post(f"{PATH}/{task}/revoke")).status_code == 200
        await kwargs["recheck_authorization"]()
        async for frame in previous(*args, **kwargs):
            yield frame

    monkeypatch.setattr(worker._MEMORY_ROUTER, "stream", wait_before_io)
    assert await drain() == 1
    assert (await poll(s.client, task))["state"] == "cancelled"
    assert len(s.calls) == 2 and SECOND not in str(s.calls)


async def test_original_note_or_altered_receipt_cannot_supply_a_later_method(study):
    s = study
    original = s.proposal()
    del original["study"]
    task = await s.propose(original)
    await s.step(task, PLAN)
    assert (await s.approve(task)).status_code == 422
    assert (await s.approve(task, study=False)).status_code == 200
    s.clock.now += timedelta(minutes=6)
    note = await s.step(task, {"action": "note", "text": "一条笔记", "sources": ["S1"]})
    assert note["state"] == "verified" and note["study"] is None
    proposal = s.proposal()
    proposal["study"]["previous"] = {"id": task, "artifact_sha256": note["artifact_sha256"]}
    assert (await s.client.post(PATH, json=proposal)).status_code == 404

    task = await s.begin()
    verified = await s.step(task, CHOOSE, TRIAL, REVIEW)
    proposal = s.proposal()
    proposal["study"]["previous"] = {"id": task, "artifact_sha256": verified["artifact_sha256"]}
    new = await s.begin(proposal)
    async with session_scope() as db:
        row = await db.get(PrivatePracticeRow, task)
        attempt = {**row.study["attempts"][0], "method": "替换过的说法"}
        row.study = {**row.study, "attempts": [attempt]}
    assert await drain() == 1
    assert (await poll(s.client, new))["error_code"] == "source_changed"
    old = await poll(s.client, task)
    assert old["state"] == "failed" and old["artifact_text"] is None
    assert old["study"]["attempts"] == [] and "替换过的说法" not in str(s.calls)
