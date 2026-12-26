"""One private observation must not turn into content for another activity or audience."""

import json
from dataclasses import replace
from datetime import datetime, timedelta
from io import BytesIO

import pytest
from PIL import Image
from sqlalchemy import func, select

from ling.contracts import computer_use as c
from ling.domains.desktop import computer_use as cu
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, Message, OutboxEvent, SelfExperienceRow, utcnow
from ling.kernel import activity_computer, computer_readings, independent_activity
from tests.integration.test_activity_continuity import new_activity
from tests.integration.test_computer_activity import CHOOSE, Planner, choose, deliver, get
from tests.integration.test_computer_activity import same_worker_instance as same_worker_instance
from tests.integration.test_computer_companion import allow_test_vision
from tests.integration.test_computer_use import ROOT
from tests.integration.test_computer_use import wire as wire

DISPLAY = "东岸渡口公告：渡船暂停至周三"
IDEA = "西岸是否也停航还需要查"
OTHER = "不属于选中条目的临时清单"
REFLECT = {"kind": "reflect", "target_ref": "announcement", "field": "value"}
WITH_THOUGHT = {**REFLECT, "with_thought": True}
CHOICE = {**CHOOSE, "goal": "看看两岸的公告"}


class Resume(Planner):
    async def stream(self, cfg, **kwargs):
        assert not kwargs["allow_fallback"]
        target = kwargs["pinned_target"]
        assert target.profile == "life.action"
        async for chunk, outcome in super().stream(cfg, **kwargs):
            outcome.target = target
            yield chunk, outcome


async def private_step(wire, aid, decision, *, rev=1, **kwargs):
    planner = Resume(decision, **kwargs)
    await independent_activity.step(
        wire.env.settings, planner, activity_id=aid, revision=rev, clock=utcnow
    )
    return planner.menus


async def reading(
    wire,
    *,
    choice=WITH_THOUGHT,
    remember=True,
    vision=False,
    mode="read",
    truncated=False,
    note=None,
):
    wire.http.headers["Accept"] = c.V2_MEDIA
    await wire.close()
    wire.scope = dict(
        scope_ref="map", kind="window", label="图纸", actions=["invoke"], pixels=vision
    )
    await wire.connect()
    end = (utcnow() + timedelta(days=2)).isoformat() if remember else None
    model = (await wire.status())["vision_model"]["key"] if vision else None
    await wire.grant(mode=mode, purposes=["life"], remember_until=end, vision_model=model)
    aid = await new_activity(wire.env)
    await choose(wire, aid, decision=CHOICE)
    run = (await get(aid)).checkpoint["computer_pending"]["run_id"]
    wire.env.app.state.router.choices = [choice, {"thought": IDEA} if note is None else note]
    watch = await wire.watch()
    assert watch["mode"] == mode
    await wire.send(
        wire.observation(
            watch,
            truncated=truncated,
            targets=[
                dict(
                    target_ref="announcement",
                    state_ref="seen",
                    role="Text",
                    name="岸边公告",
                    value=DISPLAY,
                    actions=[],
                ),
                dict(target_ref="other", state_ref="else", role="Text", name=OTHER, actions=[]),
            ],
        )
    )
    await wire.recv("unwatch")
    return aid, run


