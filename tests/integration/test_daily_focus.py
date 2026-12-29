"""One daily choice, calendar provenance, private projections and concurrent changes."""
from __future__ import annotations

import json
from dataclasses import replace

import pytest
from sqlalchemy import select

from ling.domains.agenda import state_replan, timeline
from ling.domains.agenda.calendar import valid_preparation
from ling.infra.db import session_scope
from ling.infra.models import (
    ActivityRow,
    AgendaObservationCheckpointRow,
    AgendaObservationItemRow,
    DayPlanRow,
    ScheduleSegmentRow,
)
from ling.kernel.scheduled_contact import planning_reader
from ling.ports.agenda import PagePlanningScope
from tests.integration.test_life_timeline import _create_member, _login, _member_client
from tests.integration.test_schedule_calendars import (
    ACTOR,
    DAY,
    MON,
    NOW,
    ZONE,
    adjust,
    apply,
    save,
    slot,
)
from tests.integration.test_schedule_intentions import _create
from tests.integration.test_schedule_outline import _config, _seed, _StubConfig, _StubRouter

pytestmark = pytest.mark.w0_web
FOCUS = "下午只读一遍开头，晚上不必排满。"
LAB = "青峦电子实验课"
ADDRESS = "湖岸路四十号三楼"
OTHER = "旧稿今晚接着看"


def _item(day, start=840, end=900, title=OTHER, **fields):
    return {
        "op": "reserve_time", "title": title, "kind": "leisure",
        "window": [timeline.local_minute_instant(day, n, ZONE).isoformat() for n in [start, end]],
        "based_on": [], **fields,
    }


def _request(*items, focus=FOCUS):
    return {
        "decision": "revise", "items": list(items), "day_focus": focus, "reason": "内心推演无需给页面或外界",
    }


async def _outline(env, payload, day=MON, *, force=False, while_waiting=None):
    class WhileThinking(_StubRouter):
        async def stream(self, config, **kwargs):
            if while_waiting:
                await while_waiting()
            async for chunk in super().stream(config, **kwargs):
                yield chunk

    router = WhileThinking([json.dumps(payload, ensure_ascii=False)] * 2)
    async with session_scope() as db:
        outcome = await timeline.ensure_day_plan(
            db, actor_id=ACTOR, plan_day=day, now=NOW, timezone=ZONE,
            router=router, config_reader=_StubConfig(_config()), force=force,
            planning_reader=planning_reader(db, ACTOR, env.settings),
        )
    return outcome, router.prompts


async def _page(client, day=MON):
    response = await client.get(f"/v1/life/timeline?date={day}")
    assert response.status_code == 200, response.text
    return response.json()


async def _segments(db):
    return list(await db.scalars(select(ScheduleSegmentRow).where(
        ScheduleSegmentRow.status == "current", ScheduleSegmentRow.actor_id == ACTOR,
    )))


async def test_regular_day_first_person_focus_is_optional_private_and_withdrawable(logged_in):
    env = logged_in
    await _seed()
    await _create_member()
    async with session_scope() as db:
        db.add(AgendaObservationItemRow(
            actor_id=ACTOR, key="draft_note", content={"text": "灯下读到旧稿的开头"},
        ))
    result, prompts = await _outline(env, _request(_item(MON)))
    assert result.state == "ready" and len(prompts) == 1, result
    assert "灯下读到旧稿的开头" in prompts[0] and "day_focus" in prompts[0]
    assert (await _page(env.client))["day_focus"] == FOCUS
    async with _member_client(env) as client:
        await _login(client)
        data = await _page(client)
        assert data.get("day_focus") is None and FOCUS not in str(data) and OTHER not in str(data)
    async with session_scope() as db:
        plan = await db.scalar(select(DayPlanRow))
        assert "内心推演" not in str(plan.outline) and "灯下读到" not in str(plan.outline)
        assert not await db.scalar(select(ActivityRow.id))
        fact = await db.scalar(select(AgendaObservationItemRow))
        fact.enabled = False
    page = await _page(env.client)
    assert not page.get("day_focus") and FOCUS not in str(page) and OTHER not in str(page)


