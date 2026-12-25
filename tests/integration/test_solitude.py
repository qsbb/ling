"""Exercise the independent activity entry, not just the reflection parser."""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.activity.service import ActivityService
from ling.domains.agenda.timeline import plan_day_for, plan_day_window
from ling.domains.desktop import local_workshop
from ling.infra.db import session_scope
from ling.infra.models import (
    DayPlanRow,
    IdempotencyKey,
    IntentRow,
    Message,
    OutboxEvent,
    RelationshipEvent,
    ScheduleSegmentRow,
)
from ling.infra.solitude import SolitudeReflection
from ling.kernel import independent_activity, solitude
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_life_model_routing import publish, target
from tests.integration.test_life_timeline import (
    DAY,
    NEXT_DAY,
    TZ,
    _at,
    _insert_plan,
    _insert_segment,
)

pytestmark = pytest.mark.w0_web
START = datetime(2026, 12, 1, 6, tzinfo=UTC)
QUERY = "早先写木桥时我也总是删掉结尾吗？"
THOUGHT = "走动时我更容易想出结尾。"


async def _start(env, now, *, plan=None, refs=(), title="读自己的练习"):
    day = plan_day_for(now, TZ)
    start, end = plan_day_window(day, TZ)
    pid = plan or await _insert_plan(day)
    sid = await _insert_segment(
        pid, start_at=max(start, now - timedelta(minutes=1)),
        end_at=min(end, now + timedelta(minutes=10)),
        title=title, refs=refs,
    )
    async with session_scope() as db:
        started = await ActivityService(db, actor_id=env.settings.actor_id).start_for_segment(
            segment_id=sid, kind="work", now=now, source_event_ids=[f"schedule_segment:{sid}", f"plan:{pid}"],
        )
        aid = started.activity.activity_id
        await independent_activity.offer(db, actor=env.settings.actor_id, activity_id=aid, now=now)
        await db.flush()
        return (await db.get_one(OutboxEvent, f"offer_{aid}")).payload


async def test_activity_slots_belong_to_each_side_of_local_midnight(logged_in):
    midnight = _at(NEXT_DAY, 0)
    before = midnight - timedelta(seconds=1)
    assert before.date() == midnight.date()
    await _start(logged_in, before)
    await _start(logged_in, midnight)
    async with session_scope() as db:
        slots = (await db.execute(
            select(DayPlanRow.plan_day, ScheduleSegmentRow.start_at, ScheduleSegmentRow.end_at)
            .join(ScheduleSegmentRow, ScheduleSegmentRow.plan_id == DayPlanRow.id)
            .where(DayPlanRow.actor_id == logged_in.settings.actor_id)
            .order_by(DayPlanRow.plan_day)
        )).all()
    assert slots == [
        (DAY, before - timedelta(minutes=1), midnight),
        (NEXT_DAY, midnight, midnight + timedelta(minutes=10)),
    ]


class Route:
    def __init__(self):
        self.calls = []
        self.entries = []
        self.last_observation = ""
        self.decision = {"action": "reflect", "question": "最近写作为什么不想坐下？"}
        self.answers = []
        self.before_reply = None

    async def stream(self, config, *, profile, messages, **kwargs):
        self.calls.append(profile)
        self.entries.append("".join(m.content for m in messages))
        self.last_observation = messages[-1].content
        if profile == "life.action":
            answer = self.decision
        else:
            assert profile == "reflection" and not kwargs.get("tools")
            assert not kwargs.get("allow_fallback")
            answer = self.answers.pop(0)
            if self.before_reply:
                await self.before_reply(self.calls.count("reflection"))
        yield ModelChunk(delta=json.dumps(answer, ensure_ascii=False), done=True, finish_reason="stop"), StreamOutcome()


@pytest.fixture
async def route(logged_in, monkeypatch):
    await publish(logged_in.client, {"profiles": [{"profile": "memory.extract", **target("memorize")}]})
    router = Route()
    router.now = START
    monkeypatch.setattr(worker, "utcnow", lambda: router.now)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)
    return router


def _desk(env):
    settings = env.settings
    root = settings.data_dir / "actor-workspaces" / settings.actor_id
    root.mkdir(parents=True)
    paths = []
    for step, body in enumerate(("木桥那次，我把最后一段留了下来。", "先写开头", "雨后散步", "又删掉了结尾")):
        work = local_workshop.perform(settings.data_dir, settings.actor_id, "writing", step,
                                      {"action": "save_work", "format": "md", "text": body})
        path = root / work["file"]
        os.utime(path, (step + 1, step + 1))
        paths.append(path)
    return paths


async def _history():
    async with session_scope() as db:
        return list(await db.scalars(select(SolitudeReflection).order_by(SolitudeReflection.created_at)))


