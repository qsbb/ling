"""Association crosses one existing worker decision, not an extra timer or call."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from ling import worker
from ling.domains.activity.service import ActivityService
from ling.domains.agenda.timeline import plan_day_for
from ling.domains.memory.self_timeline import SelfTimelineService
from ling.infra.db import session_scope
from ling.infra.models import (
    BodyEpisode,
    IntentRow,
    Message,
    OutboxEvent,
    SessionPolicyRow,
    Subject,
    Window,
)
from ling.infra.security import new_id
from ling.kernel import independent_activity
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_life_timeline import TZ, _insert_plan
from tests.integration.test_solitude import _desk, _start
from tests.integration.test_solitude import route as route  # noqa: F401

pytestmark = pytest.mark.w0_web


@pytest.fixture
async def lifecycle(logged_in, route, monkeypatch):
    settings = replace(logged_in.settings, autonomous_life_enabled=True)
    route.now = datetime(2030, 1, 4, 6, tzinfo=UTC)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    plan = await _insert_plan(plan_day_for(route.now, TZ))

    async def decide(action, *, title="听见窗口的雨"):
        route.decision = action
        payload = await _start(logged_in, route.now, plan=plan, title=title)
        claim = await worker.claim_next_outbox_event(only_topic=independent_activity.CONSIDER)
        assert claim and claim.event_id == "offer_" + payload["source_activity_id"]
        assert await worker._run_claim(claim)
        async with session_scope() as db:
            assert (await db.get_one(OutboxEvent, claim.event_id)).state == "done"
        route.now += timedelta(hours=1)

    return decide


async def _line(env, now, *, text, seen, public=True):
    async with session_scope() as db:
        wid = new_id("win")
        mid = new_id("msg")
        (await db.get_one(Subject, env.subject_id)).trust_level = "owner"
        if not await db.get(SessionPolicyRow, env.subject_id):
            db.add(SessionPolicyRow(subject_id=env.subject_id, mode="continuous"))
        db.add(Window(id=wid, actor_id=env.settings.actor_id, persona_id=env.settings.persona_id,
                      subject_id=env.subject_id, visibility="public" if public else "subject_private", channel="web"))
        await db.flush()
        db.add(Message(id=mid, window_id=wid, role="user", sender_subject_id=env.subject_id,
                       text=text, attention_state="seen" if seen else "unseen",
                       seen_at=now if seen else None, created_at=now))
    return mid


@pytest.mark.parametrize("enabled", [False, True])
async def test_new_slot_uses_one_body_view_and_keeps_the_distinct_social_load(
    logged_in, lifecycle, route, monkeypatch, enabled,
):
    from ling.domains.presence.service import PresenceService

    settings = replace(worker.get_settings(), autonomous_life_enabled=enabled)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    async with session_scope() as db:
        state = await PresenceService(db, actor_id=settings.actor_id).settle(now=route.now)
        state.energy, state.satiety, state.social_load = 42, 36, 28
    await lifecycle({"action": "rest"})
    assert route.calls == ["life.action"]
    packet = json.loads(route.last_observation)
    body = packet["自己的模拟身体"]
    assert "energy" not in body and body["satiety"] == 36 and body["mode"] == "awake"
    assert "当前状态" not in packet
    if enabled:
        observed = [x for x in packet["这一刻的观察"] if x["kind"] == "模拟身体"]
        assert [(item["label"], item["value"]) for item in observed] == [("社交负担", 28)]


async def test_activity_context_reads_only_authorized_already_seen_material(logged_in, lifecycle, route):
    seen = "已经读过的、允许复看的公开原句话。"
    unread = "不许从未读正文猜想这条线索。"
    private = "已经看见但不得跨窗带走的对话。"
    mid = await _line(logged_in, route.now, text=seen, seen=True)
    unseen_id = await _line(logged_in, route.now, text=unread, seen=False)
    await _line(logged_in, route.now, text=private, seen=True, public=False)
    await lifecycle({"action": "rest"})
    assert route.calls == ["life.action"]
    assert seen in route.entries[-1] and unread not in route.entries[-1] and private not in route.entries[-1]
    assert mid not in route.entries[-1]
    async with session_scope() as db:
        (await db.get_one(Message, mid)).retracted_at = route.now
    await lifecycle({"action": "rest"})
    assert route.calls == ["life.action", "life.action"]
    assert seen not in route.entries[-1] and unread not in route.entries[-1]
    async with session_scope() as db:
        row = await db.get_one(Message, unseen_id)
        row.attention_state = "seen"
        row.seen_at = route.now
    await lifecycle({"action": "rest"})
    assert unread in route.entries[-1] and seen not in route.entries[-1] and private not in route.entries[-1]


async def test_real_result_deduped_and_simulated_schedule_not_evidence(logged_in, lifecycle, route):
    actor = logged_in.settings.actor_id
    at = route.now - timedelta(minutes=20)
    async with session_scope() as db:
        svc = ActivityService(db, actor_id=actor)
        for _ in range(2):
            activity = await svc.propose(kind="writing", origin="tool_receipt", visibility="actor_private")
            await svc.transition(activity.activity_id, "running", now=at)
            await svc.observe(activity.activity_id, receipt_ref="actor:confirmation-unique", at=at)
            await svc.transition(activity.activity_id, "completed", now=at, completion_evidence="只是一条真实确认")
            assert await SelfTimelineService(db, actor_id=actor).record_completed_activity(activity.activity_id)
        fake = await svc.propose(kind="reading", origin="simulated", visibility="actor_private")
        await svc.transition(fake.activity_id, "running", now=at)
        await svc.transition(fake.activity_id, "completed", now=at, completion_evidence="无法证实的时段")
        assert not await SelfTimelineService(db, actor_id=actor).record_completed_activity(fake.activity_id)
    await lifecycle({"action": "rest"})
    assert route.calls == ["life.action"]
    assert route.entries[-1].count("有独立回执的完成") == 1
    assert "无法证实的时段" not in route.entries[-1]


async def test_workshop_swap_updates_existing_call_and_blocks_unbound_text(logged_in, lifecycle, route):
    paths = _desk(logged_in)
    for path in paths[1:]:
        path.unlink()
    await lifecycle({"action": "act", "goal": "不可以把混合私有来源写成无来源任务"})
    assert "木桥那次" in route.entries[-1]
    async with session_scope() as db:
        assert await db.scalar(select(func.count(IntentRow.id))) == 0
    paths[0].write_text("只在第二次原地换源后出现的文字。", encoding="utf-8")
    await lifecycle({"action": "rest"})
    assert "木桥那次" not in route.entries[-1]
    assert "第二次原地换源" in route.entries[-1]
    assert route.calls == ["life.action", "life.action"]


async def test_private_association_still_allows_a_safe_local_choice(logged_in, lifecycle, route):
    import json

    paths = _desk(logged_in)
    for path in paths[1:]:
        path.unlink()
    packets = []

    async def model_process(config, **kwargs):
        if kwargs["messages"][0].content.startswith("仅模拟虚构世界"):
            data = json.loads(kwargs["messages"][-1].content)
            packets.append(data)
            yield ModelChunk(
                delta='{"subject":"self","recipient":"self","outcome":"done","portion":100}',
                done=True, finish_reason="stop",
            ), StreamOutcome()
        else:
            async for part in ordinary(config, **kwargs):
                yield part

    ordinary = route.stream
    route.stream = model_process
    await lifecycle({"action": "body", "kind": "drink"})
    assert "木桥那次" in route.entries[-1]
    assert len(packets) == 1 and packets[0]["尝试的动作"]["movement"] == "喝水"
    assert "木桥那次" not in str(packets[0])
    async with session_scope() as db:
        [episode] = list(await db.scalars(select(BodyEpisode)))
        assert episode.proposal["kind"] == "drink" and episode.result["portion"] == 100
        assert await db.scalar(select(func.count(IntentRow.id))) == 0
    # The same allowed verb does not smuggle mixed private free text into the second model or storage.
    await lifecycle({"action": "body", "kind": "drink", "movement": "木桥那次"})
    assert len(packets) == 1
    async with session_scope() as db:
        assert await db.scalar(select(func.count(BodyEpisode.id))) == 1
        assert await db.scalar(select(func.count(IntentRow.id))) == 0


async def test_pending_provider_checks_actual_work_version_before_transport(logged_in, lifecycle, route):
    paths = _desk(logged_in)
    for path in paths[1:]:
        path.unlink()
    sent = []

    async def queued(config, **kwargs):
        paths[0].unlink()
        await kwargs["recheck_authorization"]()
        sent.append(kwargs["messages"])
        async for item in ordinary(config, **kwargs):
            yield item

    ordinary = route.stream
    route.stream = queued
    await lifecycle({"action": "act", "goal": "不能从撤回资料建任务"})
    assert sent == []
    async with session_scope() as db:
        assert await db.scalar(select(func.count(IntentRow.id))) == 0


@pytest.mark.parametrize("finish", ["stop", "length"])
async def test_existing_step_after_real_read_can_stop_without_a_new_tool_or_timer(
    logged_in, lifecycle, route, finish,
):
    from ling.domains.desktop import local_workshop
    from ling.domains.intent.service import IntentService
    from ling.domains.presence.service import PresenceService
    from ling.infra.models import ActivityRow, DayPlanRow
    from ling.kernel import activity_continuity
    from tests.integration.test_life_observation_window import _offers

    labels = await _offers(logged_in, route.now, 6)
    _desk(logged_in)
    async with session_scope() as db:
        plan = await db.scalar(select(DayPlanRow.id))
    source = await _start(logged_in, route.now, plan=plan, title="安静地读自己的旧作")
    actor, root = logged_in.settings.actor_id, logged_in.settings.data_dir
    previous = local_workshop.perform(
        root, actor, "readback-contrast", 0,
        {"action": "save_work", "format": "md", "text": "确实在上一步读到的写作现场。"},
    )
    async with session_scope() as db:
        state = await PresenceService(db, actor_id=actor).settle(now=route.now)
        state.satiety = 53
        leaf = await db.get_one(ActivityRow, source["source_activity_id"])
        intent = await IntentService(db, actor_id=actor).propose(
            kind="act", source_kind="self", source_ref=f"segment:{leaf.schedule_segment_id}",
            goal="读一页然后自主决定下步", visibility="actor_private", not_before=route.now,
        )
        assert intent is not None
        activity = ActivityService(db, actor_id=actor)
        ident = (await activity.accept_intent(intent, now=route.now)).partition(":")[2]
        await activity.transition(ident, "running", now=route.now)
        observed = local_workshop.perform(root, actor, ident, 0, {"action": "open_work", "file": previous["file"]})
        await activity.observe(ident, receipt_ref="workshop:" + observed["sha256"], at=route.now)
        await activity.save_checkpoint(ident, {"goal": intent.goal, "step": 1, "observation": observed})
        (await db.get_one(OutboxEvent, f"step_{ident}_0")).state = "done"
        activity_continuity.enqueue(db, await db.get_one(ActivityRow, ident), route.now)
    route.decision = {"action": "stop"}
    original = route.stream

    async def choose(*args, **kwargs):
        assert not kwargs["allow_fallback"]
        async for chunk, outcome in original(*args, **kwargs):
            yield replace(chunk, finish_reason=finish), outcome

    route.stream = choose
    claim = await worker.claim_next_outbox_event(only_topic=independent_activity.STEP)
    assert claim and claim.event_id == f"step_{ident}_1"
    assert await worker._run_claim(claim)
    assert route.calls == ["life.action"]
    assert "确实在上一步读到" in route.entries[-1]
    assert all(text in route.entries[-1] for text in labels.values())
    assert "从未获准给她读的手记" not in route.entries[-1]
    # This follow-up does not include the initial slot's Body.view.
    packet = json.loads(route.last_observation)
    assert "自己的模拟身体" not in packet
    assert any(fact.get("label") == "饱腹度" and fact.get("value") == 53 for fact in packet["这一刻的观察"])
    assert all(fact.get("label") != "精力" for fact in packet["这一刻的观察"])
    assert "此刻已经观察到停止点" in route.entries[-1]
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, ident)
        assert row.completion_evidence is None
        retry = await db.get(OutboxEvent, f"step_{ident}_2")
        if finish == "stop":
            assert row.state == "cancelled" and row.checkpoint["outcome"] == "stopped"
            assert retry is None
        else:
            assert row.state == "paused" and row.checkpoint["outcome"] == "decision_unavailable"
            assert row.checkpoint["observation"] == observed and retry is not None


async def test_disabling_automatic_recall_keeps_current_authorized_facts(logged_in, lifecycle, route):
    from tests.integration.test_life_model_routing import publish

    _desk(logged_in)
    await _line(logged_in, route.now, text="旧公开原句不该进来。", seen=True)
    await publish(logged_in.client, {"memory": {"max_injected_memories": 0}})
    authored = await logged_in.client.put(
        "/v1/life/observations", json={"key": "phase2-live-weather", "text": "本轮合法的最新天气线索。"},
    )
    assert authored.status_code == 200
    await lifecycle({"action": "rest"})
    assert route.calls == ["life.action"]
    assert "本轮合法的最新天气线索" in route.entries[-1]
    assert "旧公开原句不该进来" not in route.entries[-1] and "木桥那次" not in route.entries[-1]