@pytest.mark.parametrize("native", [False, True])
async def test_selected_fact_only_for_same_step_and_same_authorized_recipient(wire, native):
    aid, rid = await reading(wire)
    await deliver(rid)
    async with session_scope() as db:
        run = await db.get_one(cu.Run, rid)
        assert run.outcome == "explored" and run.sealed and run.reason == "reflected", run.reason
        plain = cu.unseal(wire.env.app.state.secret_box, run)
        assert plain["observed"] == DISPLAY and plain["thought"] == IDEA
        assert OTHER not in str(plain)
        row = await db.get_one(ActivityRow, aid)
        for text in (DISPLAY, IDEA, OTHER):
            assert text not in str(run.__dict__) + str(row.__dict__) + str(await wire.status())
    await wire.grant("grant_b", mode="read", purposes=["life"])
    await wire.grant("grant_c", mode="read", purposes=["manual"])
    decision = {**CHOICE, "goal": "再去看看西岸的公告"} if native else {"action": "finish"}
    menus = await private_step(wire, aid, decision, native=native)
    assert len(menus) == 1
    assert menus[0]["工具"] == ["computer_use"]
    assert [s["scope_ref"] for s in menus[0]["电脑自用范围"]] == ["grant_a"]
    assert DISPLAY in str(menus) and IDEA in str(menus) and OTHER not in str(menus)
    row = await get(aid)
    if native:
        async with session_scope() as db:
            new = await db.get_one(cu.Run, row.checkpoint["computer_pending"]["run_id"])
            assert new.binding["reading_id"] == rid
            assert new.expires_at and new.grant_id == "grant_a"
        wire.env.app.state.router.choices = [dict(kind="finish")]
        watch = await wire.watch()
        await wire.send(
            wire.observation(
                watch,
                targets=[
                    dict(target_ref="again", state_ref="now", role="Text", name="现场", actions=[])
                ],
            )
        )
        await wire.recv("unwatch")
        await deliver(new.id)
        assert DISPLAY in str(await private_step(wire, aid, {"action": "finish"}, rev=2))
    assert (await get(aid)).state == "completed"
    async with session_scope() as db:
        event = await db.scalar(
            select(SelfExperienceRow).where(SelfExperienceRow.dedupe_key == f"activity:{aid}")
        )
        assert event
        out = str(event.__dict__) + str(list(await db.scalars(select(OutboxEvent.payload))))
        for text in (DISPLAY, IDEA, OTHER):
            assert text not in out
        assert not await db.scalar(select(Message.id).limit(1))


@pytest.mark.parametrize("reason", ["none", "unknown_target", "extra", "invalid_field"])
async def test_model_cannot_invent_a_saved_quote_or_self_authorize_retention(wire, reason):
    choice = dict(REFLECT)
    if reason == "unknown_target":
        choice["target_ref"] = "missing"
    if reason == "extra":
        choice["quote"] = "不存在的原话"
    if reason == "invalid_field":
        choice["field"] = "runtime_id"
    _, rid = await reading(wire, choice=choice, remember=reason != "none")
    async with session_scope() as db:
        run = await db.get_one(cu.Run, rid)
        assert run.state == "paused" and not run.evidence.get("reading_until")
        assert not cu.unseal(wire.env.app.state.secret_box, run).get("observed")


@pytest.mark.parametrize("during", ["withdraw", "other_grant", "search", "decline"])
async def test_late_reply_or_cross_audience_action_cannot_use_reading(wire, during):
    aid, rid = await reading(wire)
    await deliver(rid)
    await wire.grant("grant_b", mode="read", purposes=["life"])

    async def remove():
        assert (await wire.http.delete(ROOT + "/grants/grant_a")).status_code == 204

    proposed = {
        "withdraw": CHOICE,
        "other_grant": {**CHOICE, "scope_ref": "grant_b", "goal": DISPLAY},
        "search": {"action": "search", "query": DISPLAY},
        "decline": {"action": "stop"},
    }
    await private_step(wire, aid, proposed[during], during=remove if during == "withdraw" else None)
    async with session_scope() as db:
        assert await db.scalar(select(func.count()).select_from(cu.Run)) == 1
        row = await db.get_one(ActivityRow, aid)
        assert DISPLAY not in str(row.__dict__)
        if during == "withdraw":
            assert not (await db.get_one(cu.Run, rid)).sealed
            assert not await computer_readings.recall(db, wire.env.settings, row, utcnow())
            assert row.state == "paused"


async def test_revisit_next_day_only_until_authorized_expiry(wire):
    aid, rid = await reading(wire)
    await deliver(rid)
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        note = await computer_readings.recall(
            db, wire.env.settings, row, utcnow() + timedelta(days=1)
        )
        assert note and note.observed == DISPLAY
        assert not await computer_readings.recall(db, wire.env.settings, row, note.expires)
        await activity_computer.reconcile(db, wire.env.settings, note.expires)
        assert not (await db.get_one(cu.Run, rid)).sealed