async def test_unprompted_choice_old_work_lookup_and_next_day_without_any_relationship(
    logged_in, route, caplog,
):
    paths = _desk(logged_in)
    route.answers.extend([{"outcome": "lookup", "query": QUERY}, {"reflection": THOUGHT}])
    payload = await _start(logged_in, route.now)
    await asyncio.gather(*(worker.handle_activity_intent_consider(payload) for _ in range(2)))
    prompts = [p for role, p in zip(route.calls, route.entries, strict=True) if role == "reflection"]
    first, second = prompts
    assert "又删掉了结尾" in first and "木桥那次" not in first and "为什么不想坐下" in first
    assert "木桥那次" in second and QUERY in second and QUERY not in caplog.text
    [saved] = await _history()
    assert saved.text == THOUGHT and saved.kind == "reflection"
    assert "work:" + paths[0].name in saved.sources and "work:" + paths[-1].name in saved.sources
    assert QUERY not in str(saved.sources)
    async with session_scope() as db:
        for table in (Message, RelationshipEvent, IntentRow):
            assert not await db.scalar(select(table).limit(1))
        assert await db.scalar(select(IdempotencyKey.result_ref).where(IdempotencyKey.scope == solitude.TRIGGER)) == "reflection"
    route.now += timedelta(days=1)
    route.answers.append({"outcome": "question", "text": "我为什么喜欢边走边想？"})
    await worker.handle_activity_intent_consider(await _start(logged_in, route.now))
    assert route.calls[-2:] == ["life.action", "reflection"]
    assert THOUGHT in route.entries[-2] and "木桥那次" not in route.entries[-2]
    assert THOUGHT in route.entries[-1] and "又删掉了结尾" in route.entries[-1]
    old, new = await _history()
    assert new.kind == "question" and new.parent_id == old.activity_id
    assert set(old.sources) <= set(new.sources)
    # The later question inherited a dependency even though it didn't quote it.
    paths[0].unlink()
    route.now += timedelta(days=1)
    route.decision = {"action": "rest"}
    await worker.handle_activity_intent_consider(await _start(logged_in, route.now))
    assert route.calls[-1] == "life.action"
    assert new.text not in route.entries[-1] and THOUGHT not in route.entries[-1]
    assert (await _history())[-1].text is None


@pytest.mark.parametrize("change", ["first", "second", "binding"])
async def test_stale_work_or_binding_rejects_lookup_or_publication(logged_in, route, change):
    paths = _desk(logged_in)
    route.answers.extend([{"outcome": "lookup", "query": QUERY}, {"reflection": THOUGHT}])

    async def revoke(call):
        if change == "first" and call == 1:
            paths[-1].unlink()
        if change == "second" and call == 2:
            paths[0].write_text("已更换作品")
        if change == "binding" and call == 2:
            await publish(logged_in.client, {"profiles": [{"profile": "reflection", "enabled": False}]})

    route.before_reply = revoke
    await worker.handle_activity_intent_consider(await _start(logged_in, route.now))
    assert route.calls.count("reflection") == (1 if change == "first" else 2)
    assert not await _history()


@pytest.mark.parametrize("answer", [
    {"action": "reach_out", "reflection": THOUGHT},
    {"outcome": "pass"},
    {"outcome": "keep"},
    {"outcome": "lookup", "query": "以后再查"},
])
async def test_self_review_cannot_send_or_block_a_later_activity(logged_in, route, answer):
    plan = await _insert_plan(plan_day_for(route.now, TZ))
    route.answers.extend([answer, answer] if answer.get("outcome") == "lookup" else [answer])
    payload = await _start(logged_in, route.now, plan=plan)
    await worker.handle_activity_intent_consider(payload)
    assert "reflect" in route.entries[0] and "reread" in route.entries[0]
    initial = route.calls.count("reflection")
    assert initial == (2 if answer.get("outcome") == "lookup" else 1)
    await worker.handle_activity_intent_consider(payload)
    assert route.calls.count("reflection") == initial
    route.now += timedelta(hours=1)
    route.answers.append({"outcome": "pass"})
    await worker.handle_activity_intent_consider(await _start(logged_in, route.now, plan=plan))
    assert route.calls[-2:] == ["life.action", "reflection"]
    assert "reread" in route.entries[-2] and "reflect" in route.entries[-2]
    assert route.calls.count("reflection") == initial + 1
    assert not await _history()
    async with session_scope() as db:
        assert not await db.scalar(select(Message.id))
        assert not await db.scalar(select(IntentRow.id))


