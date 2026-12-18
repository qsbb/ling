"""Frozen decision code; one novel source across a real two-day worker trace."""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from ling import worker
from ling.domains.activity.service import ActivityService
from ling.domains.agenda.intents import CONFIRM_ENTRY_USER, IntentService
from ling.domains.agenda.timeline import intention_short_id
from ling.domains.memory.self_timeline import SelfTimelineService
from ling.infra.db import session_scope
from ling.infra.models import (
    DayPlanRow,
    OutboxEvent,
    ProactiveOpportunity,
    ScheduleSegmentRow,
    SelfExperienceRow,
)
from ling.kernel.context import estimate_tokens
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_life_schedule_worker import _outbox
from tests.integration.test_scheduled_contact import (
    ACTOR,
    EVENING,
    START,
    TOMORROW,
    _clock,
    _plan,
    _prepare,
    _sent,
)

pytestmark = pytest.mark.w0_web
LABEL = "微流量氙瓶余量"
FALSE_LABEL = "背包夹扣已锁好"
PRIVATE = "独有照明记录不对外"
RECEIPT = "在模拟夹具验证了蓝点校准结果"
OWNER = "/v1/life/observations"


def _window(start, end):
    return [start.isoformat(), end.isoformat()]


class Provider:
    """Choose using the facts in the *actual* final messages, never DB state."""

    def __init__(self, intention):
        self.requests = []
        self.intention = intention

    async def stream(self, _config, *, profile, messages, **kwargs):
        request = messages[-1].content
        marker = "输入快照（JSON）：\n" if "输入快照（JSON）：\n" in request else "输入：\n"
        if marker in request:
            data, _ = json.JSONDecoder().raw_decode(request.rsplit(marker, 1)[-1])
        else:
            data = json.loads(request) if request.startswith("{") else json.loads(request.rsplit("\n", 1)[-1])
        mode = data.get("mode")
        self.requests.append((mode, request, data))
        facts = data.get("facts", data.get("life", {}).get("facts", []))
        received = next((x for x in facts if x.get("label") == LABEL and type(x.get("value")) is int), None)
        keep = {"decision": "keep", "items": [], "reason": "保持原样"}
        if mode == "outline":
            if data["plan_day"] != TOMORROW.isoformat():
                parts = [x["text"] for x in facts if "text" in x and x["kind"].startswith("有证据")]
                decision = {"decision": "revise", "items": [{
                    "op": "reserve_time", "kind": "leisure", "title": "继续整理蓝点结果",
                    "based_on": [], "window": _window(START + timedelta(days=1), START + timedelta(days=1, hours=1)),
                }], "reason": "延续所见"} if any(RECEIPT in p for p in parts) else keep
            elif received and received["value"] == 0:
                alias = next(key for key, card in data["life"]["people"].items() if card.get("称呼") == "小雨")
                decision = {"decision": "revise", "items": [
                    {"op": "reserve_time", "kind": "errand", "title": "给观测做准备", "for": self.intention,
                     "based_on": [received["id"]], "window": _window(START, START + timedelta(minutes=35))},
                    {"op": "reserve_time", "kind": "leisure", "title": "整理手边书页", "based_on": [],
                     "window": _window(START + timedelta(hours=1), START + timedelta(hours=2, minutes=30))},
                    {"op": "consider_contact", "to": alias, "because": "想借一只瓶",
                     "reconsider_if": "补齐余量就不问", "based_on": [received["id"]],
                     "window": _window(START, START + timedelta(minutes=50))},
                ], "reason": "需安排独立准备"}
            else:
                decision = keep
        elif mode == "refine" and received and received["value"] == 0:
            base = START + timedelta(hours=1)
            decision = {"decision": "revise", "items": [{
                "op": "reserve_time", "kind": "leisure", "title": "先整理蓝点说明",
                "parent": data["target"], "window": _window(base, base + timedelta(minutes=15)),
                "based_on": [received["id"]],
            }], "reason": "保留粗块的余段"}
        elif mode == "contact":
            decision = {"decision": "later", "ref": data["target"],
                        "review_at": (START + timedelta(minutes=20)).isoformat(),
                        "based_on": [received["id"]] if received else [], "reason": "先查自己能否解决"}
        elif mode == "replan" and received and received["value"] == 3:
            contact = next(x["id"] for x in data["plan"] if x["kind"] == "contact")
            decision = {"decision": "revise", "items": [
                {"op": "release", "ref": contact, "based_on": [received["id"]]},
            ], "reason": "不再需要询问"}
        else:
            decision = keep
        raw = json.dumps(decision, ensure_ascii=False)
        yield ModelChunk(delta=raw), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=raw)


