"""Private bookings constrain planning without sending their text or exposing their sleep cuts."""

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from ling.domains.agenda import state_replan, timeline
from ling.domains.goals.service import GoalsService
from ling.infra.db import session_scope
from ling.infra.models import ScheduleSegmentRow
from ling.kernel.schedule_visibility import visible_segments
from ling.ports.agenda import PagePlanningScope
from tests.integration import test_life_timeline as life
from tests.integration import test_schedule_outline as outline
from tests.integration import test_schedule_refine as refine
from tests.integration import test_schedule_replan as chat

pytestmark = pytest.mark.w0_web

PERSONAL = "槐树巷的密封信件"
CALENDAR = "长桥站后门钥匙"
NOTE = "紫色柜子的编号"
DAY, ACTOR, TZ = life.DAY, life.ACTOR, life.TZ


async def _promise(subject, hour, *, day=DAY, text=PERSONAL):
    async with session_scope() as db:
        return await GoalsService(db, actor_id=ACTOR).create_commitment(
            subject_id=subject, text=text, due_at=life._at(day, hour), duration_minutes=30,
        )


async def _plan():
    async with session_scope() as db:
        result = await timeline.ensure_day_plan(
            db, actor_id=ACTOR, plan_day=DAY, timezone=TZ, now=life._at(DAY - timedelta(days=1), 21),
        )
        assert result.state == "degraded"
        return result.plan_id


async def test_outline_repair_and_conflict_reasons_keep_titles_out_of_model(logged_in):
    await outline._seed()
    await _promise(logged_in.subject_id, 9, day=outline.PLAN_DAY)
    await _promise(await life._create_member(), 9, day=outline.PLAN_DAY, text=CALENDAR)
    bad = outline._valid_outline()
    good = bad.replace(outline._iso(9 * 60), outline._iso(9 * 60 + 30))
    outcome, router = await outline._outline(responses=[bad, good])
    assert outcome.state == "ready" and len(router.prompts) == 2
    assert "锚点" in router.prompts[1] and outline._iso(9 * 60) in router.prompts[1]
    for prompt in router.prompts:
        assert PERSONAL not in prompt and CALENDAR not in prompt
    async with session_scope() as db:
        sources = await timeline.load_commitment_anchors(
            db, actor_id=ACTOR, window_start=outline.WINDOW_START, window_end=outline.WINDOW_END,
        )
        assert len(sources) == 2 and any(PERSONAL in a.title for a in sources)
        rest = timeline.Anchor("sleep", sources[0].start_at, sources[0].end_at, "休息")
        _, conflicts = timeline.resolve_anchor_conflicts(
            [*sources, rest], window_start=outline.WINDOW_START, window_end=outline.WINDOW_END,
            routine=await timeline._routine_snapshot(db, ACTOR),
        )
        assert {c.reason_code for c in conflicts} >= {"routine_conflict", "needs_review"}
        assert all(PERSONAL not in c.detail and CALENDAR not in c.detail for c in conflicts)


async def test_chat_replan_shows_relevant_plans_without_other_peoples_booking_or_calendar(logged_in):
    await chat._seed_routine()
    await _promise(await life._create_member(), 22)
    ids = await chat._seed_day()
    async with session_scope() as db:
        # A preparation step inherits its private calendar origin from the root.
        parent = await db.get(ScheduleSegmentRow, ids["work"])
        parent.title = CALENDAR
        parent.source_event_ids = ["life_calendar"]
        parent.is_leaf = False
    await life._insert_segment(
        ids["plan"], start_at=life._at(DAY, 19), end_at=life._at(DAY, 20), parent_id=ids["work"],
        title=NOTE, layer="hour",
    )
    await life._insert_segment(
        ids["plan"], start_at=life._at(DAY, 18, 15), end_at=life._at(DAY, 18, 45),
        title="临时门牌", layer="hour", parent_id=ids["dinner"], refs=("life_calendar",),
    )
    _, router = await chat._replan(
        life._at(DAY, 18, 30), "我们七点去看电影吧", turn_id="invite-cinema",
        responses=[chat._reply(spans=[(19 * 60, 21 * 60)])],
    )
    prompt, = router.prompts
    assert "吃饭" in prompt and "读书" in prompt
    assert PERSONAL not in prompt and CALENDAR not in prompt and NOTE not in prompt
    assert "临时门牌" not in prompt
    assert life._at(DAY, 22, 30).isoformat() not in prompt