@pytest.mark.parametrize("invalid", ["grant", "pair", "restore", "swap"])
async def test_prior_record_never_reappears_after_its_source_changes(wire, invalid):
    aid, rid = await reading(wire)
    await deliver(rid)
    if invalid == "grant":
        await wire.grant(mode="read", purposes=["life"], expected_revision=1)
    elif invalid == "pair":
        assert (
            await wire.http.put("/v1/desktop/pair", json={"name": "另一设备"})
        ).status_code == 200
    elif invalid == "restore":
        from ling.domains.desktop.recovery import quarantine

        async with session_scope() as db:
            await quarantine(db)
    else:
        async with session_scope() as db:
            run = await db.get_one(cu.Run, rid)
            box = wire.env.app.state.secret_box
            material = cu.unseal(box, run)
            material["source"][0] = "another"
            import json

            run.sealed = box.encrypt(json.dumps(material))
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        assert not await computer_readings.recall(db, wire.env.settings, row, utcnow())
        if invalid != "swap":
            assert not (await db.get_one(cu.Run, rid)).sealed


async def test_reschedule_and_choose_after_midnight(wire):
    aid, rid = await reading(wire)
    await deliver(rid)
    due = utcnow() + timedelta(days=1)
    response = await wire.http.patch(
        f"/v1/activity/{aid}/schedule", json={"not_before": due.isoformat()}
    )
    assert response.is_success, response.text
    row = await get(aid)
    assert row.state == "running" and row.checkpoint["observation"]["run_id"] == rid
    plan = Resume({"action": "finish"})
    await independent_activity.step(
        wire.env.settings,
        plan,
        activity_id=aid,
        revision=row.checkpoint["step"],
        clock=lambda: due - timedelta(minutes=2),
    )
    assert not plan.menus
    await independent_activity.step(
        wire.env.settings,
        plan,
        activity_id=aid,
        revision=row.checkpoint["step"],
        clock=lambda: due + timedelta(minutes=2),
    )
    assert len(plan.menus) == 1 and DISPLAY in str(plan.menus[0])
    context = plan.menus[0]
    opened = datetime.fromisoformat(context["提出目的的时间"])
    current = datetime.fromisoformat(context["当前时间"])
    selected = context["本次活动中选留的电脑观察"]
    received = datetime.fromisoformat(selected["收到界面文字的时间"])
    assert context["已完成的查看日期"] == [received.date().isoformat()]
    assert datetime.fromisoformat(context["已经等到的活动恢复时间"]) == due
    assert opened <= received < due <= current
    assert opened.tzinfo == current.tzinfo == received.tzinfo
    assert current.date() > opened.date()
    assert context["日期参照"] == {
        "目的提出当天": opened.date().isoformat(),
        "当时说的明天": (opened.date() + timedelta(days=1)).isoformat(),
        "现在的今天": current.date().isoformat(),
    }
    assert rid not in str(context)
    assert (await get(aid)).state == "completed"


@pytest.mark.parametrize("case", ["disabled", "request_only", "other_activity", "window"])
async def test_observation_is_bound_to_current_private_source_and_memory_policy(wire, case):
    from tests.integration.test_life_model_routing import publish

    aid, rid = await reading(wire)
    await deliver(rid)
    if case == "disabled":
        await publish(wire.http, {"memory": {"max_injected_memories": 0}})
    if case == "request_only":
        await publish(wire.http, {"memory": {"gist_mode": "active"}})
    if case == "other_activity":
        from ling import worker
        from ling.domains.intent.service import IntentService

        async with session_scope() as db:
            item = await IntentService(db, actor_id=wire.env.settings.actor_id).propose(
                kind="act",
                goal="对照另外一条航线",
                source_kind="event",
                source_ref="second-activity",
                visibility="actor_private",
            )
        assert item
        await worker.handle_intent_tick({})
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        if case == "other_activity":
            second = await db.scalar(
                select(ActivityRow).where(ActivityRow.intent_id == item.intent_id)
            )
            assert second and second.id != aid
            second.state, second.checkpoint = row.state, dict(row.checkpoint)
            row = second
        elif case == "window":
            row.visibility = "window_private"
        assert not await computer_readings.recall(db, wire.env.settings, row, utcnow())