async def test_disabled_reflection_never_shown_or_started(logged_in, route):
    await publish(logged_in.client, {"profiles": [{"profile": "reflection", "enabled": False}]})
    await worker.handle_activity_intent_consider(await _start(logged_in, route.now))
    assert route.calls == ["life.action"]
    assert "reread" not in route.entries[0] and "reflect" not in route.entries[0]
    assert not await _history()


async def test_change_of_lease_prevents_late_write(logged_in, route):
    payload = await _start(logged_in, route.now)
    event_id = "offer_" + payload["source_activity_id"]
    route.answers.append({"reflection": THOUGHT})
    async with session_scope() as db:
        job = await db.get_one(OutboxEvent, event_id)
        job.state = "in_flight"
        job.processed_by = "busy-worker"
        job.available_at = datetime.now(UTC) + timedelta(minutes=5)

    async def renew(_):
        async with session_scope() as db:
            # Even the same worker id can be holding a *different* claim.
            event = await db.get_one(OutboxEvent, event_id)
            event.available_at += timedelta(minutes=2)

    route.before_reply = renew
    await worker.handle_activity_intent_consider(payload)
    assert route.calls == ["life.action", "reflection"]
    assert not await _history()


async def test_disabling_then_reenabling_does_not_reopen_a_queued_choice(logged_in, route):
    old = await _start(logged_in, route.now)
    for enabled in [False, True]:
        await publish(logged_in.client, {
            "profiles": [{"profile": "reflection", "mode": "slot", "enabled": enabled}],
        })
    await worker.handle_activity_intent_consider(old)
    assert route.calls == ["life.action"] and "reflect" not in route.entries[0]
    route.now += timedelta(days=1)
    route.answers.append({"reflection": THOUGHT})
    await worker.handle_activity_intent_consider(await _start(logged_in, route.now))
    assert route.calls[-1] == "reflection" and (await _history())[0].text == THOUGHT


async def test_own_choice_can_use_the_note_or_ignore_it_without_any_desk(logged_in, route):
    plan = await _insert_plan(plan_day_for(route.now, TZ))
    route.answers.append({"reflection": THOUGHT})
    await worker.handle_activity_intent_consider(await _start(logged_in, route.now, plan=plan))
    [saved] = await _history()
    assert saved.text == THOUGHT

    async def choose(config, *, profile, messages, **kwargs):
        assert profile == "life.action"
        prompt = "".join(item.content for item in messages)
        assert "reflect" in prompt and THOUGHT in prompt
        assert not kwargs.get("allow_fallback")
        output = {"action": "rest"} if "下雨" in prompt else {"action": "act", "goal": "去散散步"}
        yield ModelChunk(delta=json.dumps(output), done=True, finish_reason="stop"), StreamOutcome()

    route.stream = choose
    for title, expected in [("窗外下雨", []), ("窗外放晴", ["去散散步"])]:
        route.now += timedelta(hours=1)
        payload = await _start(logged_in, route.now, plan=plan, title=title)
        await worker.handle_activity_intent_consider(payload)
        async with session_scope() as db:
            assert list(await db.scalars(select(IntentRow.goal))) == expected


async def test_legacy_reread_can_revisit_a_revised_view_on_another_day(logged_in, route, monkeypatch):
    from ling.domains.agenda.timeline import resolve_plan_timezone
    from ling.models.quota import local_day
    from tests.integration.test_economical_reflection import Router
    from tests.integration.test_relationship_reflection import _packet

    # An upgrade in the middle of the day must not let the old claim suppress new activities.
    async with session_scope() as db:
        timezone, _ = await resolve_plan_timezone(db)
        db.add(IdempotencyKey(
            id="idem_legacy_reread", scope="relationship.reread.day",
            key=f"{logged_in.settings.actor_id}:{local_day(route.now, timezone)}", result_ref="started",
        ))
    session = await logged_in.client.post("/v1/sessions", json={"title": "讨论稿件"})
    packet = await _packet(logged_in, session.json()["session_id"], "这个结尾我想自己写完")
    extractor = Router()
    extractor.answer = '[{"relationship":"我想先听她的想法"}]'
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", extractor)
    await worker.handle_memory_extract(packet)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", route)
    route.decision = {"action": "reread"}
    route.answers.extend([{"reflection": "上次我忍住了没抢话"}, {"outcome": "pass"}, {"outcome": "keep"}])
    plan = await _insert_plan(plan_day_for(route.now, TZ))
    await worker.handle_activity_intent_consider(await _start(logged_in, route.now, plan=plan))
    route.now += timedelta(hours=1)
    route.decision = {"action": "reflect"}
    await worker.handle_activity_intent_consider(await _start(logged_in, route.now, plan=plan))
    route.now += timedelta(days=1)
    route.decision = {"action": "reread"}
    await worker.handle_activity_intent_consider(await _start(logged_in, route.now))
    assert route.calls == ["life.action", "reflection"] * 3
    for index, prompt in enumerate(route.entries):
        assert ("想自己写完" in prompt) == (index in {1, 5})
    assert "忍住了没抢话" in route.entries[-1]
    assert "reread" in route.entries[2] and "reflect" in route.entries[2]
    async with session_scope() as db:
        assert (await db.get_one(IdempotencyKey, "idem_legacy_reread")).result_ref == "started"
        keys = list(await db.scalars(select(IdempotencyKey.key).where(IdempotencyKey.scope == solitude.TRIGGER)))
        assert len(set(keys)) == 3
    assert not await _history()


