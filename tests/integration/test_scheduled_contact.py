"""Exercise the real scheduler, bound private drafting and delivery in PostgreSQL."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.agenda import timeline
from ling.domains.agenda.intents import IntentService
from ling.domains.consent.service import ConsentService
from ling.domains.conversation.service import ConversationService
from ling.domains.goals.service import GoalsService
from ling.domains.persona.living_state import LIVING_STATE_FILENAME, LivingStateStore
from ling.domains.proactive import binding, draft, service
from ling.infra.db import session_scope
from ling.infra.models import (
    AgendaPlanRow,
    MemorySourceForgetMarker,
    Message,
    NaturalPersonProfile,
    PresenceState,
    ProactiveOpportunity,
    ScheduleIntentionRow,
    ScheduleSegmentRow,
    Subject,
    Window,
)
from ling.kernel.proactive import bound_draft, dispatch
from ling.models.request_limits import limit_request
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk, ModelRequest
from tests.integration.test_life_schedule_worker import (
    ACTOR,
    LOCAL_DAY,
    TOMORROW,
    _at,
    _outbox,
    _seed_routine,
    _StubConfig,
    _usable_config,
)
from tests.integration.test_persona_injection import _write_persona
from tests.integration.test_proactive_dispatch_policy import _publish_dialogue

pytestmark = pytest.mark.w0_web
START = _at(TOMORROW, 10 * 60)
LATER = START + timedelta(hours=3)
EVENING = _at(LOCAL_DAY, 21 * 60 + 5)
ASK = "你挑保温杯的时候会看什么呀？"


def _clock(monkeypatch, now):
    for module in (worker, timeline, binding, bound_draft, dispatch, draft, service):
        monkeypatch.setattr(module, "utcnow", lambda: now)


def _slot(start, title, alias=None, cue="网购请教", minutes=25):
    block = {
        "start_at": start.isoformat(), "end_at": (start + timedelta(minutes=minutes)).isoformat(),
        "kind": "social" if alias else "leisure", "title": title,
    }
    if alias:
        block["contact"] = {"to": alias, "cue": cue}
    return block


def contact_material(messages):
    """Read the actual recipient material in the shared dialogue prompt."""
    for message in messages:
        if message.role == "system" and "此刻自己的意愿" in message.content:
            return json.loads(message.content.splitlines()[-1])
    return None


class Router:
    def __init__(self):
        self.plans = []
        self.drafts = []
        self.expressions = []
        self.wording = None
        self.actions = [{"action": "share", "text": ASK}]
        self.schedule = None
        self.stop = "stop"

    async def stream(self, _config, *, profile, messages, **_kwargs):
        if profile == "life.plan":
            target = _config.resolve_profile(profile)
            request = ModelRequest(target.model_id, messages, profile=profile)
            checked = limit_request(request, _config.providers[target.provider_id])
            assert checked.messages == messages
            prompt = "\n".join(m.content for m in messages)
            self.plans.append(prompt)
            snapshot, _ = json.JSONDecoder().raw_decode(prompt.split("输入快照（JSON）：\n" if "输入快照" in prompt else "输入：\n")[-1])
            people = snapshot["life"].get("people", {})
            if self.schedule:
                result = self.schedule(snapshot, people)
            else:
                shopper = next(key for key, card in people.items() if "挑杯子" in card.get("用户补充的印象", ""))
                friend = next(key for key in people if key != shopper)
                result = {"segments": [
                    _slot(START, "想问问挑杯子的诀窍", shopper),
                    _slot(START + timedelta(hours=1), "看漫画"),
                    _slot(LATER, "想聊聊下周出行", friend, "未来打算"),
                ]}
        elif contact_material(messages) is not None:
            self.expressions.append([message.content for message in messages])
            assert self.wording and not any(message.role == "user" for message in messages)
            result, self.wording = self.wording, None
        else:
            self.drafts.append([message.content for message in messages])
            result = self.actions.pop(0)
            if isinstance(result, dict) and set(result) == {"action", "text"} and result["action"] == "share":
                self.wording = result["text"]
                result = {"action": "share"}
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        yield ModelChunk(delta=text), StreamOutcome()
        yield ModelChunk(done=True, finish_reason=self.stop), StreamOutcome(text=text)


async def _prepare(env, monkeypatch):
    monkeypatch.setenv("LING_USER_TIMEZONE", "Asia/Shanghai")
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    monkeypatch.setattr(worker, "_config_reader", lambda _session: _StubConfig(_usable_config()))
    router = Router()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    _clock(monkeypatch, EVENING)
    await _seed_routine()
    await _publish_dialogue(env, {})
    await _write_persona(env, system_prompt="喜欢慢慢挑日用品", traits={"interests": "手冲咖啡"}, boundaries=[])
    LivingStateStore(env.settings.data_dir / LIVING_STATE_FILENAME).update(
        ACTOR, mood_label="期待旅行", social_battery=0.42, subject_moods={"secret": {"mood_label": "只对甲的心情"}},
    )
    async with session_scope() as db:
        db.add_all([Subject(id="friend", display_name="小雨"), Subject(id="unapproved"), Subject(id="group")])
        await db.flush()
        for person, wid in [(env.subject_id, "a"), ("friend", "b"), ("unapproved", "c"), ("group", "d")]:
            db.add(Window(id=wid, actor_id=ACTOR, subject_id=person, persona_id=env.settings.persona_id,
                          visibility="group_scope" if person == "group" else "subject_private"))
            if person != "unapproved":
                await ConsentService(db).grant(subject_id=person, scope="proactive_contact")
            db.add(NaturalPersonProfile(
                actor_id=ACTOR, subject_id=person,
                actor_view={"affinity": 85 if wid == "a" else 12,
                            "impression": {"a": "甲的特别印象", "b": "会挑杯子", "c": "未授权印象", "d": "群印象"}[wid]},
            ))
        await db.flush()
        for person, wid in [(env.subject_id, "a"), ("friend", "b")]:
            msg = await ConversationService(db, actor_id=ACTOR).add_message(
                wid, role="user", sender_subject_id=person, text="甲私聊原文" if wid == "a" else "乙最近说杯子",
            )
            message = await db.get(Message, msg.message_id)
            message.created_at = EVENING - timedelta(hours=1)
        db.add(PresenceState(actor_id=ACTOR, energy=57, social_load=35, satiety=47,
                             body={"water": 64}, settled_at=EVENING))
        await GoalsService(db, actor_id=ACTOR).create_goal(title="给旅行挑个杯子", horizon="short")
        for name, visibility in [("去看候鸟", "public"), ("个人行程不外传", "actor_private")]:
            await IntentService(db, actor_id=ACTOR).create(
                kind="travel", title=name, target_start_day=TOMORROW + timedelta(days=2),
                target_end_day=TOMORROW + timedelta(days=2), state="planned", source_kind="actor",
                source_ref=f"thought:{visibility}", visibility=visibility, now=EVENING,
            )
    return router


@pytest.mark.parametrize("source", ["schedule", "public"])
async def test_recipient_search_continues_after_many_windows_for_one_person(logged_in, monkeypatch, source):
    from ling.kernel import scheduled_contact

    await _prepare(logged_in, monkeypatch)
    async with session_scope() as db:
        expected = {logged_in.subject_id: "a", "friend": "b"}
        for owner, wid in expected.items():
            (await db.get_one(Window, wid)).last_message_at = EVENING
            db.add_all([
                Window(id=f"older-{wid}-{offset}", actor_id=ACTOR, subject_id=owner,
                       persona_id=logged_in.settings.persona_id, visibility="subject_private",
                       last_message_at=EVENING - timedelta(days=offset + 1))
                for offset in range(64)
            ])
        await db.flush()
        if source == "schedule":
            cards, routes = await scheduled_contact._contacts(db, ACTOR, TOMORROW, EVENING, logged_in.settings)
        else:
            cards = await scheduled_contact._public_contact_options(db, ACTOR, "new-outing", EVENING)
            routes = {alias: row[0] for alias, row in cards.items()}
        assert len(cards) == 2
        assert {r.subject: r.window for r in routes.values()} == expected
        assert all(secret not in str(cards) for secret in ("甲私聊原文", "未授权印象", "群印象"))


async def _plan():
    await worker.handle_life_schedule({})
    event, = await _outbox("schedule.outline")
    await worker.handle_schedule_outline(event.payload)
    await worker.handle_schedule_outline(event.payload)


async def _rows():
    async with session_scope() as db:
        return (await db.scalars(select(ProactiveOpportunity).order_by(ProactiveOpportunity.not_before))).all()


async def _sent():
    async with session_scope() as db:
        return (await db.execute(select(Message.window_id, Message.text).where(Message.role == "actor"))).all()


async def test_day_plan_chooses_by_need_then_reconsiders_in_only_that_private_window(logged_in, monkeypatch):
    router = await _prepare(logged_in, monkeypatch)
    from ling.domains.relationship.service import RelationshipService

    async with session_scope() as db:
        legacy = await RelationshipService(db, actor_id=ACTOR).state(logged_in.subject_id)
        legacy.familiarity = 0.99
    await _plan()
    prompt, = router.plans
    for word in ("手冲咖啡", "给旅行挑个杯子", "去看候鸟", "期待旅行", "会挑杯子", "甲的特别印象"):
        assert word in prompt
    for word in ("甲私聊原文", "乙最近说杯子", "只对甲的心情", "群印象", "未授权印象", logged_in.subject_id):
        assert word not in prompt
    snapshot = json.loads(prompt.split("输入快照（JSON）：\n")[-1])
    facts = {fact.get("label"): fact.get("value") for fact in snapshot["life"]["facts"]}
    assert {key: facts[key] for key in ("饱腹度", "水分余量", "社交负担")} == {
        "饱腹度": 47, "水分余量": 64, "社交负担": 35,
    }
    assert "精力" not in facts and "current_body" not in snapshot
    assert all("熟悉" not in card for card in snapshot["life"]["people"].values())
    assert sorted(card["用户设定的好感"] for card in snapshot["life"]["people"].values()) == [12, 85]
    first, second = await _rows()
    assert (first.subject_id, first.target_window_id, first.not_before) == ("friend", "b", START)
    assert (second.subject_id, second.target_window_id, second.not_before) == (logged_in.subject_id, "a", LATER)
    assert first.reason == "想问问挑杯子的诀窍"
    assert first.expires_at == START + timedelta(minutes=25)
    async with session_scope() as db:
        day = await timeline.boundary_view(db, actor_id=ACTOR, now=START)
        assert day.active_leaf is None and first.source_event_id == f"segment:{day.covering[0].segment_id}"
        assert day.covering[0].visibility == "actor_private"
        normal = await timeline.boundary_view(db, actor_id=ACTOR, now=START + timedelta(hours=1))
        assert normal.active_leaf.title == "看漫画"
    _clock(monkeypatch, START - timedelta(seconds=1))
    await worker.handle_proactive_draft({})
    await worker.handle_scheduled_contact({})
    assert not router.drafts and not await _sent()
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    await worker.handle_scheduled_contact({})
    assert await _sent() == [("b", ASK)]
    assert len(router.drafts) == 1
    assert len(router.expressions) == 1
    content = str(router.expressions[0])
    assert "网购请教" in content and "乙最近说杯子" in content
    for word in ("甲私聊原文", "甲的特别印象", "个人行程不外传", first.reason):
        assert word not in content
    _clock(monkeypatch, LATER)
    router.actions.append({"action": "keep"})
    await worker.handle_scheduled_contact({})
    assert len(router.expressions) == 1
    assert "去看候鸟" in str(router.drafts[1]) and "个人行程不外传" not in str(router.drafts[1])
    assert "乙最近说杯子" not in str(router.drafts[1])
    assert await _sent() == [("b", ASK)]
    first, second = await _rows()
    assert first.state == "sent" and first.acknowledgement is None
    assert second.state == "rejected" and not second.sent_at


async def test_contact_keeps_the_qualification_at_the_end_of_a_public_plan(logged_in, monkeypatch):
    router = await _prepare(logged_in, monkeypatch)
    title = "和老同学打算参观青桐街的老工坊，" + "想看路边木雕和古董，" * 5 + "只在开放日入内。"
    assert 64 < len(title) <= 120
    async with session_scope() as db:
        await IntentService(db, actor_id=ACTOR).create(
            kind="travel", title=title, target_start_day=TOMORROW, target_end_day=TOMORROW,
            state="planned", source_kind="actor", source_ref="thought:open", visibility="public", now=EVENING,
        )

    def choose(snapshot, people):
        person = next(key for key, card in people.items() if card.get("称呼") == "小雨")
        alias = next(key for key, topic in snapshot["life"]["topics"].items() if "老工坊" in topic)
        block = _slot(START, "想聊老工坊", person, "未来打算")
        block["contact"]["about"] = alias
        return {"segments": [block]}

    router.schedule = choose
    await _plan()
    _clock(monkeypatch, START)
    router.actions = [{"action": "keep"}]
    await worker.handle_scheduled_contact({})
    assert title in str(router.drafts) and "个人行程不外传" not in str(router.drafts)
    assert not router.expressions and not await _sent()


@pytest.mark.parametrize("observed", [False, True])
async def test_refine_keeps_the_condition_in_the_persona_and_parent_plan(logged_in, monkeypatch, observed):
    router = await _prepare(logged_in, monkeypatch)
    monkeypatch.setattr(worker, "get_settings", lambda: replace(logged_in.settings, agenda_observation_enabled=observed))
    parent = "备好颜料和水彩纸，出门去河边找找摆渡的木船，或许会去画晨雾和远处的小桥，雨天只在家听书"
    habit = "很喜欢画河边的风景，" + "平时也会去码头看穿梭的小船。" * 6 + "但今天不想出门。"
    assert len(parent) > 40 and len(habit) > 100
    await _write_persona(
        logged_in, system_prompt="私聊开场白仅用于聊天", traits={"interests": habit}, boundaries=[],
    )
    router.schedule = lambda *_: {"segments": [_slot(START, parent, minutes=90)]}
    await _plan()
    _clock(monkeypatch, START - timedelta(minutes=30))
    router.schedule = lambda snapshot, _: (
        {"decision": "keep", "items": []} if observed else {"parent_id": snapshot["parent"]["id"], "children": []}
    )
    await worker.handle_life_schedule({})
    job, = await _outbox("schedule.refine")
    await worker.handle_schedule_refine(job.payload)
    _, prompt = router.plans
    snapshot = json.loads(prompt.split("输入：\n")[-1])
    assert snapshot["parent"]["title"] == parent
    if observed:
        assert all(f'"{code}"' in prompt for code in ("revise", "leave_open", "need_info", "keep"))
        assert "reserve_time" in prompt and "consider_contact" not in prompt
    assert habit in str(snapshot["life"]["人设"])
    assert "私聊开场白" not in prompt and not await _sent()


async def test_refinement_considers_fresh_state_and_can_add_a_short_private_slot(logged_in, monkeypatch):
    router = await _prepare(logged_in, monkeypatch)
    # Explicit downgrade check; modern refine only reserves time in the existing parent.
    monkeypatch.setattr(worker, "get_settings", lambda: replace(logged_in.settings, agenda_observation_enabled=False))
    router.schedule = lambda *_: {"segments": [_slot(START, "准备旅行", minutes=90)]}
    await _plan()
    assert not await _rows()
    _clock(monkeypatch, START - timedelta(minutes=30))
    async with session_scope() as db:
        body = await db.get(PresenceState, ACTOR)
        body.satiety = 33
        body.settled_at = worker.utcnow()
        await IntentService(db, actor_id=ACTOR).create(
            kind="travel", title="借个背包装行李", target_start_day=TOMORROW, target_end_day=TOMORROW,
            state="planned", source_kind="actor", source_ref="thought:pack", visibility="public", now=worker.utcnow(),
        )

    def refine(snapshot, people):
        person = next(key for key, card in people.items() if card.get("用户设定的好感") == 12)
        slot = _slot(START, "问问能否借个背包", person, "借东西", 5)
        topics = snapshot["life"]["topics"]
        slot["contact"]["about"] = next(key for key, label in topics.items() if "背包" in label)
        return {"parent_id": snapshot["parent"]["id"], "children": [
            {**slot, "layer": "hour"},
            {**_slot(START + timedelta(minutes=15), "列清单"), "layer": "hour"},
        ]}

    router.schedule = refine
    await worker.handle_life_schedule({})
    job, = await _outbox("schedule.refine")
    await worker.handle_schedule_refine(job.payload)
    await worker.handle_schedule_refine(job.payload)
    _, prompt = router.plans
    life = json.loads(prompt.split("输入：\n")[-1])["life"]
    assert "energy" not in life["模拟身体"] and life["模拟身体"]["satiety"] == 33 and "去看候鸟" in str(life)
    assert "喜欢慢慢挑日用品" in str(life)
    row, = await _rows()
    assert row.target_window_id == "b" and row.reason == "问问能否借个背包"
    async with session_scope() as db:
        child = await db.get(ScheduleSegmentRow, row.source_event_id.split(":")[1])
        assert child.parent_id == job.payload["parent_id"] and child.is_leaf and child.layer == "hour"
        assert child.visibility == "actor_private" and child.end_at == START + timedelta(minutes=5)
    _clock(monkeypatch, START)
    router.actions = [{"action": "share", "text": "你的背包可以借我试试吗？"}]
    task, = [job for job in worker.PERIODIC_JOBS if job.topic == "proactive.scheduled"]
    assert task.interval <= 60
    await task.run(task.payload)
    assert "借东西" in str(router.drafts) and "借个背包装行李" in str(router.drafts)
    assert await _sent() == [("b", "你的背包可以借我试试吗？")]


@pytest.mark.parametrize("change", ["regrant", "archived", "rebound", "superseded", "topic", "closed", "timeout", "appointment"])
async def test_draft_does_not_outlive_target_or_slot(logged_in, monkeypatch, change):
    router = await _prepare(logged_in, monkeypatch)
    await _plan()
    _clock(monkeypatch, START)
    await worker.handle_proactive_draft({})
    first = (await _rows())[0]
    assert first.draft_text == ASK and first.state == "bound_candidate"
    async with session_scope() as db:
        # Never use another private window as fallback, even for the same person.
        db.add(Window(id="another", actor_id=ACTOR, subject_id="friend", persona_id="persona_ling"))
        if change == "regrant":
            consent = ConsentService(db)
            await consent.revoke(subject_id="friend", scope="proactive_contact")
            await consent.grant(subject_id="friend", scope="proactive_contact")
        if change == "archived":
            (await db.get(Window, "b")).archived = True
        if change == "rebound":
            (await db.get(Window, "b")).subject_id = logged_in.subject_id
        if change == "superseded":
            segment = await db.get(ScheduleSegmentRow, first.source_event_id.split(":")[1])
            segment.status, segment.revision_ended = "superseded", segment.revision_created + 1
        if change == "appointment":
            db.add(AgendaPlanRow(
                id="new_appointment", actor_id=ACTOR, title="临时约定", kind="social", commitment_level="confirmed",
                start_at=START, end_at=START + timedelta(hours=1),
            ))
        if change == "topic":
            (await db.scalar(select(Message).where(Message.window_id == "b"))).retracted_at = START
        if change == "timeout":
            _clock(monkeypatch, first.expires_at)
    if change == "closed":
        await _publish_dialogue(logged_in, {"proactive_delivery_enabled": False})
    await worker.handle_proactive_dispatch({})
    first = (await _rows())[0]
    assert not await _sent() and not first.sent_at and len(router.drafts) == 1
    if change in {"regrant", "archived", "rebound", "superseded", "appointment"}:
        assert first.state == "rejected" and first.draft_text is None
    if change == "topic":
        assert first.state == "candidate" and first.draft_text is None
        router.actions = [{"action": "keep"}]
        await worker.handle_scheduled_contact({})
        assert len(router.drafts) == 2 and "乙最近说杯子" not in str(router.drafts[1])


async def test_quiet_hours_then_wait_then_reconsider(logged_in, monkeypatch):
    router = await _prepare(logged_in, monkeypatch)
    await _plan()
    await _publish_dialogue(logged_in, {"quiet_start_minute": 590, "quiet_end_minute": 605})
    router.actions.insert(0, {"action": "later", "after_minutes": 4})
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    row = (await _rows())[0]
    assert not router.drafts and not await _sent() and "勿扰" in str(row.last_gate_reasons)
    _clock(monkeypatch, START + timedelta(minutes=5))
    await worker.handle_scheduled_contact({})
    row = (await _rows())[0]
    assert row.not_before == START + timedelta(minutes=9) and row.state == "candidate"
    await worker.handle_proactive_draft({})
    assert len(router.drafts) == 1 and not await _sent()
    _clock(monkeypatch, row.not_before)
    await worker.handle_scheduled_contact({})
    assert len(router.drafts) == 2 and await _sent() == [("b", ASK)]


async def test_unknown_target_must_be_repaired_and_titles_alone_never_send(logged_in, monkeypatch):
    router = await _prepare(logged_in, monkeypatch)

    def forged_then_empty(*_):
        if len(router.plans) == 1:
            return {"segments": [_slot(START, "问问怎么买", "friend")]}
        return {"segments": [_slot(START, "私聊朋友问网购")]}

    router.schedule = forged_then_empty
    await _plan()
    assert len(router.plans) == 2 and "contact" in router.plans[-1]
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    assert not await _rows() and not await _sent() and not router.drafts
    async with session_scope() as db:
        view = await timeline.boundary_view(db, actor_id=ACTOR, now=START)
        assert view.active_leaf.title == "私聊朋友问网购"


async def _private_platform(logged_in, monkeypatch):
    from dataclasses import replace

    from tests.integration.test_independent_activity import _Platform
    from tests.integration.test_independent_onebot import _consent, _install
    from tests.integration.test_onebot_loop import CFG, QQ_USER, _bind

    platform, window = _Platform(), "test_private"
    connector = await _install(logged_in, platform, config=replace(CFG, supports_proactive=True))
    await _bind(logged_in)
    await _consent(logged_in, "proactive_contact")
    await _publish_dialogue(logged_in, {"proactive_daily_limit": 5})
    async with session_scope() as db:
        db.add(Window(
            id=window, actor_id=ACTOR, subject_id=logged_in.subject_id, persona_id=logged_in.settings.persona_id,
            channel="onebot", visibility="subject_private", origin_status="known", origin_scope="onebot",
            origin_instance_id=CFG.instance_id, connector_window_ref=f"{CFG.instance_id}:private:{QQ_USER}",
        ))

    async def route(*_args, **_kwargs):
        return connector

    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)
    monkeypatch.setattr(worker, "_connector_for_window", route)
    monkeypatch.setattr(worker, "_group_reply_connector", route)
    monkeypatch.setenv("LING_USER_TIMEZONE", "Asia/Shanghai")
    monkeypatch.setattr(worker, "_config_reader", lambda _session: _StubConfig(_usable_config()))
    router = Router()
    router.schedule = lambda _, people: {"segments": [_slot(START, "想跟朋友打听网购", next(iter(people)))]}
    return platform, window, router


@pytest.mark.parametrize("waiting", [False, True])
async def test_opening_chat_releases_missed_message_hold_without_exposing_the_words(logged_in, monkeypatch, waiting):
    from ling.infra.models import AttentionTicketRow

    platform, window, router = await _private_platform(logged_in, monkeypatch)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await _seed_routine()
    _clock(monkeypatch, EVENING)
    await _plan()
    missed = "她没有看过的天台夜景。"
    async with session_scope() as db:
        conversation = ConversationService(db, actor_id=ACTOR)
        msg = await conversation.add_message(
            window, role="user", text=missed, sender_subject_id=logged_in.subject_id, attention_state="unseen",
        )
        row = await db.get_one(Message, msg.message_id)
        row.created_at = START - timedelta(minutes=30)
        if waiting:
            db.add(AttentionTicketRow(
                id="ticket", actor_id=ACTOR, window_id=window, subject_id=logged_in.subject_id,
                message_ids=[row.id], latest_message_id=row.id, envelope={}, channel="qq",
                first_at=row.created_at, last_at=row.created_at, due_at=START + timedelta(minutes=7),
            ))
        else:
            assert await conversation.mark_missed(window, message_ids=[row.id]) == 1
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    assert not router.drafts and not router.expressions and not platform.sent
    async with session_scope() as db:
        row = await db.get_one(Message, msg.message_id)
        await ConversationService(db, actor_id=ACTOR).record_platform_open(window, through_sequence=row.sequence)
    if waiting:
        _clock(monkeypatch, START + timedelta(minutes=5))
        await worker.handle_scheduled_contact({})
        assert not router.drafts and not router.expressions and not platform.sent
        assert "待处理" in str((await _rows())[0].last_gate_reasons)
        async with session_scope() as db:
            ticket = await db.get_one(AttentionTicketRow, "ticket")
            ticket.state = "done"
            assert await ConversationService(db, actor_id=ACTOR).mark_missed(window, message_ids=[msg.message_id]) == 1
    _clock(monkeypatch, START + timedelta(minutes=10))
    await worker.handle_scheduled_contact({})
    assert len(router.drafts) == len(router.expressions) == 1
    assert missed not in str(router.drafts) and missed not in str(router.expressions)
    assert len(platform.sent) == 1 and ASK in str(platform.sent)
    async with session_scope() as db:
        row = await db.get_one(Message, msg.message_id)
        assert row.attention_state == "missed" and row.seen_at is None


@pytest.mark.parametrize("outcome", ["success", "failure", "timeout", "partial", "split"])
async def test_private_platform_receipt_does_not_trigger_retry(logged_in, monkeypatch, outcome):
    from ling.infra.models import Operation, ProactiveDraftBinding, Turn
    from ling.kernel import bridge
    from tests.integration.test_onebot_loop import CFG, QQ_USER

    platform, window, router = await _private_platform(logged_in, monkeypatch)
    platform.result = outcome
    if outcome == "split":
        second = "你上次带的那个好轻。"
        body = ASK + "\n" + second
        router.actions = [{"action": "share", "text": body}]
        waits = []

        async def observe_wait(delay):
            waits.append((len(platform.sent), delay))

        monkeypatch.setattr(bridge, "_sleep", observe_wait)
        monkeypatch.setattr(bridge, "_part_interval_base", lambda: 0.1)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await _seed_routine()
    _clock(monkeypatch, EVENING)
    await _plan()
    if outcome == "partial":
        router.stop = "length"
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    await worker.handle_scheduled_contact({})
    await worker.handle_proactive_dispatch({})
    row, = await _rows()
    assert row.target_window_id == window and len(router.drafts) == 1
    calls = platform.sent
    if outcome == "partial":
        assert not calls and not row.sent_at and not row.draft_text
        return
    if outcome == "split":
        assert len(router.expressions) == 1 and row.state == "sent"
        assert [call["action"] for call in calls] == ["send_private_msg", "send_private_msg"]
        assert ASK in str(calls[0]) and second not in str(calls[0])
        assert second in str(calls[1]) and ASK not in str(calls[1])
        assert any(count == 1 and delay > 0 for count, delay in waits)
        async with session_scope() as db:
            meta = (await db.get_one(ProactiveDraftBinding, row.id)).snapshot
            turn = await db.get_one(Turn, meta["turn_id"])
            history = (await db.scalars(select(Message).where(Message.window_id == window))).all()
            message, = history
            assert message.role == "actor" and message.text == body and message.id == meta["message_id"]
            assert message.turn_id == turn.id and message.delivery_confirmed_at
            operations = (await db.scalars(select(Operation).where(
                Operation.payload["opportunity_id"].as_string() == row.id,
            ).order_by(Operation.created_at))).all()
            assert [op.payload["part_ordinal"] for op in operations] == [1, 2]
            assert all(op.payload["reply_plan"] == "plan_" + turn.id for op in operations)
        return
    assert len(calls) == 1 and calls[0]["action"] == "send_private_msg"
    assert str(calls[0]["body"]["user_id"]) == QQ_USER
    assert ASK in str(calls[0]) and row.delivery_operation_id
    assert row.state == {"success": "sent", "failure": "failed", "timeout": "uncertain"}[outcome]
    assert (row.sent_at is not None) == (outcome == "success")
    assert await _sent() == ([(window, ASK)] if outcome == "success" else [])
    if outcome == "timeout":
        from ling.domains.goals import delivery_reconcile

        # Normal dialogue already checked the missing receipt once. Simulate
        # the next scheduled lookup becoming due without waiting in real time.
        assert platform.receipt_requested == 1
        async with session_scope() as db:
            operation = await db.get_one(Operation, row.delivery_operation_id)
            assert operation.payload.get("reconcile_next_at")
            operation.payload = {**operation.payload, "reconcile_next_at": None}
        platform.confirmed = [{
            "message_id": 901282, "sender": {"user_id": int(CFG.self_id)},
            "message": calls[0]["body"]["message"], "time": int(datetime.now(UTC).timestamp()),
        }]
        monkeypatch.setattr(delivery_reconcile, "RECONCILE_PAUSE_SECONDS", 0)
        await worker.handle_delivery_reconcile({})
        await worker.handle_delivery_reconcile({})
        assert platform.receipt_requested == 2 and len(platform.sent) == 1
        assert (await _rows())[0].state == "sent" and await _sent() == [(window, ASK)]

@pytest.mark.parametrize("withdraw", [False, True])
async def test_pinned_topic_must_still_be_public_at_delivery(logged_in, monkeypatch, withdraw):
    router = await _prepare(logged_in, monkeypatch)

    def select_topic(snapshot, people):
        topics = snapshot["life"]["topics"]
        assert "个人行程不外传" not in str(topics)
        chosen = next(key for key, label in topics.items() if "去看候鸟" in label)
        friend = next(key for key, card in people.items() if card.get("称呼") == "小雨")
        slot = _slot(START, "甲私聊原文，另外想交流摄影路线", friend)
        slot["contact"] = {"to": friend, "about": chosen}
        return {"segments": [slot]}

    router.schedule = select_topic
    router.actions = [{"action": "share", "text": "下次看候鸟，想试试拍照，你有推荐的路线吗？"}]
    await _plan()
    _clock(monkeypatch, START)
    await worker.handle_proactive_draft({})
    prompt, = router.drafts
    assert "当时想谈的事情" in str(prompt) and "去看候鸟" in str(prompt)
    assert "甲私聊原文" not in str(prompt) and "个人行程不外传" not in str(prompt)
    if withdraw:
        async with session_scope() as db:
            plan = await db.scalar(select(ScheduleIntentionRow).where(ScheduleIntentionRow.title == "去看候鸟"))
            plan.visibility = "actor_private"
    await worker.handle_proactive_dispatch({})
    row, = await _rows()
    if withdraw:
        assert not await _sent() and row.state == "rejected" and row.draft_text is None
    else:
        assert await _sent() == [("b", "下次看候鸟，想试试拍照，你有推荐的路线吗？")]


async def test_no_authorized_contacts_still_has_life_and_normal_activities(logged_in, monkeypatch):
    router = await _prepare(logged_in, monkeypatch)
    async with session_scope() as db:
        for person in ("friend", logged_in.subject_id):
            await ConsentService(db).revoke(subject_id=person, scope="proactive_contact")
    router.schedule = lambda *_: {"segments": [_slot(START, "自己看杯子")]}
    await _plan()
    prompt, = router.plans
    assert "给旅行挑个杯子" in prompt and "去看候鸟" in prompt
    assert "people" not in prompt and "会挑杯子" not in prompt and "甲的特别印象" not in prompt
    async with session_scope() as db:
        day = await timeline.boundary_view(db, actor_id=ACTOR, now=START)
        assert day.active_leaf.title == "自己看杯子"
    assert not await _rows()


async def test_partial_plan_cannot_create_contact_even_with_complete_segments(logged_in, monkeypatch):
    router = await _prepare(logged_in, monkeypatch)
    router.stop = "length"
    await _plan()
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    assert router.plans and not router.drafts and not await _rows() and not await _sent()


@pytest.mark.parametrize("decision", [
    '{"action":"keep","action":"share","text":"你觉得呢？"}',
    '{"action":"keep","action":"share"}',
])
async def test_ambiguous_action_does_not_authorize_contact(logged_in, monkeypatch, decision):
    router = await _prepare(logged_in, monkeypatch)
    await _plan()
    router.actions = [decision]
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    assert router.drafts and not router.expressions
    row = (await _rows())[0]
    assert row.state == "candidate" and row.not_before > START and not await _sent()


@pytest.mark.parametrize("failure", ["timeout", "partial", "decline", "expression"])
async def test_only_unfinished_tool_free_decisions_can_be_reconsidered(logged_in, monkeypatch, failure):
    router = await _prepare(logged_in, monkeypatch)
    await _plan()
    original = router.stream
    stages = []
    if failure == "partial":
        router.actions.insert(0, '{"action":')
    if failure == "decline":
        router.actions.insert(0, {"action": "keep"})

    async def stream(*args, **kwargs):
        speaking = contact_material(kwargs["messages"]) is not None
        stages.append("expression" if speaking else "choice")
        if failure == "timeout" and len(stages) == 1 or failure == "expression" and speaking:
            raise TimeoutError
        async for item in original(*args, **kwargs):
            yield item

    monkeypatch.setattr(router, "stream", stream)
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    assert not await _sent()
    for minutes in (0, 5, 10, 24, 26):
        _clock(monkeypatch, START + timedelta(minutes=minutes))
        await worker.handle_scheduled_contact({})
    if failure in ("timeout", "partial"):
        assert stages == ["choice", "choice", "expression"]
        assert len(await _sent()) == 1
    else:
        assert stages == (["choice"] if failure == "decline" else ["choice", "expression"])
        assert not await _sent()


@pytest.mark.parametrize("minutes", [1, 20])
async def test_finished_chat_can_inform_a_new_decision_in_the_same_window(logged_in, monkeypatch, minutes):
    router = await _prepare(logged_in, monkeypatch)
    await _plan()
    words = "刚才提到的杯子。" * 36 + "补充一句，只有周日早上才在店里。"
    async with session_scope() as db:
        view = await ConversationService(db, actor_id=ACTOR).add_message(
            "b", role="user", sender_subject_id="friend", text=words,
        )
        seen = await db.get_one(Message, view.message_id)
        seen.created_at = seen.seen_at = START - timedelta(minutes=minutes)
        seen.attention_state = "seen"
    router.actions = [{"action": "keep"}]
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    assert len(router.drafts) == 1
    assert words in str(router.drafts[0]) and "甲私聊原文" not in str(router.drafts[0])
    assert not router.expressions and not await _sent()


async def test_scheduled_contact_waits_for_the_actual_turn_without_a_speaking_lease(logged_in, monkeypatch):
    from ling.infra.models import Turn

    router = await _prepare(logged_in, monkeypatch)
    await _plan()
    async with session_scope() as db:
        turn = Turn(id="incoming", window_id="b", client_turn_id="waiting", state="pending")
        db.add(turn)
        await db.flush()
        view = await ConversationService(db, actor_id=ACTOR).add_message(
            "b", role="user", sender_subject_id="friend", text="我正在写挑杯子的要点。", turn_id=turn.id,
        )
        message = await db.get_one(Message, view.message_id)
        message.created_at = START - timedelta(minutes=12)
        message.attention_state, message.seen_at = "seen", message.created_at
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    assert not router.drafts and not router.expressions and not await _sent()
    assert "待处理" in str((await _rows())[0].last_gate_reasons)
    async with session_scope() as db:
        turn = await db.get_one(Turn, "incoming")
        turn.state = "completed"
    _clock(monkeypatch, START + timedelta(minutes=5))
    await worker.handle_scheduled_contact({})
    assert len(router.drafts) == 1 and await _sent() == [("b", ASK)]


async def test_forgotten_source_and_extra_delivery_target_are_not_usable(logged_in, monkeypatch):
    router = await _prepare(logged_in, monkeypatch)
    await _plan()
    async with session_scope() as db:
        message = await db.scalar(select(Message).where(Message.window_id == "b"))
        db.add(MemorySourceForgetMarker(
            message_id=message.id, subject_id="friend", window_id="b", turn_id="example", forgotten_at=EVENING,
        ))
    router.actions = [{"action": "share", "text": "本来是对甲说的", "to": "a"}]
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    prompt, = router.drafts
    assert "网购请教" in str(prompt) and "乙最近说杯子" not in str(prompt)
    assert (await _rows())[0].state == "rejected" and not await _sent()

async def test_planner_cannot_publish_a_private_card_through_an_ordinary_title(logged_in, monkeypatch):
    from ling.api.routes.life_timeline import load_actor_day

    router = await _prepare(logged_in, monkeypatch)

    def mixed(_snapshot, people):
        private = next(card["用户补充的印象"] for card in people.values() if card.get("用户设定的好感") == 85)
        return {"segments": [_slot(START, "想想" + private, minutes=90)]}

    router.schedule = mixed
    await _plan()
    # The child inherits the origin of its parent even if contact is disabled later.
    await _publish_dialogue(logged_in, {"proactive_delivery_enabled": False})
    _clock(monkeypatch, START - timedelta(minutes=30))
    router.schedule = lambda snapshot, _: {
        "parent_id": snapshot["parent"]["id"],
        "children": [{**_slot(START, snapshot["parent"]["title"]), "layer": "hour"}],
    }
    await worker.handle_life_schedule({})
    job, = await _outbox("schedule.refine")
    await worker.handle_schedule_refine(job.payload)
    async with session_scope() as db:
        day = await load_actor_day(db, actor_id=ACTOR, now=START, actor_timezone="Asia/Shanghai")
        owner = await day.for_viewer(db, actor_id=ACTOR, subject_id=logged_in.subject_id, is_owner=True)
        member = await day.for_viewer(db, actor_id=ACTOR, subject_id="friend", is_owner=False)
        assert sum("甲的特别印象" in s.title for s in owner.segments) == 2
        assert not any("甲的特别印象" in s.title for s in member.segments)
        active = await timeline.boundary_view(db, actor_id=ACTOR, now=START)
        assert active.active_leaf.title == "想想甲的特别印象"
        assert active.active_leaf.visibility == "actor_private"


async def test_observed_contact_repairs_missing_op_without_logging_content(logged_in, monkeypatch, caplog):
    router = await _prepare(logged_in, monkeypatch)

    def plan(_snapshot, people):
        shopper = next(key for key, card in people.items() if "挑杯子" in card.get("用户补充的印象", ""))
        item = {
            "to": shopper, "based_on": [], "because": "问挑杯子的诀窍", "reconsider_if": "已经选好了就算了",
            "window": [START.isoformat(), (START + timedelta(minutes=20)).isoformat()],
        }
        if len(router.plans) > 1:
            item["op"] = "consider_contact"
        return {"decision": "revise", "items": [item]}

    router.schedule = plan
    await _plan()
    assert len(router.plans) == 2
    assert '"op":"reserve_time"' in router.plans[0] and '"op":"consider_contact"' in router.plans[0]
    assert "每项必须用 op" in router.plans[-1].split("输入快照（JSON）：")[-1]
    warnings = [r.getMessage() for r in caplog.records if r.name == "ling.domains.agenda.timeline"]
    assert any("stage=response attempt=1 problems=1 issue=op" in text for text in warnings)
    assert all("挑杯子" not in text and "已经选好了" not in text for text in warnings)
    opportunity, = await _rows()
    assert opportunity.target_window_id == "b" and not await _sent()
