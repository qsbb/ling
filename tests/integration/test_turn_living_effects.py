"""Observe original input and actual output separately through Web and a fresh DB connection."""

from __future__ import annotations

import json
from zoneinfo import ZoneInfo

import pytest

from ling.domains.persona.living_state import LIVING_STATE_FILENAME, LivingStateStore
from ling.domains.persona.self_canon import SELF_CANON_FILENAME
from ling.domains.relationship.strata import STRATA_FILENAME, SharedSymbol, StrataStore
from ling.domains.world.open_loops import OPEN_LOOPS_FILENAME, OpenLoopStore
from ling.kernel.autonomy import SILENCE_MARKER
from tests.integration.conftest import read_sse
from tests.integration.test_audience_snapshot import _window
from tests.integration.test_turn_draft_effects import _answer
from tests.integration.test_turn_settlement import _facts, _fault

pytestmark = pytest.mark.w0_web
INPUT = "明天我要去参加面试。谢谢小雨伞。"
ANSWER = "我喜欢蓝莓汽水。"
CANON = "我喜欢蓝莓汽水"


def _symbols(env):
    store = StrataStore(env.settings.data_dir / STRATA_FILENAME)
    for key in ("小雨伞", "蓝莓汽水"):
        store.upsert_symbol(SharedSymbol(key, env.subject_id, "subject_private", key, "日常", 0, None, []))
    return store


def _counts(store, env):
    return {symbol.phrase: symbol.hit_count for symbol in store.list_symbols(env.subject_id)}


def _entries(env):
    path = env.settings.data_dir / SELF_CANON_FILENAME
    if not path.exists():
        return []
    return [r["statement"] for r in json.loads(path.read_text())["entries"]]


@pytest.mark.parametrize("mode", ["event", "commit", "ack", "silence"])
async def test_effects_are_causal_across_attempts(logged_in, monkeypatch, mode):
    env = logged_in
    wid = await _window(env)
    strata = _symbols(env)
    path = f"/v1/sessions/{wid}/turns"
    body = {"client_turn_id": "stable", "text": INPUT}
    calls = _answer(monkeypatch, SILENCE_MARKER if mode == "silence" else ANSWER)
    hits = _fault(monkeypatch, "normal" if mode == "silence" else mode)
    first = await read_sse(await env.client.post(path, json=body))
    tid = first[0][1]["turn_id"]
    saved, user, replies, _ = await _facts(tid)
    assert hits == ([] if mode == "silence" else [mode])
    assert len(calls) == 1 and user.text == INPUT
    assert len(replies) == int(mode == "ack")
    expected = {"小雨伞": 1, "蓝莓汽水": int(mode == "ack")}
    assert _counts(strata, env) == expected
    assert _entries(env) == ([CANON] if mode == "ack" else [])
    data = env.settings.data_dir
    loops = OpenLoopStore(data / OPEN_LOOPS_FILENAME).list_loops()
    assert any("面试" in item.title and f"message:{user.id}" in item.source_event_ids for item in loops)
    state = LivingStateStore(data / LIVING_STATE_FILENAME).get(env.settings.actor_id)
    assert state and state.mood_source == "estimated"
    if mode != "ack":
        assert state.social_battery == pytest.approx(0.85)
    before = {p: p.read_bytes() for p in (strata.path, data / LIVING_STATE_FILENAME, data / OPEN_LOOPS_FILENAME)}
    replay = await read_sse(await env.client.post(path, json=body))
    assert len(calls) == 1 and replay[-1][0] == first[-1][0]
    assert before == {p: p.read_bytes() for p in before}
    if mode in {"commit", "event"}:
        assert saved.state == "failed"
        retry = await read_sse(await env.client.post(f"/v1/turns/{tid}/retry"))
        _, original, answers, _ = await _facts(tid)
        assert retry[-1][0] == "turn.completed" and original.id == user.id
        assert len(calls) == 2 and [(a.attempt, a.text) for a in answers] == [(2, ANSWER)]
        assert _counts(strata, env) == {"小雨伞": 1, "蓝莓汽水": 1}
        assert _entries(env) == [CANON]
        assert (data / OPEN_LOOPS_FILENAME).read_bytes() == before[data / OPEN_LOOPS_FILENAME]
        assert LivingStateStore(data / LIVING_STATE_FILENAME).get(env.settings.actor_id).social_battery < state.social_battery