async def write(env, **body):
    result = await env.client.put(OWNER, json=body)
    assert result.status_code == 200, result.text
    return result.json()


async def test_authored_api_preserves_types_versions_and_does_not_export_content(logged_in):
    zero = await write(logged_in, label=LABEL, value=0, unit="只")
    off = await write(logged_in, label=FALSE_LABEL, value=False)
    missing = await write(logged_in, label="扫描还没做", status="missing")
    assert type(zero["value"]) is int and zero["value"] == 0 and off["value"] is False
    assert missing["status"] == "missing" and missing["value"] is None
    saved = await logged_in.client.get(OWNER)
    assert saved.status_code == 200 and len(saved.json()["items"]) == 3
    unchanged = await write(logged_in, key=zero["key"], expected_revision=1, label=LABEL, value=0, unit="只")
    assert unchanged["revision"] == 1
    revised = await write(logged_in, key=zero["key"], expected_revision=1, label=LABEL, value=3, unit="只")
    assert revised["revision"] == 2
    stale = await logged_in.client.delete(f"{OWNER}/{zero['key']}?expected_revision=1")
    assert stale.status_code == 409
    removed = await logged_in.client.delete(f"{OWNER}/{zero['key']}?expected_revision=2")
    assert removed.json() == {"forgotten": True}
    async with session_scope() as db:
        notices = (await db.scalars(select(OutboxEvent).where(OutboxEvent.topic == "schedule.observation-replan"))).all()
        assert len(notices) == 5 and all(row.payload == {"actor_id": ACTOR} for row in notices)