async def test_no_retention_from_legacy_api_or_manual_scope(wire):
    await wire.close()
    wire.scope = dict(scope_ref="lake", kind="window", label="行程", actions=["invoke"])
    await wire.connect()
    end = utcnow() + timedelta(days=1)
    body = dict(
        expected_revision=0,
        scope_ref="lake",
        mode="read",
        action_model=(await wire.status())["action_model"]["key"],
        remember_until=end.isoformat(),
        purposes=["life"],
    )

    async def put(**kwargs):
        return await wire.http.put(ROOT + "/grants/grant_a", json={**body, **kwargs})

    assert not (await put()).is_success
    wire.http.headers["Accept"] = c.V2_MEDIA
    assert not (await put(purposes=["manual"])).is_success
    assert not (await put(expires_at=(end - timedelta(minutes=5)).isoformat())).is_success
    assert not (await put(remember_until=utcnow().isoformat())).is_success
    assert (await put()).is_success
    wire.http.headers["Accept"] = "application/json"
    assert (await wire.status())["grants"][0]["reason"] == "needs_v2"
    assert not (await put(remember_until=None, expected_revision=1)).is_success


def notice(wire, watch, **kwargs):
    return wire.observation(
        watch,
        targets=[
            dict(
                target_ref="announcement",
                state_ref="current",
                role="Text",
                name="新公告",
                value="现场控件",
                actions=[],
            )
        ],
        **kwargs,
    )


@pytest.mark.parametrize("action", ["observe", "reflect"])
async def test_goal_derived_from_private_reading_stays_with_action_profile(
    wire, monkeypatch, action
):
    allow_test_vision(monkeypatch)
    aid, rid = await reading(wire, vision=True)
    await deliver(rid)
    menu = (await private_step(wire, aid, {**CHOICE, "goal": IDEA}))[0]
    row = await get(aid)
    second = row.checkpoint["computer_pending"]["run_id"]
    router = wire.env.app.state.router
    router.choices = [REFLECT if action == "reflect" else {"kind": "observe"}]
    watch = await wire.watch()
    assert not watch["pixels"]
    await wire.send(notice(wire, watch))
    await wire.recv("unwatch")
    request = router.requests[-1]
    assert request["pinned_target"].profile == cu.ACTION
    assert IDEA in request["messages"][-1].content
    async with session_scope() as db:
        run = await db.get_one(cu.Run, second)
        if action == "observe":
            assert run.state == "paused" and run.reason == "model_failed"
        else:
            old = await db.get_one(cu.Run, rid)
            assert run.reason == "reflected"
            assert run.evidence["reading_until"] <= old.evidence["reading_until"]
    assert "按需看图" not in menu["电脑自用范围"][0]["用途"]
    assert "observe" not in request["messages"][-1].content


@pytest.mark.parametrize("return_to_controls", [False, True])
async def test_vision_cannot_write_thought_but_can_return_to_controls(
    wire, monkeypatch, return_to_controls
):
    allow_test_vision(monkeypatch)
    aid, rid = await reading(wire, vision=True, choice={"kind": "observe"})
    router = wire.env.app.state.router
    watch = await wire.watch()
    assert watch["pixels"]
    router.choices = (
        [{"kind": "controls"}, WITH_THOUGHT, {"thought": IDEA}]
        if return_to_controls
        else [WITH_THOUGHT]
    )
    buf = BytesIO()
    Image.new("RGB", (12, 8), "#132a2f").save(buf, format="PNG")
    data = buf.getvalue()
    frame = dict(frame_id="lake", format="png", width=12, height=8, byte_length=len(data))
    await wire.send(notice(wire, watch, frame=frame))
    await wire.sent.put({"type": "websocket.receive", "bytes": b"lake\n" + data})
    await wire.recv("unwatch")
    visual = router.requests[-1]
    assert visual["pinned_target"].profile == cu.VISION
    if return_to_controls:
        reread = await wire.watch()
        assert not reread["pixels"]
        await wire.send(notice(wire, reread))
        await wire.recv("unwatch")
        assert router.requests[-1]["pinned_target"].profile == cu.ACTION
        assert not router.requests[-1]["messages"][-1].images
    async with session_scope() as db:
        run = await db.get_one(cu.Run, rid)
        if return_to_controls:
            assert run.reason == "reflected"
            saved = cu.unseal(wire.env.app.state.secret_box, run)
            assert saved["observed"] == "现场控件" and saved["thought"] == IDEA
        else:
            assert run.state == "paused" and not run.evidence.get("reading_until")
    assert "reflect" not in visual["messages"][-1].content