@pytest.mark.parametrize("change", ["keep", "retract", "delete"])
async def test_loop_enters_only_a_later_visible_request(logged_in, monkeypatch, change):
    from ling.infra import db
    from ling.infra.models import Message, utcnow
    from ling.models.fake import FakeProvider
    from ling.ports.model import ModelChunk

    env = logged_in
    prompts = []

    async def stream(self, request):
        if request.profile.startswith("dialogue"):
            prompts.append("\n".join(m.content for m in request.messages if m.role == "system"))
        yield ModelChunk(delta=ANSWER if len(prompts) == 1 else "嗯，我在。")
        yield ModelChunk(done=True, finish_reason="stop")

    monkeypatch.setattr(FakeProvider, "stream", stream)

    async def chat(key, text):
        wid = await _window(env)
        events = await read_sse(await env.client.post(
            f"/v1/sessions/{wid}/turns", json={"client_turn_id": key, "text": text},
        ))
        assert events[-1][0] == "turn.completed"
        return await _facts(events[0][1]["turn_id"])

    assert (await env.client.put("/v1/settings/preferences", json={"timezone": "Asia/Kathmandu"})).is_success
    _, original, statements, _ = await chat("source", INPUT)
    _, _, following, _ = await chat("seen", "我今天有空。")
    assert "面试" not in prompts[0] and "面试" in prompts[1]
    assert CANON in prompts[1]
    stamp = original.created_at.astimezone(ZoneInfo("Asia/Kathmandu"))
    entry, = [line for line in prompts[1].splitlines() if "明天我要去参加面试" in line]
    assert "对方" in entry and stamp.strftime("%Y-%m-%d") in entry and stamp.strftime("%H:%M") in entry
    refs = {f"message:{original.id}", f"message:{statements[0].id}"}
    assert refs <= set(following[0].context_sources)
    async with db.session_scope() as session:
        source = await session.get_one(Message, original.id)
        if change == "retract":
            source.retracted_at = utcnow()
        if change == "delete":
            await session.delete(source)
    _, _, checked, _ = await chat("later", "聊点别的。")
    assert ("面试" in prompts[2], CANON in prompts[2]) == (change == "keep", change == "keep")
    assert set(checked[0].context_sources or ()) & refs == (refs if change == "keep" else set())

def _capture_system_prompts(monkeypatch):
    from ling.models.fake import FakeProvider
    from ling.ports.model import ModelChunk

    prompts = []

    async def stream(self, request):
        if request.profile.startswith("dialogue"):
            prompts.append("\n".join(m.content for m in request.messages if m.role == "system"))
        yield ModelChunk(delta="我在听。")
        yield ModelChunk(done=True, finish_reason="stop")

    monkeypatch.setattr(FakeProvider, "stream", stream)
    return prompts


async def test_result_stops_the_old_plan_from_reappearing_in_a_later_request(logged_in, monkeypatch):
    from tests.simulation.week import PRIVATE

    prompts = _capture_system_prompts(monkeypatch)
    for i, line in enumerate(["我今天要答辩了。", "我担心答辩没过。", PRIVATE[2], PRIVATE[6]]):
        wid = await _window(logged_in)
        events = await read_sse(await logged_in.client.post(
            f"/v1/sessions/{wid}/turns", json={"client_turn_id": f"event-{i}", "text": line},
        ))
        assert events[-1][0] == "turn.completed"
    assert "我今天要答辩了" in prompts[1]
    assert "我今天要答辩了" not in prompts[-1]
    loop, = OpenLoopStore(logged_in.settings.data_dir / OPEN_LOOPS_FILENAME).list_loops()
    assert loop.state == "resolved" and loop.outcome_note == "答辩没过"


@pytest.mark.parametrize("text,remember", [
    ("我今晚要答辩。", True), ("我明天有考试。", True),
    ("你明天有考试吗？", False), ("如果我明天有考试就好了。", False),
    ("“我明天有考试”是剧本里的台词。", False), ("我明天有考试，取消了。", False),
    ("我朋友明天要参加比赛。", False),
    ("我明天上午有考试。明天的考试取消了。", False),
    ("我明天上午有考试。明天下午的考试取消了。", True),
    ("我明天有考试。电影取消了。", True),
    ("我明天有考试。考试取消了。", False), ("我明天有考试。取消了。", False),
    ("我明天有考试，考试没取消。", True), ("我明天的考试不会取消。", True),
    ("我昨天的面试取消了，明天有面试。", True),
])
async def test_open_loop_uses_complete_statement(logged_in, monkeypatch, text, remember):
    prompts = _capture_system_prompts(monkeypatch)
    for key, line in (("first", text), ("later", "看看新画册。")):
        wid = await _window(logged_in)
        events = await read_sse(await logged_in.client.post(
            f"/v1/sessions/{wid}/turns", json={"client_turn_id": key, "text": line},
        ))
        assert events[-1][0] == "turn.completed"
    store = OpenLoopStore(logged_in.settings.data_dir / OPEN_LOOPS_FILENAME)
    assert len(prompts) == 2
    assert bool(store.list_loops()) == remember
    assert ("你心底记挂着的近况" in prompts[1]) == remember


async def test_only_the_speakers_real_result_retires_the_earlier_plan_across_windows(logged_in, monkeypatch):
    prompts = _capture_system_prompts(monkeypatch)
    store = OpenLoopStore(logged_in.settings.data_dir / OPEN_LOOPS_FILENAME)
    for index, line in enumerate((
        "我今天要答辩了。", "戏里，答辩没过。", "答辩没过。先陪我坐一会儿吧。", "你自己想做什么？",
    )):
        wid = await _window(logged_in)
        events = await read_sse(await logged_in.client.post(
            f"/v1/sessions/{wid}/turns", json={"client_turn_id": f"plan-{index}", "text": line},
        ))
        assert events[-1][0] == "turn.completed"
        [concern] = store.list_loops()
        assert concern.state == ("open" if index < 2 else "resolved")
    assert len(prompts) == 4
    assert "对方早先的自述" in prompts[1] and "我今天要答辩了" in prompts[1]
    assert "我今天要答辩了" not in prompts[-1]
    assert concern.outcome_note.startswith("答辩没过")