async def _exercise(logged_in, monkeypatch, cut=None):
    await _prepare(logged_in, monkeypatch)
    signal = await write(logged_in, label=LABEL, value=0, unit="只", explanation="少于一只考虑借用")
    await write(logged_in, label=FALSE_LABEL, value=False)
    await write(logged_in, text=PRIVATE)
    if cut == "reading":
        from ling.domains.agenda import observation_sources as agenda_observation
        registry = agenda_observation._registry

        def without_authored(db, settings):
            instance = registry(db, settings)
            instance._sources.pop("authored")
            return instance

        monkeypatch.setattr(agenda_observation, "_registry", without_authored)
    async with session_scope() as db:
        service = IntentService(db, actor_id=ACTOR)
        item = await service.create(
            kind="travel", title="去观察测试蓝点", target_start_day=TOMORROW + timedelta(days=2),
            target_end_day=TOMORROW + timedelta(days=2), state="planned", source_kind="user",
            source_ref="turn:fixture", visibility="actor_private", now=EVENING,
            prep_source_ref="note:verified-fixture", prep_due_day=TOMORROW,
        )
        await service.confirm(item.intention_id, entry=CONFIRM_ENTRY_USER, evidence_ref="turn:fixture-confirm", now=EVENING)
    model = Provider(intention_short_id(item.intention_id))
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await _plan()
    outline, = model.requests
    assert outline[0] == "outline" and FALSE_LABEL in outline[1] and PRIVATE in outline[1], "final outline source read"
    assert estimate_tokens(outline[1]) <= 2500
    async with session_scope() as db:
        plan = await db.scalar(select(DayPlanRow).where(DayPlanRow.plan_day == TOMORROW))
        prepared = await db.scalar(select(ScheduleSegmentRow).where(
            ScheduleSegmentRow.intention_id == item.intention_id, ScheduleSegmentRow.plan_id == plan.id,
        ))
        action = await db.scalar(select(ProactiveOpportunity))
        assert prepared and prepared.preparation_for_day == TOMORROW + timedelta(days=2)
        assert action and action.target_window_id == "b" and action.not_before == prepared.start_at
        assert not await db.scalar(select(func.count()).select_from(SelfExperienceRow))
        plan_id, action_id, prep_id = plan.id, action.id, prepared.id

    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    assert [r[0] for r in model.requests] == ["outline", "contact"]
    assert any(x.get("label") == LABEL and x.get("value") == 0 for x in model.requests[-1][2]["facts"])
    assert not await _sent()

    _clock(monkeypatch, START + timedelta(minutes=45))
    await worker.handle_life_schedule({})
    jobs = await _outbox("schedule.refine")
    eligible = [j for j in jobs if j.payload["parent_id"] != prep_id]
    assert len(eligible) == 1
    await worker.handle_schedule_refine(eligible[0].payload)
    assert [r[0] for r in model.requests] == ["outline", "contact", "refine"]
    assert estimate_tokens(model.requests[-1][1]) <= 1000
    assert any(x.get("label") == LABEL and x.get("value") == 0 for x in model.requests[-1][2]["life"]["facts"])
    async with session_scope() as db:
        children = (await db.scalars(select(ScheduleSegmentRow).where(
            ScheduleSegmentRow.parent_id == eligible[0].payload["parent_id"], ScheduleSegmentRow.status == "current",
        ).order_by(ScheduleSegmentRow.start_at))).all()
        assert [(r.title, int((r.end_at-r.start_at).total_seconds()/60)) for r in children] == [
            ("先整理蓝点说明", 15), ("整理手边书页", 75),
        ]
        # Local receipt fixture only: no transaction, external chat or real-world tool.
        local = ActivityService(db, actor_id=ACTOR)
        record = await local.propose(
            kind="writing", origin="tool_receipt", visibility="actor_private",
            source_event_ids=["synthetic_receipt:known-blue-dot"],
        )
        await local.transition(record.activity_id, "running", now=START)
        await local.transition(
            record.activity_id, "completed", completion_evidence=RECEIPT, now=START + timedelta(minutes=30),
        )
        evidence = await SelfTimelineService(db, actor_id=ACTOR).record_completed_activity(record.activity_id)
        assert evidence and RECEIPT in evidence.summary

    _clock(monkeypatch, START + timedelta(minutes=46))
    updated = await write(logged_in, key=signal["key"], expected_revision=1, label=LABEL, value=3, unit="只")
    assert updated["revision"] == 2
    if cut == "handling":
        monkeypatch.setattr(
            "ling.domains.agenda.state_replan.replan_on_observation_change", AsyncMock(return_value="unchanged"),
        )
    await worker.handle_schedule_observation_replan({"actor_id": ACTOR})
    async with session_scope() as db:
        changed = await db.get(DayPlanRow, plan_id)
        cancelled = await db.get(ProactiveOpportunity, action_id)
        assert changed.revision == 3 and cancelled.state == "rejected" and cancelled.delivery_operation_id is None, (
            "observation consequence not committed"
        )

    if cut == "carryover":
        monkeypatch.setattr(SelfTimelineService, "library_records", AsyncMock(return_value=[]))
    assert [r[0] for r in model.requests] == ["outline", "contact", "refine", "replan"]
    assert any(x.get("label") == LABEL and x.get("value") == 3 for x in model.requests[-1][2]["facts"])
    next_day = TOMORROW + timedelta(days=1)
    _clock(monkeypatch, EVENING + timedelta(days=1))
    await worker.handle_life_schedule({})
    next_job, = [j for j in await _outbox("schedule.outline") if j.payload["plan_day"] == next_day.isoformat()]
    await worker.handle_schedule_outline(next_job.payload)
    mode, prompt, observed = model.requests[-1]
    assert mode == "outline" and observed["plan_day"] == next_day.isoformat()
    assert any(RECEIPT in dict_fact.get("text", "") for dict_fact in observed["life"]["facts"]), "next-day actual evidence"
    assert "给观测做准备" not in prompt and not await _sent()
    async with session_scope() as db:
        day = await db.scalar(select(DayPlanRow).where(DayPlanRow.plan_day == next_day))
        continuation = await db.scalar(select(ScheduleSegmentRow).where(
            ScheduleSegmentRow.plan_id == day.id, ScheduleSegmentRow.title == "继续整理蓝点结果",
        ))
        assert continuation and (await db.get(ProactiveOpportunity, action_id)).state == "rejected"



