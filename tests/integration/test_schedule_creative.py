"""Real timeline boundaries, an independent step and owner-only trial projections."""
from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import (
    ActivityRow,
    DayPlanRow,
    IntentRow,
    Message,
    ProactiveOpportunity,
    ScheduleSegmentRow,
    utcnow,
)
from ling.kernel import action_choice
from ling.kernel.continuity_sharing import _share_context_now, share_context, share_evidence
from ling.kernel.independent_activity import CONSIDER, STEP
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk, ToolCall
from tests.integration.test_activity_boundaries import _at, _seed_day
from tests.integration.test_chat_disclosure import _fields, _set, _setup
from tests.integration.test_independent_activity import _activity, _base, _candidates

pytestmark = pytest.mark.w0_web
PATH = "/v1/world/creative"
CHOICE = {"kind": "creative_sketch", "caption": "窗外的紫藤", "image_prompt": "private wisteria prompt"}


async def _work(env, patch, *, choice=None, change=None, rest=False):
    ids = await _seed_day()
    async with session_scope() as db:
        (await db.get(ScheduleSegmentRow, ids["work"])).title = "试试水彩"
    patch.setattr(worker, "utcnow", lambda: _at(600))
    patch.setattr(worker.reflection, "utcnow", lambda: _at(600))
    patch.setattr(worker, "get_settings", lambda: env.settings)
    patch.setattr(worker, "refresh_memory_router_if_stale", AsyncMock())
    calls = []

    async def stream(config, *, messages, **kwargs):
        ctx = json.loads(messages[-1].content)
        calls.append(ctx)
        if "刚开始的时段" in ctx:
            result = {"action": "rest"} if rest else {"action": "act", "goal": "记下窗边的颜色"}
        elif ctx["上一步真实结果"] is None:
            if change:
                async with session_scope() as db:
                    change(await db.get(ScheduleSegmentRow, ids["work"]))
            result = {"action": "creative_draft", **(choice or CHOICE)}
        else:
            result = {"action": "finish"}
        raw = json.dumps(result, ensure_ascii=False)
        yield ModelChunk(delta=raw), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=raw)

    patch.setattr(worker, "_MEMORY_ROUTER", SimpleNamespace(stream=stream))
    await worker.handle_life_tick({})
    await worker.handle_life_tick({})
    assert await worker.drain_outbox(only_topic=CONSIDER) == 1
    assert calls[0]["刚开始的时段"] == "试试水彩"
    assert not (await env.client.get(PATH)).json()["drafts"]
    await worker.handle_intent_tick({})
    assert await worker.drain_outbox(only_topic=STEP, limit=1) == (0 if rest else 1)
    return ids, calls