async def test_record_keeps_time_of_arrival_distinct_from_time_of_selection(wire):
    called = []

    async def select():
        called.append(utcnow())
        return REFLECT

    aid, rid = await reading(wire, choice=select, truncated=True)
    await deliver(rid)
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        note = await computer_readings.recall(db, wire.env.settings, row, utcnow())
        assert note
        data = note.render()
        assert data["当时未读全控件或文字"] is True
        assert (
            datetime.fromisoformat(data["收到界面文字的时间"])
            <= called[0]
            <= datetime.fromisoformat(data["选留时间"])
        )
        # An older retained note has a recording timestamp but no receipt time.
        run = await db.get_one(cu.Run, rid)
        box = wire.env.app.state.secret_box
        raw = cu.unseal(box, run)
        raw.pop("received_at")
        raw.pop("truncated")
        raw.pop("thought_source", None)
        raw["thought"] = "来源不明的旧想法"

        run.sealed = box.encrypt(json.dumps(raw))
        await db.flush()
        old = await computer_readings.recall(db, wire.env.settings, row, utcnow())
        assert old and old.render()["选留时间"] == data["选留时间"]
        assert old.observed == DISPLAY and old.thought is None
        when = utcnow()
        assert "已完成的查看日期" not in old.progress(when, when, available=False)
        assert (
            "收到界面文字的时间" not in old.render() and "当时未读全控件或文字" not in old.render()
        )


@pytest.mark.parametrize("native", [False, True])
async def test_life_planner_sees_what_each_source_can_offer_before_choosing(wire, native):
    wire.http.headers["Accept"] = c.V2_MEDIA
    await wire.close()
    wire.scope = dict(scope_ref="notice", kind="window", label="图书馆", actions=[], pixels=False)
    await wire.connect()
    await wire.grant(
        mode="read", purposes=["life"], remember_until=(utcnow() + timedelta(days=1)).isoformat()
    )
    await wire.grant("grant_b", mode="read", purposes=["life"])
    await wire.grant("grant_c", mode="read", purposes=["manual"])
    aid = await new_activity(wire.env)
    menus = await choose(wire, aid, decision=CHOICE, native=native)
    choices = menus[0]["电脑自用范围"]
    assert {choice["scope_ref"] for choice in choices} == {"grant_a", "grant_b"}
    assert {choice["scope_ref"] for choice in choices if "选留" in choice["用途"]} == {"grant_a"}
    assert {"search", "computer_use"} <= set(menus[0]["工具"])
    sources = menus[0]["资料来源"]
    assert "知识库" in sources["search"] and "当前" in sources["computer_use"]
    assert (await get(aid)).checkpoint["computer_pending"]


@pytest.mark.parametrize("check", ["explore", "review"])
async def test_revisit_compares_only_the_prior_excerpt_and_new_controls(wire, check):
    aid, rid = await reading(wire, truncated=True)
    await deliver(rid)
    await private_step(wire, aid, {**CHOICE, "check": check, "goal": "复查现在有什么变化"})
    row = await get(aid)
    second = row.checkpoint["computer_pending"]["run_id"]
    router = wire.env.app.state.router
    router.choices = [REFLECT if check == "explore" else {"kind": "yield"}]
    watch = await wire.watch()
    await wire.send(notice(wire, watch))
    await wire.recv("unwatch")
    last = router.requests[-1]
    assert last["pinned_target"].profile == cu.ACTION and not last["allow_fallback"]
    data = json.loads(last["messages"][-1].content)
    assert all(t not in str(data) for t in (IDEA, OTHER, rid))
    assert DISPLAY not in str(data["控件"]) and "现场控件" in str(data["控件"])
    if check == "review":
        assert DISPLAY not in str(data)
        return
    earlier = data["上次选留的原文，仅供对照"]
    assert DISPLAY in str(earlier) and earlier["当时未读全控件或文字"] is True
    assert not {"target_ref", "actions", "state_ref"}.intersection(earlier)
    first = datetime.fromisoformat(earlier["收到界面文字的时间"])
    now = datetime.fromisoformat(data["本次收到界面文字的时间"])
    assert first <= now and first.tzinfo == now.tzinfo
    async with session_scope() as db:
        run = await db.get_one(cu.Run, second)
        record = cu.unseal(wire.env.app.state.secret_box, run)
        assert record["observed"] == "现场控件" and DISPLAY not in str(record)
        assert run.binding["reading_id"] == rid