async def test_review_day_keeps_times_and_ordinary_step_but_not_private_titles_or_notes(logged_in):
    await chat._seed_routine()
    await _promise(await life._create_member(), 11)
    plan_id = await _plan()
    await life._insert_segment(plan_id, start_at=life._at(DAY, 9), end_at=life._at(DAY, 10), title="读书")
    prep = await life._insert_segment(
        plan_id, start_at=life._at(DAY, 13), end_at=life._at(DAY, 14), title=CALENDAR, refs=("life_calendar",),
    )
    async with session_scope() as db:
        (await db.get(ScheduleSegmentRow, prep)).detail = NOTE

    async def current(_):
        return True

    now = life._at(DAY, 8)
    router = chat._StubRouter(['{"decision":"keep","items":[]}'])
    async with session_scope() as db:
        plan = await timeline.load_day_plan(db, actor_id=ACTOR, plan_day=DAY)
        result = await state_replan.review_day(
            db, actor_id=ACTOR, day=DAY, now=now, timezone=TZ, revision=plan.revision,
            job_id="review", page=PagePlanningScope(now, current), router=router,
            config_reader=chat._StubConfig(chat._config()),
        )
        assert result == "keep"
    prompt, = router.prompts
    assert "读书" in prompt and life._at(DAY, 11).astimezone(ZoneInfo(TZ)).isoformat() in prompt
    assert PERSONAL not in prompt and CALENDAR not in prompt and NOTE not in prompt


class _ReviewRouter(chat._StubRouter):
    async def stream(self, *args, **kwargs):
        async for part in super().stream(*args, **kwargs):
            self.prompts[-1] = kwargs["messages"][-1].content
            yield part


async def test_tomorrow_review_offers_only_free_minutes_in_the_target_day(logged_in):
    await chat._seed_routine()
    ids = await chat._seed_day()
    # A newly confirmed private booking may not yet exist in the timeline.
    await _promise(await life._create_member(), 13)
    for i in range(11):
        await life._insert_segment(
            ids["plan"], start_at=life._at(DAY, 9, 5 * i), end_at=life._at(DAY, 9, 5 * i + 5),
            title=f"纸样{i}",
        )
    now = life._at(DAY - timedelta(days=1), 21)
    router = _ReviewRouter(['{"decision":"keep","items":[]}'])

    async def current(_):
        return True

    async with session_scope() as db:
        result = await state_replan.review_day(
            db, actor_id=ACTOR, day=DAY, now=now, timezone=TZ, revision=1, job_id="next-day",
            page=PagePlanningScope(now, current), router=router, config_reader=chat._StubConfig(chat._config()),
        )
    assert result == "keep"
    prompt, = router.prompts
    header = json.loads(prompt.rsplit("\n", 1)[1])
    assert header["scope"][0] == header["review"]["from"]
    assert datetime.fromisoformat(header["scope"][0]) == life._at(DAY, 0)
    assert datetime.fromisoformat(header["now"]) == now and header["plan_day"] == DAY.isoformat()
    assert PERSONAL not in prompt
    assert header["free_windows"] == [
        [life._at(DAY, a, m).astimezone(ZoneInfo(TZ)).isoformat(timespec="minutes"),
         life._at(DAY, b, n).astimezone(ZoneInfo(TZ)).isoformat(timespec="minutes")]
        for a, m, b, n in [(8, 0, 9, 0), (9, 55, 13, 0), (13, 30, 18, 0), (22, 0, 23, 0)]
    ]