@pytest.mark.parametrize("reference", ["e2", "e404"])
async def test_explicit_revision_only_accepts_originals_in_this_context(logged_in, route, reference):
    _desk(logged_in)
    route.answers.append({"reflection": THOUGHT})
    await worker.handle_activity_intent_consider(await _start(logged_in, route.now))
    route.now += timedelta(days=1)
    route.answers.append({"outcome": "revise", "changes": [{
        "target": "self", "replace": ["n1"], "with": [{"text": "主要是开头。"}, {"text": "也有例外。"}],
        "based_on": [reference],
    }]})
    await worker.handle_activity_intent_consider(await _start(logged_in, route.now))
    assert THOUGHT in route.entries[-1] and "旧话 n1" in route.entries[-1]
    history = await _history()
    assert history[0].text == THOUGHT
    if reference == "e2":
        assert history[1].text == "主要是开头。\n也有例外。"
        assert history[1].parent_id == history[0].activity_id
    else:
        assert len(history) == 1


async def test_clear_during_a_later_reflection_rejects_its_reply(logged_in, route):
    from ling.domains.understanding import solitude as notes
    from ling.settings.window_policy import lock_dialogue_config

    route.answers.append({"reflection": THOUGHT})
    await worker.handle_activity_intent_consider(await _start(logged_in, route.now))
    [old] = await _history()

    async def clear(_):
        async with session_scope() as db:
            await lock_dialogue_config(db)
            assert await notes.clear(
                db, actor=old.actor_id, persona_id=old.persona_id, expected_activity_id=old.activity_id,
            )

    route.now += timedelta(days=1)
    route.before_reply = clear
    route.answers.append({"reflection": "我还想再散一次步。"})
    await worker.handle_activity_intent_consider(await _start(logged_in, route.now))
    assert THOUGHT in route.entries[-1]
    [cleared] = await _history()
    assert cleared.text is None and not cleared.sources


async def test_expired_claim_cannot_borrow_a_replacement_lease(logged_in, route):
    from ling.kernel.reflection import Lease, active_lease

    payload = await _start(logged_in, route.now)
    event_id = "offer_" + payload["source_activity_id"]
    expiry = datetime.now(UTC) + timedelta(minutes=5)
    async with session_scope() as db:
        event = await db.get_one(OutboxEvent, event_id)
        event.state = "in_flight"
        event.processed_by = "current-worker"
        event.available_at = expiry
    route.answers.append({"reflection": THOUGHT})
    for owner in ["old-worker", "current-worker"]:
        token = active_lease.set(Lease(event_id, owner, expiry))
        try:
            await worker.handle_activity_intent_consider(payload)
        finally:
            active_lease.reset(token)
        if owner == "old-worker":
            assert "reflection" not in route.calls and not await _history()
    assert route.calls.count("reflection") == 1 and (await _history())[0].text == THOUGHT


async def test_a_legacy_offer_without_a_reflection_epoch_only_runs_the_life_choice(logged_in, route):
    payload = await _start(logged_in, route.now)
    del payload["reflection_generation"]
    await worker.handle_activity_intent_consider(payload)
    assert route.calls == ["life.action"] and "reflect" not in route.entries[0]
    assert not await _history()


async def test_wall_clock_offer_passes_through_real_activity_claim_and_settlement(logged_in, route):
    route.now = datetime.now(UTC)
    route.answers = [{"reflection": THOUGHT}]
    payload = await _start(logged_in, route.now)
    claim = await worker.claim_next_outbox_event(only_topic=independent_activity.CONSIDER)
    assert claim and claim.event_id == "offer_" + payload["source_activity_id"]
    assert await worker._run_claim(claim)
    assert route.calls == ["life.action", "reflection"]
    assert (await _history())[0].text == THOUGHT
    async with session_scope() as db:
        assert (await db.get_one(OutboxEvent, claim.event_id)).state == "done"
    assert await worker.claim_next_outbox_event(only_topic=independent_activity.CONSIDER) is None