async def test_unselected_control_cannot_be_retained_in_a_free_text_thought(wire):
    _, rid = await reading(wire, choice={**REFLECT, "thought": "临时清单上还有两件事"})
    async with session_scope() as db:
        run = await db.get_one(cu.Run, rid)
        assert run.state == "paused" and run.reason == "model_failed"
        assert not run.evidence.get("reading_until")


@pytest.mark.parametrize("ask", [False, True])
async def test_optional_thought_sees_only_the_selected_text(wire, ask):
    aid, rid = await reading(wire, choice=WITH_THOUGHT if ask else REFLECT)
    calls = wire.env.app.state.router.requests
    assert len(calls) == (2 if ask else 1)
    if ask:
        first, isolated = calls
        assert isolated["pinned_target"] == first["pinned_target"]
        assert not isolated.get("tools") and not isolated["allow_fallback"]
        assert all(not m.images for m in isolated["messages"])
        text = str(isolated["messages"])
        assert DISPLAY in text and "未读全" not in text
        assert all(
            s not in text for s in (OTHER, "岸边公告", CHOICE["goal"], "announcement", rid, aid)
        )
    async with session_scope() as db:
        run = await db.get_one(cu.Run, rid)
        assert run.reason == "reflected"
        saved = cu.unseal(wire.env.app.state.secret_box, run)
        assert saved["observed"] == DISPLAY
        assert saved["thought"] == (IDEA if ask else None)


@pytest.mark.parametrize(
    "note",
    [
        {"thought": "想法", "observed": "伪造的原文"},
        {"thought": None},
        {"kind": "invoke", "target_ref": "other"},
    ],
)
async def test_thought_may_be_absent_but_never_changes_the_selected_fact_or_acts(wire, note):
    _, rid = await reading(wire, note=note)
    assert len(wire.env.app.state.router.requests) == 2
    async with session_scope() as db:
        run = await db.get_one(cu.Run, rid)
        assert run.reason == "reflected" and "op_id" not in run.evidence
        saved = cu.unseal(wire.env.app.state.secret_box, run)
        assert saved["observed"] == DISPLAY and saved["thought"] is None


async def test_comparing_selected_excerpts_does_not_relay_the_old_thought_or_current_neighbors(
    wire,
):
    aid, rid = await reading(wire)
    await deliver(rid)
    await private_step(wire, aid, {**CHOICE, "goal": "核对新公告有没有变化"})
    router = wire.env.app.state.router
    router.choices = [WITH_THOUGHT, {"thought": "公告有改动"}]
    watch = await wire.watch()
    msg = notice(wire, watch)
    msg["targets"].append(
        dict(target_ref="side", state_ref="s", role="Text", name="借书时间已改", actions=[])
    )
    await wire.send(msg)
    await wire.recv("unwatch")
    last = router.requests[-1]
    assert len(router.requests) == 4 and not last.get("tools")
    assert last["pinned_target"] == router.requests[0]["pinned_target"]
    body = str(last["messages"])
    assert all(
        s not in body for s in (OTHER, IDEA, "借书时间已改", "核对新公告有没有变化", "新公告", rid)
    )
    assert DISPLAY in body and "现场控件" in body


@pytest.mark.parametrize("field", ["name", "value"])
async def test_exploration_offers_only_fields_present_in_this_reading(wire, field):
    aid, rid = await reading(wire)
    await deliver(rid)
    await private_step(wire, aid, CHOICE)
    next_run = (await get(aid)).checkpoint["computer_pending"]["run_id"]
    router = wire.env.app.state.router
    router.choices = [{**REFLECT, "field": field}]
    data = notice(wire, await wire.watch())
    item = data["targets"][0]
    item["value"] = item["name"] = ""
    item[field] = "图书室周末照常开放"
    await wire.send(data)
    await wire.recv("unwatch")
    payload = json.loads(router.requests[-1]["messages"][-1].content)
    form = next(a for a in payload["动作"] if a.startswith("reflect"))
    assert f'"field":"{field}"' in form
    async with session_scope() as db:
        record = cu.unseal(wire.env.app.state.secret_box, await db.get_one(cu.Run, next_run))
        assert record["observed"] == item[field] and record["field"] == field


