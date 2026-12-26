"""Synthetic fortnight through life.tick and the real outbox/model-call boundary."""

import json
import os
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from ling import worker
from ling.api.routes import activity_continuity
from ling.domains.agenda.observation import estimate_fact_tokens
from ling.domains.agenda.service import AgendaService
from ling.domains.agenda.timeline import plan_day_window
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, DayPlanRow, Message, OutboxEvent, SelfExperienceRow
from ling.kernel import life_boundary
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from ling.settings.user_preferences import save_user_timezone
from tests.integration.test_persona_profiles import _activate, _draft, _publish, _save
from tests.integration.test_solitude import _desk
from tests.integration.test_solitude import route as route  # noqa: F401

pytestmark = pytest.mark.w0_web
FIRST = date(2030, 1, 4)
ZONES = ("Asia/Shanghai", "America/Los_Angeles")
MOTIVES = "/v1/life/motives"
PAUSE = "/v1/life/observations/autonomous-pause"
RAIN = "想试试画出雨棚下那些不规则的白点。"
EDITED_RAIN = "只画雨棚边最暗的两三个点，不用补整条街。"
BRIDGE = "想给木桥的旧稿试另外一种结尾。"
DRAFT_NOTE = "这个故事只留下一个安静的开头。"


def local(day, zone, hour, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZoneInfo(zone)).astimezone(UTC)


async def ready_day(settings, logged_in, day, zone):
    before, until = plan_day_window(day, zone)
    plan_id = f"life-phase2-{day}"
    async with session_scope() as db:
        await save_user_timezone(db, subject_id=logged_in.subject_id, raw=zone)
        await AgendaService(db, actor_id=settings.actor_id).set_routine(
            timezone=zone, wake_minute=8*60, rest_minute=22*60,
        )
        db.add(DayPlanRow(
            id=plan_id, actor_id=settings.actor_id, plan_day=day, timezone=zone,
            window_start_at=before, window_end_at=until, state="ready", revision=1,
        ))
    return plan_id


async def persona(client, wording):
    path, draft = await _draft(client, display_name="合成角色")
    draft = await _save(client, path, draft, [
        {"id": "how-to-notice", "text": wording, "purposes": ["agenda"]},
    ])
    await _activate(client, await _publish(client, path, draft))


async def effects():
    async with session_scope() as db:
        return tuple([await db.scalar(select(func.count()).select_from(t))
                      for t in (ActivityRow, SelfExperienceRow, Message)])


@pytest.fixture
async def drive(logged_in, route, monkeypatch):
    async def no_refresh():
        pass

    monkeypatch.setattr(worker, "refresh_memory_router_if_stale", no_refresh)
    monkeypatch.setattr(activity_continuity, "utcnow", lambda: route.now + timedelta(seconds=30))

    async def step(at, zone, day, *, expected):
        route.now = at
        for _ in range(2):
            await worker.handle_life_tick({})
        async with session_scope() as db:
            rows = list(await db.scalars(select(OutboxEvent).where(
                OutboxEvent.topic == life_boundary.TOPIC, OutboxEvent.created_at == at,
            )))
            assert len(rows) == int(expected)
            if rows:
                payload = rows[0].payload
                assert (payload["plan_day"], payload["timezone"]) == (day.isoformat(), zone)
                assert payload["source_activity_id"] == payload["life_boundary_id"]
                assert await db.get(ActivityRow, payload["life_boundary_id"]) is None
        assert await worker.drain_outbox(only_topic=life_boundary.TOPIC) == int(expected)
        return rows

    return step


async def test_fortnight_baseline_control_has_gap_only_when_enabled(logged_in, route, drive, monkeypatch):
    """Runnable on exact 36d6dc82 too; on/off isolates absent-gap false positives."""
    state = replace(logged_in.settings, autonomous_life_enabled=False)
    monkeypatch.setattr(worker, "get_settings", lambda: state)
    await ready_day(state, logged_in, FIRST, ZONES[0])
    before = await effects()
    await drive(local(FIRST, ZONES[0], 10), ZONES[0], FIRST, expected=False)
    assert not route.calls
    state = replace(state, autonomous_life_enabled=True)
    route.answers.append({"decision": "pass", "basis": []})
    await drive(local(FIRST, ZONES[0], 10, 1), ZONES[0], FIRST, expected=True)
    assert route.calls == ["reflection"] and await effects() == before
    # With just the phase-one flag, opening an empty day is supported but the
    # new motivation store is absent from the actual model contract.
    assert "remember_motive" not in route.entries[-1]