async def test_actual_four_model_calls_and_evidence_reach_next_day(logged_in, monkeypatch):
    await _exercise(logged_in, monkeypatch)


@pytest.mark.parametrize(("cut", "broken_at"), [
    ("reading", "final outline source read"),
    ("handling", "observation consequence not committed"),
    ("carryover", "next-day actual evidence"),
])
async def test_same_cross_day_assertions_fail_with_one_connection_cut(logged_in, monkeypatch, cut, broken_at):
    with pytest.raises(AssertionError, match=broken_at):
        await _exercise(logged_in, monkeypatch, cut)


async def test_forgotten_source_cannot_reenter_from_history_or_an_uncited_derivative(logged_in, monkeypatch):
    from ling.domains.agenda.state_replan import _targets
    from ling.domains.agenda.timeline import boundary_view, load_coarse_segments

    model = await _prepare(logged_in, monkeypatch)
    old = "只在被遗忘的观察中有这句话"
    secret = await write(logged_in, key="hiddenonce", text=old)

    def scenario(data, people):
        assert any(f.get("text") == old for f in data["life"]["facts"])
        person = next(alias for alias, card in people.items() if card.get("称呼") == "小雨")
        intent = next(i["id"] for i in data["future_intents"]["items"] if i["title"] == "去看候鸟")
        end = START + timedelta(minutes=40)
        return {
            "decision": "revise", "reason": "保留准备",
            "items": [
                {"op": "reserve_time", "title": old, "kind": "leisure", "window": _window(START, end), "based_on": []},
                {"op": "consider_contact", "to": person, "window": _window(START, end), "because": old,
                 "reconsider_if": "手头有就放下", "based_on": []},
            ],
            "intention_proposals": [{
                "theme": old, "target_start_day": (TOMORROW + timedelta(days=1)).isoformat(),
                "target_end_day": (TOMORROW + timedelta(days=1)).isoformat(), "source_ref": intent,
            }],
        }

    model.schedule = scenario
    await _plan()
    async with session_scope() as db:
        plan = await db.scalar(select(DayPlanRow).where(DayPlanRow.plan_day == TOMORROW))
        action = await db.scalar(select(ProactiveOpportunity))
        before = await IntentService(db, actor_id=ACTOR).list_active(now=START)
        assert any(i.title == old for i in before) and old in action.reason
        data = await _targets(db, ACTOR, plan.id, START - timedelta(minutes=10), plan.window_end_at)
        assert sum(old in item.title for item in data.values()) == 2
        assert (await boundary_view(db, actor_id=ACTOR, now=START, plan_day=TOMORROW)).active_leaf.title == old
        plan_id, action_id, intent_id, end = plan.id, action.id, next(i.intention_id for i in before if i.title == old), plan.window_end_at

    forgotten = await logged_in.client.delete(f"{OWNER}/{secret['key']}?expected_revision=1")
    assert forgotten.status_code == 200
    await write(logged_in, key=secret["key"], text="同键新观察，不是旧来源")
    async with session_scope() as db:
        view = await boundary_view(db, actor_id=ACTOR, now=START, plan_day=TOMORROW)
        assert view.active_leaf is None and any(not s.source_current for s in view.covering)
        assert not await load_coarse_segments(db, plan_id=plan_id, now=START)
        items = await _targets(db, ACTOR, plan_id, START - timedelta(minutes=10), end)
        assert all(old not in v.title for v in items.values())
        assert len([v for v in items.values() if not v.source_current]) == 2
        service = IntentService(db, actor_id=ACTOR)
        assert old not in (await service.get(intent_id)).title
        assert intent_id not in {i.intention_id for i in await service.list_active(now=START)}

    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    async with session_scope() as db:
        row = await db.get(ProactiveOpportunity, action_id)
        assert row.state == "rejected" and row.delivery_operation_id is None
    assert not model.drafts and not await _sent()