async def test_private_draft_matches_one_source_and_only_a_granted_caption_enters_trial(logged_in, monkeypatch):
    env = logged_in
    ids, calls = await _work(env, monkeypatch)
    assert "creative_draft" in calls[1]["工具"] and calls[1]["最初的计划"] == "试试水彩"
    assert not {"reach_out", "share_link"}.intersection(calls[1]["工具"])
    draft, = (await env.client.get(PATH)).json()["drafts"]
    assert draft["caption"] == CHOICE["caption"] and draft["generation_state"] == "none"
    origin = draft["origin"]
    assert origin["segment_id"] == ids["work"] and origin["title"] == "试试水彩"
    aid, rev = origin["activity_id"], origin["revision"]
    await worker.handle_activity_intent_step({"activity_id": aid, "step": 0})
    assert await worker.drain_outbox(only_topic=STEP, limit=1) == 1
    assert calls[2]["上一步真实结果"]["draft_id"] == draft["draft_id"]
    assert "creative_draft" not in calls[2]["工具"]
    share = PATH + "/" + draft["draft_id"] + "/share"
    preview = (await env.client.post(share, json={"channel": "onebot"})).json()["plan"]
    assert preview["simulated"] and not preview["delivered"]
    assert (await env.client.get(PATH)).json()["drafts"] == [draft]
    async with session_scope() as db:
        work = await db.get(ActivityRow, aid)
        assert work.state == "completed" and "未生图、未发送" in work.completion_evidence
        assert not await db.scalar(select(Message.id))
        assert not await db.scalar(select(ProactiveOpportunity.id))

    await _setup(env)
    ref = "creative_draft:" + draft["draft_id"]
    assert await _fields(env, "a", only=ref) == []
    preview_url = "/v1/disclosure/a/preview"
    check = (await env.client.get(preview_url, params={"source_ref": ref})).json()
    assert check["level"] == "none" and check["grant_revision"] == 0 and check["source_revision"] == rev
    assert "紫藤" in check["detail"] and "wisteria" not in str(check)
    assert await _fields(env, "a", only=ref) == []
    assert (await env.client.get("/v1/disclosure/g/preview", params={"source_ref": ref})).status_code == 409
    assert (await _set(env, "a", ref, rev, "detail")).status_code == 200
    assert await _fields(env, "b", only=ref) == []
    assert (await _set(env, "b", ref, rev, "summary")).status_code == 200
    summary = str(await _fields(env, "b", only=ref))
    assert "画作草稿" in summary and "紫藤" not in summary
    seen = []

    async def trial(config, *, messages, **kwargs):
        seen.append(str(messages))
        yield ModelChunk(delta="（沉默）"), None
        yield ModelChunk(done=True), None

    monkeypatch.setattr(env.app.state.router, "stream", trial)
    target = (await env.client.get("/v1/disclosure/model")).json()
    plan_ref = "schedule_segment:" + ids["work"]
    assert (await _set(env, "a", plan_ref, rev, "detail")).status_code == 200
    assert "水彩" in str(await _fields(env, "a", only=plan_ref))
    check = (await env.client.get(preview_url, params={"source_ref": ref})).json()
    assert check["level"] == "detail" and check["grant_revision"] == 1
    payload = {"approved_target": target, "message": "画了什么？",
               "selected_grant": {"source_ref": ref, "revision": 2}}
    assert (await env.client.post("/v1/disclosure/a/trial", json=payload)).status_code == 409
    assert not seen
    payload["selected_grant"]["revision"] = 1
    res = await env.client.post("/v1/disclosure/a/trial", json=payload)
    assert res.json() == {"reply": "（沉默）", "isolated": True}
    assert "紫藤" in seen[0] and "wisteria" not in seen[0] and "水彩" not in seen[0]
    plan_trial = {**payload, "selected_grant": {"source_ref": plan_ref, "revision": 1}}
    assert (await env.client.post("/v1/disclosure/a/trial", json=plan_trial)).status_code == 200
    assert "水彩" in seen[1] and "暂定" in seen[1] and "紫藤" not in seen[1]
    for omit in ({}, {"selected_grant": None}):
        legacy = {"approved_target": target, "message": "说说今天", **omit}
        assert (await env.client.post("/v1/disclosure/a/trial", json=legacy)).status_code == 200
        assert "紫藤" not in seen[-1] and "水彩" not in seen[-1]
    assert len(seen) == 4
    async with session_scope() as db:
        (await db.get(ScheduleSegmentRow, ids["work"])).status = "cancelled"
    assert await _fields(env, "a", only=ref) == []
    assert (await env.client.post("/v1/disclosure/a/trial", json=payload)).status_code == 409
    assert len(seen) == 4
    assert (await env.client.get(PATH)).json()["drafts"] == []
    assert (await env.client.post(share, json={"channel": "onebot"})).status_code == 404


@pytest.mark.parametrize("case", ["rest", "forged", "cancelled", "calendar", "photo"])
async def test_plan_alone_never_saves_or_delivers(logged_in, monkeypatch, case):
    choice = {**CHOICE, "kind": "photo_share"}
    if case == "forged":
        choice.update(window_id="other", target_channel="onebot")

    def change(row):
        if case == "cancelled":
            row.status = "superseded"
        if case == "calendar":
            row.source_event_ids = ["life_calendar"]

    _, calls = await _work(logged_in, monkeypatch, choice=choice, change=change, rest=case == "rest")
    drafts = (await logged_in.client.get(PATH)).json()["drafts"]
    if case == "photo":
        assert len(drafts) == 1 and drafts[0]["kind"] == "photo_share"
    else:
        assert not drafts
    if case != "rest":
        assert "creative_draft" in calls[1]["工具"]
    async with session_scope() as db:
        intent = await db.scalar(select(IntentRow.id).where(IntentRow.source_kind == "self"))
        assert bool(intent) == (case != "rest")
        assert not await db.scalar(select(ProactiveOpportunity.id))
        assert not await db.scalar(select(Message.id))
        if intent:
            activity = await db.scalar(select(ActivityRow).where(ActivityRow.intent_id == intent))
            assert ("creative_draft" in activity.checkpoint) == (case == "photo")