def find_motive(packet, text):
    return next(item["id"] for item in packet["motives"] if item["text"] == text)


async def test_fortnight_real_ticks_and_distinct_private_motives(logged_in, route, drive, monkeypatch):
    settings = replace(logged_in.settings, autonomous_life_enabled=True, life_motives_enabled=True)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(logged_in.app.state, "settings", settings)
    authored_persona = "她喜欢安静写几句，不习惯让旁人看半成品。"
    await persona(logged_in.client, authored_persona)
    path, _, rain_work, _ = _desk(logged_in)
    # Present rain first through actual Workshop inventory ordering. Later make
    # the old ending the recent work without changing either original's bytes.
    os.utime(rain_work, (10, 10))
    response = await logged_in.client.get(MOTIVES)
    assert response.status_code == 200 and response.json()["enabled"] is True
    first_effects = await effects()
    recorded = []
    index = plan = None

    async def transport(_cfg, *, profile, messages, **kwargs):
        assert profile == "reflection" and not kwargs.get("tools") and not kwargs.get("allow_fallback")
        await kwargs["recheck_authorization"]()
        packet = json.loads(messages[-1].content)
        assert authored_persona in json.dumps(packet["persona"], ensure_ascii=False)
        facts = packet["facts"]
        assert estimate_fact_tokens(packet["motives"]) <= 420
        assert path.name not in messages[-1].content
        answer = {"decision": "pass", "basis": []}
        if plan == "rain":
            assert "remember_motive" in packet["allowed"]
            rain = next(fact["id"] for fact in facts if "雨后散步" in fact.get("摘录", ""))
            answer = dict(decision="remember_motive", note=RAIN, tension="还没想好用什么颜色", basis=[rain])
        elif plan == "bridge":
            assert "remember_motive" in packet["allowed"]
            ending = next(fact["id"] for fact in facts if "又删掉了结尾" in fact.get("摘录", ""))
            answer = dict(decision="remember_motive", note=BRIDGE, basis=[ending])
        elif plan == "revise":
            ref = find_motive(packet, RAIN)
            assert ref.startswith("m")
            answer = dict(decision="revise_motive", ref=ref, note=EDITED_RAIN, basis=[ref])
        elif plan == "keep":
            assert "keep" in packet["allowed"]
            answer = dict(decision="keep", note=DRAFT_NOTE, basis=[])
        elif plan == "actual draft":
            assert "choose" in packet["allowed"]
            option = packet["options"][0]["id"]
            prior = next(item["id"] for item in packet["previous"] if item["text"] == DRAFT_NOTE)
            answer = dict(decision="choose", ref=option, basis=[prior])
        elif plan == "receipt":
            assert any("实际作品回执" in fact.get("basis", "") for fact in facts)
        recorded.append({
            "day": index, "decision": answer["decision"], "now": packet["now"],
            "input_chars": sum(len(m.content) for m in messages),
            "packet_estimate": estimate_fact_tokens(packet), "fact_count": len(facts),
            "motives_seen": len(packet["motives"]),
            "motive_token_estimate": estimate_fact_tokens(packet["motives"]),
        })
        yield ModelChunk(delta=json.dumps(answer, ensure_ascii=False), done=True, finish_reason="stop"), StreamOutcome()

    route.stream = transport
    plans = {0: "rain", 2: "bridge", 4: "revise", 5: "keep", 7: "actual draft", 8: "receipt"}
    muted_days = {3, 9}
    per_day = []

    for index in range(14):
        day = FIRST + timedelta(days=index)
        zone = ZONES[index // 7]
        await ready_day(settings, logged_in, day, zone)
        # Cover both IANA day boundaries. Midnight is real idle/sleep time, not
        # the 04:00 plan-day boundary, and is not itself a reason to call a model.
        for at in (local(day, zone, 0) - timedelta(minutes=1), local(day, zone, 0, 1)):
            await drive(at, zone, day, expected=False)
        if index in muted_days:
            assert (await logged_in.client.put(PAUSE, json={"paused": True})).status_code == 200
        plan = plans.get(index, "pass")
        n = len(recorded)
        # The earlier complete receipt reaches the three-day preview cutoff on
        # index 10. That alone must not revoke this already bound original.
        due = local(day, zone, 10)
        expected = index not in muted_days
        assert len(await drive(due, zone, day, expected=expected)) == int(expected)
        assert len(recorded) - n == int(expected), (day, plan)
        if expected:
            assert datetime.fromisoformat(recorded[-1]["now"]) == due
            assert recorded[-1]["now"] == due.astimezone(ZoneInfo(zone)).isoformat()
        if index in muted_days:
            assert (await logged_in.client.put(PAUSE, json={"paused": False})).status_code == 200
        per_day.append((day.isoformat(), zone, plan, len(recorded) - n))
        if index == 0:
            os.utime(rain_work, (3, 3))

    activity, experience, messages = await effects()
    assert (activity, experience, messages) == (first_effects[0]+1, first_effects[1]+1, first_effects[2])
    async with session_scope() as db:
        actual = await db.scalar(select(ActivityRow).where(ActivityRow.origin == "tool_receipt"))
        assert (actual.state, actual.visibility) == ("completed", "actor_private")
    assert [x.read_text(encoding="utf-8") for x in path.parent.glob("derived-*.md")] == [DRAFT_NOTE]
    owner = (await logged_in.client.get(MOTIVES)).json()
    assert owner["enabled"] is True
    live = {item["text"]: item for item in owner["items"]}
    assert set(live) == {EDITED_RAIN, BRIDGE}
    assert live[EDITED_RAIN]["revision"] == 2 and live[BRIDGE]["revision"] == 1
    assert len(recorded) == 12 and sum(r["decision"] == "pass" for r in recorded) == 7
    # This is a regression ceiling for this small synthetic workload, not a
    # provider-token measurement or a claim that all packets are capped here.
    assert max(r["packet_estimate"] for r in recorded) < 2600
    print("life.phase2", json.dumps({"days": per_day, "model_calls": recorded, "completed_receipts": 1,
                                     "outbound_message_delta": messages-first_effects[2]}, ensure_ascii=False))


@pytest.mark.parametrize("wording,choice", [
    ("遇到雨棚画面，她喜欢自己留个可回看的想法。", "remember_motive"),
    ("遇到雨棚画面，她偏爱看一会儿就继续做别的。", "pass"),
])
async def test_same_gap_persona_reaches_the_model_but_does_not_force_a_choice(
    logged_in, route, drive, monkeypatch, wording, choice,
):
    settings = replace(logged_in.settings, autonomous_life_enabled=True, life_motives_enabled=True)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(logged_in.app.state, "settings", settings)
    client = logged_in.client
    await persona(client, wording)
    await ready_day(settings, logged_in, FIRST, ZONES[0])
    _desk(logged_in)
    seen = []

    async def transport(_cfg, *, profile, messages, **kwargs):
        assert profile == "reflection"
        await kwargs["recheck_authorization"]()
        packet = json.loads(messages[-1].content)
        prompt_profile = json.dumps(packet["persona"], ensure_ascii=False)
        assert wording in prompt_profile
        assert any("又删掉了结尾" in str(fact) for fact in packet["facts"])
        # Fake actor reads actual final prompt; this demonstrates that actual
        # calling code permits variation, not that a live model will exhibit it.
        decision = "remember_motive" if "喜欢自己留个" in prompt_profile else "pass"
        assert decision == choice and decision in packet["allowed"]
        seen.append(decision)
        answer = {"decision": decision, "basis": []}
        if decision == "remember_motive":
            answer["note"] = RAIN
        yield ModelChunk(delta=json.dumps(answer, ensure_ascii=False), done=True, finish_reason="stop"), StreamOutcome()

    route.stream = transport
    before = await effects()
    await drive(local(FIRST, ZONES[0], 10), ZONES[0], FIRST, expected=True)
    assert seen == [choice] and await effects() == before
    response = await client.get(MOTIVES)
    assert response.status_code == 200
    assert [item["text"] for item in response.json()["items"]] == ([RAIN] if choice != "pass" else [])