@pytest.mark.parametrize("unavailable", ["expired", "not_yet", "ends_before_plan"])
@pytest.mark.parametrize("autonomous", [False, True])
async def test_out_of_window_author_notes_do_not_poison_an_independent_plan(
    logged_in, monkeypatch, unavailable, autonomous,
):
    from tests.integration.test_timeline_rest import freeze

    env = logged_in
    await _seed()
    moment = timeline.local_minute_instant(MON, 510, ZONE)
    freeze(monkeypatch, moment)
    env = replace(env, settings=replace(env.settings, autonomous_life_enabled=autonomous))
    monkeypatch.setattr("ling.config.get_settings", lambda: env.settings)
    midnight = timeline.local_minute_instant(MON, 0, ZONE)
    async with session_scope() as db:
        db.add(AgendaObservationItemRow(
            actor_id=ACTOR, key="visible_today", content={"text": "可以看这份铅笔稿"},
            valid_from=NOW, valid_until=moment + DAY,
        ))
        db.add(AgendaObservationItemRow(
            actor_id=ACTOR, key="outside", content={"label": "有时效的私人标签", "text": "有时效的正文"},
            valid_from=moment if unavailable == "not_yet" else None,
            valid_until={"expired": NOW, "not_yet": None, "ends_before_plan": midnight}[unavailable],
        ))
    result, prompts = await _outline(env, _request(_item(MON)))
    assert result.state == "ready" and len(prompts) == 1
    assert "可以看这份铅笔稿" in prompts[0]
    page = await _page(env.client)
    assert page["day_focus"] == FOCUS and OTHER in str(page)
    assert "有时效的" not in prompts[0]
    async with session_scope() as db:
        (await db.get_one(AgendaObservationItemRow, (ACTOR, "visible_today"))).enabled = False
    page = await _page(env.client)
    assert not page.get("day_focus") and OTHER not in str(page)


async def _review(payload, *, while_waiting=None, job="morning", day=MON, minute=540):
    async def current(_):
        return True

    class ReadRequest(_StubRouter):
        async def stream(self, config, **kwargs):
            self.request = json.loads(kwargs["messages"][-1].content.rsplit("\n", 1)[1])
            if while_waiting:
                await while_waiting()
            async for part in super().stream(config, **kwargs):
                yield part

    now = timeline.local_minute_instant(day, minute, ZONE)
    router = ReadRequest([json.dumps(payload, ensure_ascii=False)])
    async with session_scope() as db:
        plan = await timeline.load_day_plan(db, actor_id=ACTOR, plan_day=day)
        result = await state_replan.review_day(
            db, actor_id=ACTOR, day=day, now=now, timezone=ZONE, revision=plan.revision,
            job_id=job, page=PagePlanningScope(now, current), router=router, config_reader=_StubConfig(_config()),
        )
        return result, router.request


async def test_review_replaces_the_old_focus_and_its_open_note_together(logged_in):
    await _seed()
    await _outline(logged_in, {"decision": "leave_open", "items": [], "day_focus": FOCUS})
    result, request = await _review(_request(_item(MON), focus="午后再想想那一页的结尾。"))
    assert request["day_focus"] == FOCUS
    assert result == "revised"
    view = await _page(logged_in.client)
    assert view["day_focus"] == "午后再想想那一页的结尾。"
    assert "留空" not in str(view.get("note")) and FOCUS not in str(view)
    result, request = await _review({"decision": "keep", "items": []}, job="keep")
    assert result == "keep" and request["day_focus"] == view["day_focus"]
    assert (await _page(logged_in.client))["day_focus"] == view["day_focus"]


async def test_adding_a_main_item_without_replacement_focus_retires_it(logged_in):
    await _seed()
    await _outline(logged_in, _request(_item(MON)))
    result, _ = await _review({
        "decision": "revise", "items": [_item(MON, 930, 970, "打算看一眼窗外")],
    })
    assert result == "revised"
    view = await _page(logged_in.client)
    assert view["day_focus"] is None and FOCUS not in str(view)
    _, request = await _review({"decision": "keep", "items": []}, job="again")
    assert FOCUS not in str(request)