async def test_plan_grant_never_asserts_busy_or_completed_and_expires_on_replan(logged_in):
    env = logged_in
    await _setup(env)
    ids = await _seed_day()
    ref = "schedule_segment:" + ids["work"]
    async with session_scope() as db:
        rev = (await db.get(DayPlanRow, ids["plan"])).revision
    assert (await _set(env, "a", ref, rev, "busy")).status_code == 409
    assert (await _set(env, "a", ref, rev, "detail")).status_code == 200
    assert (await _set(env, "b", ref, rev, "summary")).status_code == 200
    detail = str(await _fields(env, "a", only=ref))
    assert "工作" in detail and "暂定" in detail and "执行情况未知" in detail
    summary = str(await _fields(env, "b", only=ref))
    assert "工作" not in summary and "暂定" in summary
    async with session_scope() as db:
        (await db.get(DayPlanRow, ids["plan"])).revision += 1
    assert await _fields(env, "a", only=ref) == []
    async with session_scope() as db:
        (await db.get(ScheduleSegmentRow, ids["work"])).source_event_ids = ["message:unrelated"]
    assert (await _set(env, "a", ref, rev + 1, "detail", 1)).status_code == 409


async def test_interest_cannot_reauthorize_a_private_or_replaced_slot(logged_in, monkeypatch):
    await _base(logged_in, monkeypatch)
    ids = await _seed_day()
    aid = await _activity(logged_in, place_id="qa-qingtong", state="completed", evidence_kind="simulated_outcome")
    borrowed = await _activity(logged_in, place_id="qa-qingtong", state="completed", evidence_kind="simulated_outcome")
    async with session_scope() as db:
        (await db.get(ActivityRow, borrowed)).source_event_ids = ["message:unrelated"]
        activity = await db.get(ActivityRow, aid)
        segment = await db.get(ScheduleSegmentRow, ids["work"])
        activity.schedule_segment_id = segment.id
        activity.source_event_ids = [f"schedule_segment:{segment.id}", f"plan:{segment.plan_id}"]
        activity.simulation_action = "打算到青桐街散步，看看水鸟"
        segment.title, segment.place_id = activity.simulation_action, activity.place_id
        segment.start_at, segment.end_at = activity.ended_at - timedelta(minutes=20), activity.ended_at
        activity.started_at = segment.start_at
        activity.simulation_observed_at = activity.ended_at - timedelta(minutes=5)
        segment.visibility = "actor_private"
    await worker.handle_proactive_collect({})
    assert not await _candidates()
    async with session_scope() as db:
        (await db.get(ScheduleSegmentRow, ids["work"])).visibility = "public"
    await worker.handle_proactive_collect({})
    assert not await _candidates()  # Old title-only observations cannot motivate a new contact.
    async with session_scope() as db:
        activity = await db.get(ActivityRow, aid)
        activity.source_event_ids = [*activity.source_event_ids, "schedule_choice:simulate"]
    await worker.handle_proactive_collect({})
    share, = await _candidates()
    async with session_scope() as db:
        item = await share_evidence(db, share, now=utcnow())
        assert item
        draft = await _share_context_now(db, share, item, persona=None, now=utcnow())
        chat = await share_context(db, window=item.window, subject_id=share.subject_id, text="聊聊青桐街吧。")
        for text in (str(draft.context), chat):
            assert "散步已结束" in text and "青桐街" in text
            assert "水鸟" not in text and "经过青桐街" not in text
        segment = await db.get_one(ScheduleSegmentRow, ids["work"])
        segment.title = "更改后的计划"
        await db.flush()
        assert not await share_evidence(db, share, now=utcnow())
        segment.title = item.activity.simulation_action
        segment.status = "cancelled"
        await db.flush()
        assert not await share_evidence(db, share, now=utcnow())


def test_native_draft_does_not_take_identifiers_or_destinations():
    offered = action_choice.definitions(["creative_draft"])

    def choose(**extra):
        return action_choice.resolve(ToolCall(provider_call_id="a", name="activity_creative_draft",
                                             arguments=json.dumps({**CHOICE, **extra})), offered)

    assert choose() == {"action": "creative_draft", **CHOICE}
    assert choose(draft_id="old") is None
    assert choose(target_channel="qqbot") is None
