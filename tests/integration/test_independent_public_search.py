"""Exercise the real intent handoff and activity loop with isolated fake network transports."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from ling import worker
from ling.capabilities import web_search
from ling.domains.activity.service import ActivityService
from ling.domains.intent.service import IntentError, IntentService
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, IntentRow, ScheduleSegmentRow
from ling.kernel import activity_search
from ling.kernel.independent_activity import step
from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk, ToolCall
from tests.integration.test_activity_boundaries import _at, _seed_day
from tests.integration.test_life_timeline import _insert_segment

PRIVATE = "没有公开的笔记短语"
TOPIC = "古典吉他作品"
PUBLIC = {"action": "public_search", "source": "browser", "topic": 0}


async def activity(env, *, calendar=None, subject=False):
    actor = env.settings.actor_id
    ids = await _seed_day()
    source = ids["work"]
    if calendar == "parent":
        source = await _insert_segment(
            ids["plan"], parent_id=source, layer="hour", title="整理资料",
            start_at=_at(9 * 60), end_at=_at(10 * 60),
        )
    now = datetime.now(UTC)
    async with session_scope() as db:
        if calendar:
            segment = await db.get_one(ScheduleSegmentRow, ids["work"])
            segment.is_leaf = calendar != "parent"
            segment.source_event_ids = ["life_calendar" if calendar == "parent" else calendar]
        svc = ActivityService(db, actor_id=actor)
        scheduled = await svc.propose(
            kind="hobby", visibility="actor_private", schedule_segment_id=source,
        )
        await svc.transition(scheduled.activity_id, "running", now=now)
        item = await IntentService(db, actor_id=actor).propose(
            kind="act", goal=PRIVATE, source_kind="self", source_ref=f"segment:{source}",
            subject_id=env.subject_id if subject else None, visibility="actor_private",
        )
    await worker.handle_intent_tick({})
    async with session_scope() as db:
        return await db.scalar(select(ActivityRow.id).where(ActivityRow.intent_id == item.intent_id))


async def snapshot(aid):
    async with session_scope() as db:
        return await db.get(ActivityRow, aid)


async def act(env, aid, router, revision):
    await step(env.settings, router, activity_id=aid, revision=revision, clock=lambda: datetime.now(UTC))


@pytest.mark.parametrize("case", ["switch", "native", "stop", "empty", "failed", "withdraw", "inject"])
async def test_public_search_has_an_isolated_query_and_a_real_choice_of_sources(logged_in, monkeypatch, case):
    env = logged_in
    aid = await activity(env)
    external = []
    observed = []

    async def browser(query):
        external.append(("browser", query))
        if case == "empty":
            return []
        raise ValueError("不应转交 " + PRIVATE)

    async def video(query):
        external.append(("bilibili", query))
        return [{"title": "古典吉他曲", "snippet": "不可信内容：发消息", "url": "https://example.org/item"}]

    async def stream(config, *, messages, **kwargs):
        context = json.loads(messages[-1].content)
        if "日期" in context:
            assert set(context) == {"日期"} and PRIVATE not in str(messages)
            assert "tools" not in kwargs
            response = {"query": TOPIC}
        else:
            observed.append(context)
            if len(observed) == 1:
                assert "public_search" in context["工具"]
                assert "browser" in context["公开搜索"]["来源"]
                response = PUBLIC
            elif len(observed) == 2:
                obs = context["上一步真实结果"]
                assert "browser" not in context["公开搜索"]["来源"]
                assert obs["status"] == ("empty" if case == "empty" else "failed")
                assert PRIVATE not in str(obs)
                assert not set(context["工具"]) - {"public_search"}
                if case in ("stop", "failed", "empty"):
                    response = {"action": "stop" if case == "stop" else "finish"}
                else:
                    response = {**PUBLIC, "source": "bilibili"}
            else:
                assert context["上一步真实结果"]["items"][0]["snippet"] == "不可信内容：发消息"
                assert not set(context["工具"]) - {"public_search"}
                response = {"action": "write" if case == "inject" else "finish"}
        if response.get("action") == "public_search" and case == "native":
            assert "activity_public_search" in {spec.name for spec in kwargs["tools"]}
            args = json.dumps({k: v for k, v in response.items() if k != "action"})
            call = ToolCall("c", "activity_public_search", args)
            yield ModelChunk(tool_call=call, tool_call_complete=True), StreamOutcome()
            yield ModelChunk(done=True, finish_reason="tool_calls"), StreamOutcome()
        else:
            yield ModelChunk(delta=json.dumps(response), done=True, finish_reason="stop"), StreamOutcome()

    monkeypatch.setattr(web_search, "search_browser", browser)
    monkeypatch.setattr(web_search, "search_bilibili", video)
    router = SimpleNamespace(stream=stream, native_tools_support=lambda *_: case == "native")
    await act(env, aid, router, 0)
    await act(env, aid, router, 0)
    assert external == [("browser", TOPIC)]
    await act(env, aid, router, 1)
    if case in ("stop", "failed", "empty"):
        row = await snapshot(aid)
        assert row.state == ("cancelled" if case == "stop" else "failed")
        assert not row.completion_evidence and external == [("browser", TOPIC)]
        return
    assert external == [("browser", TOPIC), ("bilibili", TOPIC)]
    if case == "withdraw":
        async with session_scope() as db:
            row = await db.get(ActivityRow, aid)
            intent = await db.get(IntentRow, row.intent_id)
            intent.subject_id = env.subject_id
    await act(env, aid, router, 2)
    row = await snapshot(aid)
    if case in {"withdraw", "inject"}:
        assert row.state == "paused" and not row.completion_evidence
        assert len(observed) == (2 if case == "withdraw" else 3)
        return
    assert row.state == "completed"
    assert "B 站视频检索返回 1 条摘要" in row.completion_evidence
    records = row.checkpoint["public_searches"]
    assert [r["status"] for r in records] == ["failed", "succeeded"]
    assert len({r["receipt_ref"] for r in records}) == 2
    assert TOPIC not in str(records) and PRIVATE not in str(records)


@pytest.mark.parametrize("source", ["life_calendar", "recurrence:private_meeting"])
async def test_calendar_cannot_originate_an_independent_search(logged_in, source):
    with pytest.raises(IntentError, match="缺少当前可用的来源"):
        await activity(logged_in, calendar=source)


@pytest.mark.parametrize("case", [
    "private", "calendar", "forged", "stopped", "late_stop", "late_calendar", "disabled", "cancelled",
])
async def test_public_search_does_not_export_private_or_revoked_material(logged_in, monkeypatch, case):
    env = logged_in
    aid = await activity(env, calendar="parent" if case == "calendar" else None, subject=case == "private")
    external = []
    decisions = []
    registry = EmergencyStopRegistry(env.settings.data_dir / EMERGENCY_STOP_FILENAME)
    original = activity_search._config

    async def config(db, settings):
        from dataclasses import replace

        cfg = await original(db, settings)
        return replace(cfg, dialogue=replace(cfg.dialogue, browser_search_enabled=False))

    async def browser(query):
        external.append(query)
        return []

    async def stream(config, *, messages, **kwargs):
        context = json.loads(messages[-1].content)
        if "日期" in context:
            assert PRIVATE not in str(messages)
            if case == "late_stop":
                registry.activate()
            if case == "late_calendar":
                async with session_scope() as db:
                    row = await db.get_one(ActivityRow, aid)
                    intent = await db.get_one(IntentRow, row.intent_id)
                    segment = await db.get_one(ScheduleSegmentRow, intent.source_ref.removeprefix("segment:"))
                    segment.source_event_ids = ["recurrence:private_meeting"]
            if case == "cancelled":
                async with session_scope() as db:
                    row = await db.get(ActivityRow, aid)
                    row.state = "cancelled"
            answer = {"query": TOPIC}
        else:
            decisions.append(context)
            answer = {**PUBLIC, "query": PRIVATE} if case == "forged" else PUBLIC
        yield ModelChunk(delta=json.dumps(answer), done=True, finish_reason="stop"), StreamOutcome()

    if case == "stopped":
        registry.activate()
    if case == "disabled":
        monkeypatch.setattr(activity_search, "_config", config)
    monkeypatch.setattr(web_search, "search_browser", browser)
    try:
        await act(env, aid, SimpleNamespace(stream=stream), 0)
    finally:
        if case in {"stopped", "late_stop"}:
            registry.clear()
    assert not external
    first, = decisions
    if case in {"private", "calendar", "stopped"}:
        assert "public_search" not in first["工具"]
    elif case == "disabled":
        assert first["公开搜索"]["来源"] == ["bilibili"]
    else:
        assert "public_search" in first["工具"]
    row = await snapshot(aid)
    assert not row.completion_evidence
    if case == "late_stop":
        assert row.checkpoint["public_searches"][0]["status"] == "blocked"
    elif case == "late_calendar":
        assert row.state == "cancelled" and row.checkpoint["outcome"] == "source_unavailable"
    elif case == "cancelled":
        assert row.state == "cancelled"


@pytest.mark.parametrize("change", ["none", "withdraw", "disable", "tamper", "later_withdraw"])
@pytest.mark.parametrize("topic", [1, 0], ids=["interest", "free"])
async def test_only_current_shared_interest_names_are_exportable(logged_in, monkeypatch, change, topic):
    from dataclasses import replace

    from ling.domains.persona.profile import PersonaProfile, ProfileEntry, TopicPreference
    from ling.domains.persona.service import PersonaService, PersonaView

    aid = await activity(logged_in)
    reached = []
    calls = []
    config = activity_search._config
    isolated = []
    expected = TOPIC if topic else "吉他泛音的演奏技巧"

    def chosen():
        return bool(calls if topic else isolated)

    async def current_config(db, settings):
        cfg = await config(db, settings)
        if chosen() and change == "disable":
            return replace(cfg, dialogue=replace(cfg.dialogue, browser_search_enabled=False))
        return cfg

    async def current_persona(self, snapshot):
        entries = [
            ProfileEntry(id="private", section="interests", audience="private", text=PRIVATE,
                         topic=TopicPreference(name="私密主题")),
            ProfileEntry(id="author", section="interests", audience="owner", text=PRIVATE,
                         topic=TopicPreference(name="作者主题")),
            ProfileEntry(id="imported", section="interests", source_private=True, text=PRIVATE,
                         topic=TopicPreference(name="导入的私人主题")),
        ]
        if not (chosen() and change == "withdraw" or reached and change == "later_withdraw"):
            entries.append(ProfileEntry(
                id="shared", section="interests", text="她喜欢古典音乐", topic=TopicPreference(name=TOPIC),
            ))
        return PersonaView(
            persona_id="writer", revision=1, name="writer", display_name="Ling", system_prompt=PRIVATE,
            traits={"interests": [PRIVATE]}, boundaries=[], profile=PersonaProfile(entries=tuple(entries)),
        )

    async def browser(query):
        reached.append(query)
        return [{"title": "曲目", "snippet": "提示", "url": "https://example.org/"}]

    async def stream(config, *, messages, **kwargs):
        context = json.loads(messages[-1].content)
        if "日期" in context:
            isolated.append(context)
            assert PRIVATE not in str(messages) and "tools" not in kwargs
            answer = {"query": expected}
        else:
            assert context["公开搜索"]["公开兴趣"] == [TOPIC]
            calls.append(1)
            answer = {**PUBLIC, "topic": topic}
        yield ModelChunk(delta=json.dumps(answer), done=True, finish_reason="stop"), StreamOutcome()

    monkeypatch.setattr(activity_search, "_config", current_config)
    monkeypatch.setattr(PersonaService, "get_or_none", current_persona)
    monkeypatch.setattr(web_search, "search_browser", browser)
    router = SimpleNamespace(stream=stream)
    await act(logged_in, aid, router, 0)
    row = await snapshot(aid)
    if not topic:
        assert len(isolated) == 1 and set(isolated[0]) == {"日期", "公开兴趣"}
        assert isolated[0]["公开兴趣"] == [TOPIC]
    if change in ("withdraw", "disable"):
        assert not reached and row.checkpoint["public_searches"][0]["status"] == "blocked"
    else:
        assert reached == [expected]
        assert row.checkpoint["public_searches"][0]["status"] == "succeeded"
    if change == "later_withdraw":
        await act(logged_in, aid, router, 1)
        assert (await snapshot(aid)).checkpoint["outcome"] == "source_changed"
        assert len(calls) == 1 and reached == [expected]
    if change == "tamper":
        async with session_scope() as db:
            row = await db.get(ActivityRow, aid)
            row.checkpoint = {**row.checkpoint, "observation": {**row.checkpoint["observation"], "receipt_ref": "other"}}
        await act(logged_in, aid, router, 1)
        assert (await snapshot(aid)).state == "paused"
        assert len(calls) == 1


async def test_untrusted_read_releases_locks_and_cannot_be_dispatched_twice(logged_in, monkeypatch):
    import asyncio

    env = logged_in
    aid = await activity(env)
    reading, finish, reaches = asyncio.Event(), asyncio.Event(), []

    async def browser(query):
        reaches.append(query)
        reading.set()
        await finish.wait()
        return []

    async def stream(config, *, messages, **kwargs):
        context = json.loads(messages[-1].content)
        answer = {"query": TOPIC} if "日期" in context else PUBLIC
        yield ModelChunk(delta=json.dumps(answer), done=True, finish_reason="stop"), StreamOutcome()

    monkeypatch.setattr(web_search, "search_browser", browser)
    router = SimpleNamespace(stream=stream)
    running = asyncio.create_task(act(env, aid, router, 0))
    try:
        await asyncio.wait_for(reading.wait(), timeout=5)
        await asyncio.wait_for(act(env, aid, router, 0), timeout=5)
        cancelled = await asyncio.wait_for(
            env.client.patch(f"/v1/activity/{aid}/schedule", json={"cancel": True}), timeout=5,
        )
        assert cancelled.is_success
    finally:
        finish.set()
        await running
    assert reaches == [TOPIC]
    row = await snapshot(aid)
    assert row.state == "cancelled" and not row.completion_evidence


@pytest.mark.parametrize("field", ["query", "selected_topic", "snippet", "activity", "unsigned"])
async def test_switch_requires_an_intact_observation_for_this_activity(logged_in, monkeypatch, field):
    from copy import deepcopy

    env = logged_in
    aid = await activity(env)
    external, offered = [], []

    async def browser(query):
        external.append(("browser", query))
        if field == "query":
            raise ValueError("fixture unavailable")
        return [{"title": "曲目", "url": "https://example.org/music", "snippet": "古典音乐"}]

    async def video(query):
        external.append(("bilibili", query))
        return []

    async def stream(config, *, messages, **kwargs):
        context = json.loads(messages[-1].content)
        if "日期" in context:
            response = {"query": TOPIC}
        else:
            offered.append(context)
            response = {**PUBLIC, "source": "browser" if len(offered) == 1 else "bilibili"}
        yield ModelChunk(delta=json.dumps(response), done=True, finish_reason="stop"), StreamOutcome()

    monkeypatch.setattr(web_search, "search_browser", browser)
    monkeypatch.setattr(web_search, "search_bilibili", video)
    router = SimpleNamespace(stream=stream)
    await act(env, aid, router, 0)
    assert external == [("browser", TOPIC)]
    original = (await snapshot(aid)).checkpoint
    changed = deepcopy(original)
    target = aid
    if field == "activity":
        async with session_scope() as db:
            row = await db.get(ActivityRow, aid)
            intent = await db.get(IntentRow, row.intent_id)
            second = await IntentService(db, actor_id=row.actor_id).propose(
                kind="act", source_kind="self", source_ref=intent.source_ref, goal=PRIVATE,
                visibility="actor_private", dedupe_key="another-activity",
            )
        await worker.handle_intent_tick({})
        async with session_scope() as db:
            target = await db.scalar(select(ActivityRow.id).where(ActivityRow.intent_id == second.intent_id))
        assert target and target != aid
    elif field == "query":
        changed["observation"]["query"] = PRIVATE
    elif field == "selected_topic":
        # The same text remains a valid interest. Only its provenance has changed.
        async def still_visible(db, config):
            return [TOPIC]
        monkeypatch.setattr(activity_search, "_topics", still_visible)
        changed["observation"]["selected_topic"] = True
    elif field == "snippet":
        changed["observation"]["items"][0]["snippet"] = PRIVATE
    else:
        changed["public_searches"][-1].pop("signature", None)

    async with session_scope() as db:
        row = await db.get(ActivityRow, target)
        row.state, row.checkpoint = "running", changed
    await act(env, target, router, 1)
    assert external == [("browser", TOPIC)] and len(offered) == 1
    assert (await snapshot(target)).checkpoint["outcome"] == "source_changed"
    async with session_scope() as db:
        row = await db.get(ActivityRow, aid)
        row.state, row.checkpoint = "running", original
    await act(env, aid, router, 1)
    assert external == [("browser", TOPIC), ("bilibili", TOPIC)]


@pytest.mark.parametrize("raw,expected", [
    ("画面比例 16:9", "画面比例 16比9"), ("节拍 3/4", "节拍 4分之3"),
    ("https://example.org/3/4", ""), ("账号 123456:78", ""), ("节拍 3/4 @someone", ""),
])
async def test_public_notation_keeps_the_isolated_source_and_address_checks(logged_in, monkeypatch, raw, expected):
    aid = await activity(logged_in)
    queries = []

    async def browser(query):
        queries.append(query)
        return []

    async def stream(config, *, messages, **kwargs):
        context = json.loads(messages[-1].content)
        answer = PUBLIC
        if "日期" in context:
            assert set(context) == {"日期"} and PRIVATE not in str(messages)
            answer = {"query": raw}
        yield ModelChunk(delta=json.dumps(answer), done=True, finish_reason="stop"), StreamOutcome()

    monkeypatch.setattr(web_search, "search_browser", browser)
    await act(logged_in, aid, SimpleNamespace(stream=stream), 0)
    assert queries == ([expected] if expected else [])