async def test_manual_review_honors_ongoing_rest_and_rounds_gaps_inward(logged_in):
    await chat._seed_routine()
    await chat._seed_day()
    router = _ReviewRouter(['{"decision":"keep","items":[]}'])
    actual = life._at(DAY, 8)
    available = life._at(DAY, 8, 23) + timedelta(seconds=10)

    async def current(_):
        return True

    async with session_scope() as db:
        result = await state_replan.review_day(
            db, actor_id=ACTOR, day=DAY, now=actual, timezone=TZ, revision=1, job_id="active-rest",
            page=PagePlanningScope(available, current), router=router, config_reader=chat._StubConfig(chat._config()),
        )
    assert result == "keep"
    header = json.loads(router.prompts[0].rsplit("\n", 1)[1])
    assert datetime.fromisoformat(header["scope"][0]) == available
    assert datetime.fromisoformat(header["free_windows"][0][0]) == life._at(DAY, 8, 24)


async def test_refinement_keeps_the_booking_window_and_hides_its_text(logged_in):
    await chat._seed_routine()
    await _promise(await life._create_member(), 10)
    plan_id = await _plan()
    work = await life._insert_segment(plan_id, start_at=life._at(DAY, 9), end_at=life._at(DAY, 11), title="整理照片")
    _, router = await refine._refine(
        life._at(DAY, 8), router=chat._StubRouter([refine._children(work, spans=[(9 * 60, 10 * 60)])]),
    )
    prompt, = router.prompts
    assert "整理照片" in prompt and life._at(DAY, 10, 30).isoformat() in prompt
    assert PERSONAL not in prompt and "时长未知" not in prompt


async def test_refining_a_calendar_step_does_not_repeat_its_parents_notes(logged_in):
    await chat._seed_routine()
    ids = await refine._seed_day()
    async with session_scope() as db:
        block = await db.get(ScheduleSegmentRow, ids["work"])
        block.source_event_ids = ["life_calendar"]
        block.title, block.detail = CALENDAR, NOTE
    step = await life._insert_segment(
        ids["plan"], start_at=life._at(DAY, 9), end_at=life._at(DAY, 10), layer="hour",
        parent_id=ids["work"], title=PERSONAL,
    )
    async with session_scope() as db:
        (await db.get(ScheduleSegmentRow, step)).detail = "抽屉第三格"
        target = await timeline.load_refine_target(db, actor_id=ACTOR, now=life._at(DAY, 8), timezone=TZ)
        assert target.parent.segment_id == step and target.parent.title == PERSONAL
        prompt = timeline.build_refine_prompt(target=target, now=life._at(DAY, 8))
        assert "抽屉第三格" not in prompt and PERSONAL not in prompt and NOTE not in prompt
        assert target.parent.planning_title in prompt and target.window_start.isoformat() in prompt


@pytest.mark.parametrize(("owner_books", "legacy"), [(True, False), (False, False), (False, True)])
async def test_a_sleep_cut_is_visible_only_with_its_booking(logged_in, monkeypatch, owner_books, legacy):
    life._freeze_dashboard(monkeypatch, life._at(DAY, 1))
    member = await life._create_member()
    subject = logged_in.subject_id if owner_books else member
    promise = await _promise(subject, 2)
    plan_id = await _plan()
    await life._insert_segment(plan_id, start_at=life._at(DAY, 9), end_at=life._at(DAY, 10), title="读书")
    async with session_scope() as db:
        pieces = list(await db.scalars(select(ScheduleSegmentRow).where(
            ScheduleSegmentRow.plan_id == plan_id, ScheduleSegmentRow.anchor_kind == "sleep",
            ScheduleSegmentRow.start_at < life._at(DAY, 8),
        )))
        cuts = {row.id for row in pieces}
        for row in pieces:
            if legacy:
                row.source_event_ids = ["reason:routine_conflict"]
            else:
                assert f"commitment:{promise.commitment_id}" in row.source_event_ids
    assert len(cuts) == 2
    async with life._member_client(logged_in) as client:
        await life._login(client)
        for viewer, own in ((logged_in.client, owner_books), (client, not owner_books)):
            page = await viewer.get(f"/v1/life/timeline?date={DAY}")
            assert page.status_code == 200
            segments = page.json()["segments"]
            assert "读书" in [item["title"] for item in segments]
            assert ("约定：" + PERSONAL in [item["title"] for item in segments]) is own
            assert {item["segment_id"] for item in segments} & cuts == (cuts if own else set())
            assert any(item["anchor_kind"] == "sleep" and item["segment_id"] not in cuts for item in segments)
            overview = (await life._core(viewer))["today_outline"]["data"]["items"]
            if not own:
                assert all(item["segment_id"] not in cuts for item in overview)
                assert page.json()["hidden_segment_count"] == 0