async def revisit(wire, aid, revision, text):
    menus = await private_step(wire, aid, CHOICE, rev=revision)
    run_id = (await get(aid)).checkpoint["computer_pending"]["run_id"]
    wire.env.app.state.router.choices = [REFLECT]
    msg = notice(wire, await wire.watch())
    msg["targets"][0]["value"] = text
    await wire.send(msg)
    await wire.recv("unwatch")
    await deliver(run_id)
    return menus[0], run_id


async def test_reconsider_uses_a_direct_comparison_without_forcing_an_end_or_retaining_history(
    wire,
):
    aid, first = await reading(wire)
    await deliver(first)
    second_text, third_text = "东岸已有试航", "东岸恢复通航"
    _, second = await revisit(wire, aid, 1, second_text)
    decision, third = await revisit(wire, aid, 2, third_text)
    assert DISPLAY in str(decision) and second_text in str(decision)
    pair = decision["本次活动中选留的电脑观察"]
    assert decision["已完成的查看日期"] == [
        pair[key]["收到界面文字的时间"].split("T")[0] for key in ("较早一次", "最近一次")
    ]
    assert "computer_use" in decision["工具"]
    assert all(x not in str(decision) for x in (first, second, IDEA, OTHER, third_text))
    final = (await private_step(wire, aid, {"action": "finish"}, rev=3))[0]
    assert second_text in str(final) and third_text in str(final)
    assert all(x not in str(final) for x in (DISPLAY, IDEA, OTHER, first, second, third))
    assert (await get(aid)).state == "completed"


@pytest.mark.parametrize("case", ["one", "substitute", "legacy"])
async def test_prior_excerpt_is_never_added_from_an_unverified_link_or_beyond_budget(wire, case):
    from tests.integration.test_life_model_routing import publish

    aid, first = await reading(wire)
    await deliver(first)
    _, second = await revisit(wire, aid, 1, "新通知已发布")
    if case == "one":
        await publish(wire.http, {"memory": {"max_injected_memories": 1}})
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        latest = await db.get_one(cu.Run, second)
        if case != "one":
            box = wire.env.app.state.secret_box
            raw = cu.unseal(box, latest)
            assert raw.pop("compared_to") == first
            if case == "substitute":
                raw["compared_to"] = "not-the-original"
            latest.sealed = box.encrypt(json.dumps(raw))
            await db.flush()
        note = await computer_readings.recall(db, wire.env.settings, row, utcnow())
        if case == "substitute":
            assert not note
        else:
            assert note and note.observed == "新通知已发布" and not note.previous


async def test_two_views_in_one_local_day_do_not_imply_a_second_day_or_an_available_device(wire):
    aid, first = await reading(wire)
    await deliver(first)
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        note = await computer_readings.recall(db, wire.env.settings, row, utcnow())
        assert note
    # UTC midnight lies between these receipts, local midnight does not.
    now = datetime.fromisoformat("2030-02-01T11:00:00+08:00")
    before = replace(note, received_at="2030-01-31T23:30:00+00:00")
    after = replace(note, received_at="2030-02-01T02:30:00+00:00", previous=before)
    progress = after.progress(now, now - timedelta(days=1), available=False)
    assert progress["已完成的查看日期"] == ["2030-02-01", "2030-02-01"]
    assert progress["日期参照"]["目的提出当天"] == "2030-01-31"
    assert "computer_use" not in str(progress)
    assert "postpone" in str(progress)


async def test_self_scheduled_revisit_keeps_the_reading_until_due_without_contacting_early(wire):
    aid, rid = await reading(wire)
    await deliver(rid)
    due = utcnow() + timedelta(days=1)
    (menu,) = await private_step(wire, aid, {"action": "postpone", "not_before": due.isoformat()})
    assert "postpone" in menu["现在要决定的事"]
    assert "已经等到的活动恢复时间" not in menu
    row = await get(aid)
    assert row.state == "running" and "computer_pending" not in row.checkpoint
    assert datetime.fromisoformat(row.checkpoint["not_before"]) == due
    assert not await private_step(wire, aid, CHOICE, rev=row.checkpoint["step"])
    plan = Resume({"action": "finish"})
    await independent_activity.step(
        wire.env.settings, plan, activity_id=aid, revision=row.checkpoint["step"], clock=lambda: due
    )
    assert len(plan.menus) == 1 and DISPLAY in str(plan.menus[0])
    assert datetime.fromisoformat(plan.menus[0]["已经等到的活动恢复时间"]) == due
    assert (await get(aid)).state == "completed"