async def test_owner_edit_removes_focus_but_child_refinement_keeps_it(logged_in):
    from tests.integration.test_life_timeline import _insert_segment

    await _seed()
    result, _ = await _outline(logged_in, _request(_item(MON)))
    async with session_scope() as db:
        root = next(row for row in await _segments(db) if row.title == OTHER)
        root.is_leaf = False
        key, start, end = root.id, root.start_at, root.end_at
    await _insert_segment(result.plan_id, parent_id=key, layer="hour", title="读第一段", start_at=start, end_at=end)
    assert (await _page(logged_in.client))["day_focus"] == FOCUS
    response = await logged_in.client.patch(f"/v1/life/agenda-controls/segments/{key}", json={
        "operation": "correct", "title": "打算学折纸", "revision": 1,
    })
    assert response.status_code == 200, response.text
    assert (await _page(logged_in.client))["day_focus"] is None
    async with session_scope() as db:
        assert FOCUS not in str((await db.get(DayPlanRow, result.plan_id)).outline)


async def test_read_side_verifies_main_content_even_with_same_plan_revision(logged_in):
    await _seed()
    await _outline(logged_in, _request(_item(MON)))
    async with session_scope() as db:
        root = next(row for row in await _segments(db) if row.title == OTHER)
        root.title = "外出观察"
    assert (await _page(logged_in.client))["day_focus"] is None


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("first", ["keep", "leave_open", "revise"])
async def test_first_real_choice_sets_baseline_without_masking_a_later_change(logged_in, monkeypatch, first, strict):
    await _seed()
    env = replace(logged_in, settings=replace(logged_in.settings, autonomous_life_enabled=strict))
    monkeypatch.setattr("ling.config.get_settings", lambda: env.settings)
    await _create(target_start_day=MON, target_end_day=MON, title="去看看老站台", now=NOW)
    async with session_scope() as db:
        db.add(AgendaObservationItemRow(
            actor_id=ACTOR, key="draft", content={"text": "以前没试过的剪纸"},
        ))
    payload = _request(_item(MON)) if first == "revise" else {"decision": first, "items": []}
    outcome, prompts = await _outline(env, payload)
    assert outcome.state == "ready" and prompts[0].count("去看看老站台") == 1
    router = _StubRouter([json.dumps({"decision": "keep", "items": []})])

    async def scan():
        async with session_scope() as db:
            return await state_replan.replan_on_observation_change(
                db, actor_id=ACTOR, now=timeline.local_minute_instant(MON, 540, ZONE),
                router=router, config_reader=_StubConfig(_config()),
            )

    assert await scan() == "unchanged"
    assert not router.prompts
    await _create(
        target_start_day=MON, target_end_day=MON, title="带上车票去看湖",
        source_ref="turn:intent-2", now=NOW,
    )
    assert await scan() == "kept"
    assert await scan() == "unchanged"
    assert len(router.prompts) == 1 and "带上车票去看湖" in router.prompts[0]


async def test_rule_fallback_does_not_seed_and_model_never_replaces_a_pending_claim(logged_in):
    await _seed()
    failed, _ = await _outline(logged_in, {"decision": "need_info", "items": []})
    assert failed.state == "degraded"
    key = {"actor_id": ACTOR, "plan_day": MON}
    async with session_scope() as db:
        assert not await db.get(AgendaObservationCheckpointRow, key)
        db.add(AgendaObservationCheckpointRow(**key, generation=7, pending_stamp="waiting"))
    recovered, _ = await _outline(logged_in, _request(_item(MON)), force=True)
    assert recovered.state == "ready"
    async with session_scope() as db:
        cursor = await db.get(AgendaObservationCheckpointRow, key)
        assert (cursor.generation, cursor.pending_stamp, cursor.stamp) == (7, "waiting", None)


