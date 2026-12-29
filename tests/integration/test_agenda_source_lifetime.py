"""A plan retains only the access to its inputs that the actor still has."""

import json
from datetime import datetime, timedelta

import pytest

from ling import worker
from ling.api.routes import life_timeline
from ling.domains.agenda import observation_sources as sources
from ling.domains.agenda.observation import OfferedFact
from ling.domains.agenda.timeline import boundary_view
from ling.infra.agenda_source_refs import current_authored_references
from ling.infra.db import session_scope
from tests.integration.test_scheduled_contact import (
    ACTOR,
    START,
    TOMORROW,
    _clock,
    _plan,
    _prepare,
    _rows,
    _sent,
)

pytestmark = pytest.mark.w0_web
TITLE = "去排练室校音"
OUTSIDE = "另一个人的曲谱"


async def test_uncited_private_input_withdrawn_from_plan_and_owner_views(logged_in, monkeypatch):
    model = await _prepare(logged_in, monkeypatch)
    monkeypatch.setattr(sources, "_extra_sources", dict(sources._extra_sources))
    visible = True

    def factory(db, settings):
        async def read(q):
            return [
                OfferedFact("studio", q.actor_id, "排练", "r1", text=TITLE, required=True,
                            visibility="actor_private" if visible else "subject_private",
                            subject_id=None if visible else "other-person"),
                OfferedFact("score", q.actor_id, "排练", "r2", text=OUTSIDE, required=True,
                            visibility="subject_private", subject_id="other-person"),
            ]

        return sources.guarded_source(db, "music", "排练室", read)

    sources.register_agenda_source("music", factory)

    def schedule(snapshot, people):
        return {"decision": "revise", "reason": "排练前准备", "items": [{
            "op": "reserve_time", "kind": "leisure", "title": TITLE, "based_on": [],
            "window": [START.isoformat(), (START + timedelta(minutes=30)).isoformat()],
        }]}

    model.schedule = schedule
    await _plan()
    assert TITLE in model.plans[0] and OUTSIDE not in model.plans[0]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (START - timedelta(minutes=5)).astimezone(tz)

    monkeypatch.setattr(life_timeline, "datetime", Clock)
    controls = "/v1/life/agenda-controls"
    params = {"date": TOMORROW.isoformat()}

    async def reads():
        async with session_scope() as db:
            view = await boundary_view(db, actor_id=ACTOR, now=START, plan_day=TOMORROW)
        timeline = await logged_in.client.get("/v1/life/timeline", params=params)
        assert timeline.status_code == 200
        return view.active_leaf.title if view.active_leaf else None, TITLE in timeline.text

    assert await reads() == (TITLE, True)
    before = await logged_in.client.get(controls, params=params)
    assert before.status_code == 200
    item = next(row for row in before.json()["editable_segments"] if row["title"] == TITLE)
    visible = False
    assert await reads() == (None, False)
    after = await logged_in.client.get(controls, params=params)
    assert after.status_code == 200 and TITLE not in after.text
    edit = await logged_in.client.patch(
        f"{controls}/segments/{item['id']}", json={"operation": "cancel", "revision": item["revision"]},
    )
    assert edit.status_code == 409


async def test_resolve_exact_input_independent_of_sampling_and_visibility_budget(logged_in, monkeypatch):
    monkeypatch.setattr(sources, "_extra_sources", dict(sources._extra_sources))
    until = START + timedelta(minutes=2)
    calls = []

    def factory(db, settings):
        async def read(q):
            return [OfferedFact(
                "noise", q.actor_id, "排练室", q.now.isoformat(), label="音量", value=q.now.minute,
                required=True, sampled_at=q.now, volatile=True, valid_until=until,
            )]

        async def resolve(q, keys):
            calls.append((q.mode, q.scope_start, keys))
            return await read(q)

        return sources.guarded_source(db, "sound", "音量计", read, resolve=resolve)

    sources.register_agenda_source("sound", factory)
    async with session_scope() as db:
        observation = await sources.observe_agenda(
            db, actor_id=ACTOR, mode="refine", now=START, settings=logged_in.settings,
        )
        aliases = frozenset(item.alias for item in observation.facts if item.source == "sound")
        refs = observation.authored_references(aliases)
        assert len(refs) == 1 and "音量" not in refs[0]
        later = START + timedelta(minutes=1)
        assert await current_authored_references(db, ACTOR, later, refs) == frozenset(refs)
        assert calls == [("refine", START, frozenset({"noise"}))]
        assert not await current_authored_references(db, ACTOR, until, refs)
        assert not await current_authored_references(db, "different-actor", later, refs)
        del sources._extra_sources["sound"]
        assert not await current_authored_references(db, ACTOR, later, refs)


@pytest.mark.parametrize("withdraw", [False, True])
async def test_contact_keeps_every_reference_even_when_the_identifiers_outgrow_the_motive(
    logged_in, monkeypatch, withdraw,
):
    router = await _prepare(logged_in, monkeypatch)
    monkeypatch.setattr(sources, "_extra_sources", dict(sources._extra_sources))
    available = ["窗边光线", "工作台", "量杯容量", "温度"]

    def factory(db, settings):
        async def read(q):
            return [
                OfferedFact(f"studio.item.{i}", q.actor_id, "工作室", "v1", label=name, text="已确认", required=True)
                for i, name in enumerate(available)
            ]

        return sources.guarded_source(db, "studio", "工作室", read)

    sources.register_agenda_source("studio", factory)

    def schedule(snapshot, people):
        friend = next(key for key, card in people.items() if card.get("称呼") == "小雨")
        ids = [fact["id"] for fact in snapshot["life"]["facts"] if fact.get("label") in available]
        assert len(ids) == len(available)
        return {"decision": "revise", "items": [{
            "op": "consider_contact", "to": friend, "because": "想问挑杯子的诀窍",
            "reconsider_if": "已经选好了就算了", "based_on": ids,
            "window": [START.isoformat(), (START + timedelta(minutes=20)).isoformat()],
        }]}

    router.schedule = schedule
    await _plan()
    assert len(router.plans) == 1 and all(item in router.plans[0] for item in available)
    row, = await _rows()
    refs = json.loads(row.reason)["facts"]
    assert len(refs) >= len(available) and len(row.reason) > 1000
    assert row.target_window_id == "b" and not await _sent()
    async with session_scope() as db:
        assert await current_authored_references(db, ACTOR, START, refs) == frozenset(refs)
    if withdraw:
        available.pop()
    router.actions = [{"decision": "pass"}]
    _clock(monkeypatch, START)
    await worker.handle_scheduled_contact({})
    assert len(router.drafts) == int(not withdraw)
    assert not router.expressions and not await _sent()