async def test_both_sleep_edges_must_be_authorized_even_when_only_the_fragment_is_loaded(logged_in):
    member = await life._create_member()
    await _promise(logged_in.subject_id, 2)
    second = await _promise(member, 4, text=CALENDAR)
    plan_id = await _plan()
    async with session_scope() as db:
        left, middle, right = list(await db.scalars(select(ScheduleSegmentRow).where(
            ScheduleSegmentRow.plan_id == plan_id, ScheduleSegmentRow.anchor_kind == "sleep",
            ScheduleSegmentRow.start_at < life._at(DAY, 8),
        ).order_by(ScheduleSegmentRow.start_at)))
        fragments = [left, middle, right]
        assert await visible_segments(db, ACTOR, fragments, subject_id=logged_in.subject_id, is_owner=True) == (left,)
        assert await visible_segments(db, ACTOR, fragments, subject_id=member) == (right,)
        assert not await visible_segments(db, ACTOR, fragments)
        await GoalsService(db, actor_id=ACTOR).reschedule(second.commitment_id, life._at(DAY, 6))
        assert not await visible_segments(db, ACTOR, [right], subject_id=member)


@pytest.mark.parametrize("owner_books", [False, True])
async def test_new_booking_protects_the_previous_nights_wake_time(logged_in, monkeypatch, owner_books):
    from datetime import datetime

    from ling.domains.agenda import nights
    from ling.infra.models import DayPlanRow

    prior = DAY - timedelta(days=1)
    now, bed, wake = life._at(prior, 18), life._at(prior, 23), life._at(DAY, 9)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr("ling.api.routes.manage.datetime", Clock)
    async with session_scope() as db:
        result = await timeline.ensure_day_plan(db, actor_id=ACTOR, plan_day=prior, timezone=TZ, now=now)
        plan = await db.get(DayPlanRow, result.plan_id)
        view = await nights.snapshot(db, ACTOR, prior, TZ, now)
        await nights.replace_night(
            db, plan, view, {"bed": bed.isoformat(), "wake": wake.isoformat()}, now, plan.revision + 1,
        )
        plan.revision += 1

    # Tomorrow's plan doesn't exist yet. Neither timeline can rely on
    # an adjacent booking segment to find out who set the wake time.
    due = life._at(DAY, 6)
    await life._create_member()
    async with life._member_client(logged_in) as member:
        await life._login(member)
        client = logged_in.client if owner_books else member
        result = await client.post("/v1/commitments", json={
            "text": PERSONAL, "due_at": due.isoformat(), "duration_minutes": 30,
        })
        assert result.status_code == 200
    async with session_scope() as db:
        night, = list(await db.scalars(select(ScheduleSegmentRow).where(
            ScheduleSegmentRow.anchor_kind == "sleep", ScheduleSegmentRow.source == "model",
            ScheduleSegmentRow.status == "current",
        )))
        assert (night.start_at, night.end_at) == (bed, due)
    for shown in (DAY, prior):
        page = await logged_in.client.get(f"/v1/life/timeline?date={shown}")
        assert page.status_code == 200
        assert (night.id in [s["segment_id"] for s in page.json()["segments"]]) is owner_books


async def test_observation_replan_keeps_the_current_facts_and_omits_booking_text(logged_in, monkeypatch):
    from tests.integration import test_observation_replan as observe

    monkeypatch.setattr("ling.config.get_settings", lambda: logged_in.settings)
    await chat._seed_routine()
    await _promise(await life._create_member(), 20)
    plan = await _plan()
    await life._insert_segment(plan, start_at=life._at(DAY, 19), end_at=life._at(DAY, 20), title="看展览")
    await observe._publish()
    router = chat._StubRouter(['{"decision":"keep","items":[],"reason":""}'])
    assert await observe._state(router) == "kept"
    prompt, = router.prompts
    assert observe.LABEL in prompt and "看展览" in prompt
    assert life._at(DAY, 20).astimezone(ZoneInfo(TZ)).isoformat() in prompt and PERSONAL not in prompt