async def test_verified_focus_follows_automatic_edits_and_later_revocation(logged_in, monkeypatch):
    await _seed()
    env = logged_in
    monkeypatch.setattr("ling.config.get_settings", lambda: env.settings)
    await _outline(env, {"decision": "leave_open", "items": [], "day_focus": FOCUS})
    async with session_scope() as db:
        db.add(AgendaObservationItemRow(
            actor_id=ACTOR, key="draft_note", content={"text": "以前没试过的剪纸"},
        ))
    changed = "下午试着剪一棵小树。"
    router = _StubRouter([json.dumps(_request(_item(MON, title="试试剪纸"), focus=changed), ensure_ascii=False)])
    async with session_scope() as db:
        assert await state_replan.replan_on_observation_change(
            db, actor_id=ACTOR, now=timeline.local_minute_instant(MON, 540, ZONE),
            router=router, config_reader=_StubConfig(_config()),
        ) == "revised"
    assert FOCUS in router.prompts[0]
    page = await _page(env.client)
    assert page["day_focus"] == changed and "留空" not in str(page.get("note"))
    async with session_scope() as db:
        (await db.scalar(select(AgendaObservationItemRow))).enabled = False
    assert changed not in str(await _page(env.client))
    _, request = await _review({"decision": "keep", "items": []})
    assert changed not in str(request) and "试试剪纸" not in str(request)


async def test_source_revoked_during_manual_review_cannot_be_written_back(logged_in):
    await _seed()
    async with session_scope() as db:
        db.add(AgendaObservationItemRow(
            actor_id=ACTOR, key="draft_note", content={"text": "旧稿第一段"},
        ))
    old, _ = await _outline(logged_in, {"decision": "leave_open", "items": [], "day_focus": FOCUS})

    async def withdraw():
        async with session_scope() as db:
            (await db.scalar(select(AgendaObservationItemRow))).enabled = False

    result, request = await _review(_request(_item(MON), focus="下午接着整理旧稿。"), while_waiting=withdraw)
    assert result == "stale" and request.get("day_focus") == FOCUS
    page = await _page(logged_in.client)
    assert not page.get("day_focus") and "留空" not in str(page.get("note"))
    async with session_scope() as db:
        plan = await db.get(DayPlanRow, old.plan_id)
        assert plan.revision == 1 and all(r.title != OTHER for r in await _segments(db))


async def test_moving_a_reservation_invalidates_the_day_focus_but_a_point_reminder_does_not(logged_in):
    from tests.integration.test_reservation_changes import add, at, move

    client = logged_in.client
    await _seed()
    cid = await add(client, at(16), 45)
    focus = "下午四点前合上书。"
    result, prompts = await _outline(logged_in, _request(_item(MON), focus=focus))
    assert result.state == "ready" and len(prompts) == 1
    assert (await _page(client))["day_focus"] == focus
    await add(client, at(15), 0)
    assert (await _page(client))["day_focus"] == focus
    assert (await move(client, cid, at(16), at(18))).status_code == 200
    page = await _page(client)
    assert not page.get("day_focus") and focus not in str(page)
    assert OTHER in str(page)


async def _school(env, *, start=600):
    return await apply(env.client, save(
        slot("lab", start, 720, title=LAB, weekdays=[0], location=ADDRESS, preparation_minutes=40),
        title="青峦校历", category="school", week_start=MON.isoformat(), source="不得外传的通知",
    ))


@pytest.mark.parametrize("previous", [False, True])
async def test_calendar_preparation_on_same_or_previous_day_is_a_choice_not_attendance(logged_in, previous):
    env = logged_in
    await _seed()
    schedule = await _school(env)
    day = MON - DAY if previous else MON
    start = 1110 if previous else 560
    proposal = _request(
        _item(day, start, start + 15, title="准备纸笔", prepare_for="c1"),
        _item(day, 910, 945),
    )
    result, prompts = await _outline(env, proposal, day=day)
    assert result.state == "ready" and result.calls == 1, result
    [prompt] = prompts
    assert "prepare_for" in prompt and "09:20:00+08:00" in prompt
    assert prompt.count('"category": "school"') == 1 and '"teaching_week": 1' in prompt
    assert all(v not in prompt for v in (LAB, ADDRESS, "青峦校历", "不得外传的通知", schedule["id"]))
    async with session_scope() as db:
        rows = await _segments(db)
        prep, = [r for r in rows if r.title == "准备纸笔"]
        assert prep.is_leaf and not prep.anchor_kind and prep.visibility == "actor_private"
        assert await valid_preparation(
            db, actor_id=ACTOR, window_start=prep.start_at, window_end=prep.end_at, refs=prep.source_event_ids,
        )
        assert not await db.scalar(select(ActivityRow.id))
    assert (await _page(env.client, day))["day_focus"] == FOCUS
    await apply(env.client, adjust(schedule, "skip", slot_id="lab"))
    async with session_scope() as db:
        rows = await _segments(db)
        assert OTHER in {r.title for r in rows} and "准备纸笔" not in {r.title for r in rows}
    assert not (await _page(env.client, day)).get("day_focus")


async def test_holiday_does_not_cancel_second_job_or_invent_an_arrival(logged_in):
    env = logged_in
    await _seed()
    school = await _school(env)
    await apply(env.client, adjust(school, "holiday", scope="organization"))
    await apply(env.client, save(slot("bookshop", 930, 1050, title="私人书店地址")))
    result, prompts = await _outline(env, _request(_item(MON)))
    assert result.state == "ready" and result.calls == 1, result
    [prompt] = prompts
    assert '"action": "holiday"' in prompt and '"category": "work"' in prompt
    assert "私人书店地址" not in prompt and "09:20:00" not in prompt
    async with session_scope() as db:
        assert len([r for r in await _segments(db) if r.anchor_kind == "commitment"]) == 1
        assert not await db.scalar(select(ActivityRow.id))


@pytest.mark.parametrize("bad", ["c9", "after", "blank", "long", "wrong_type"])
async def test_invented_condition_wrong_window_or_invalid_focus_does_not_become_a_plan(logged_in, bad):
    await _seed()
    await _school(logged_in)
    start = 790 if bad == "after" else 560
    ref = {"c9": "c9", "blank": None}.get(bad, "c1")
    focus = {"long": "慢" * 121, "wrong_type": 7}.get(bad, FOCUS)
    outcome, _ = await _outline(logged_in, _request(_item(MON, start, start + 20, prepare_for=ref), focus=focus))
    assert outcome.state == "degraded" and outcome.reason_code == "outline_invalid"
    async with session_scope() as db:
        assert not any(s.title == OTHER for s in await _segments(db))
        assert not (await db.scalar(select(DayPlanRow))).outline


@pytest.mark.parametrize(("choice", "code"), [
    ("keep", "intentional_keep"), ("leave_open", "intentional_leave_open"),
    ("need_info", "agenda_observation_incomplete"),
])
async def test_no_new_choices_preserve_the_existing_plan(logged_in, choice, code):
    await _seed()
    prior, _ = await _outline(logged_in, _request(_item(MON)))
    assert prior.state == "ready"
    after, _ = await _outline(logged_in, {"decision": choice, "items": []}, force=True)
    assert after.state == "unchanged" and after.reason_code == code and after.revision == prior.revision
    page = await _page(logged_in.client)
    assert page["day_focus"] == FOCUS and OTHER in str(page)


async def test_first_outline_cannot_overwrite_a_shift_accepted_during_model_call(logged_in):
    await _seed()

    async def external():
        await _school(logged_in)

    result, _ = await _outline(logged_in, _request(_item(MON, 630, 655)), while_waiting=external)
    assert result.state == "busy" and result.reason_code == "stale_revision", result
    async with session_scope() as db:
        assert not await _segments(db)
    retry, _ = await _outline(logged_in, _request(_item(MON)))
    assert retry.state == "ready"
    async with session_scope() as db:
        assert len([s for s in await _segments(db) if s.anchor_kind == "commitment"]) == 1


@pytest.mark.parametrize("choice", ["keep", "leave_open", "need_info"])
async def test_first_empty_day_has_its_own_explanation(logged_in, choice):
    await _seed()
    payload = {"decision": choice, "items": []}
    if choice == "leave_open":
        payload["day_focus"] = FOCUS
    outcome, prompts = await _outline(logged_in, payload)
    assert len(prompts) == 1
    page = await _page(logged_in.client)
    if choice == "need_info":
        assert outcome.state == "degraded"
        assert "信息" in page["reason_explanation"] and not page["day_focus"]
    else:
        assert outcome.state == "ready" and outcome.reason_code == f"intentional_{choice}"
        assert ("留空" if choice == "leave_open" else "沿用") in page["note"]
        assert page["day_focus"] == payload.get("day_focus")
