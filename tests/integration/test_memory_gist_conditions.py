"""Keep the experience coarse, retrieve a necessary time constraint only on demand."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from ling import worker
from ling.domains.memory.gist_proposal import validate_proposal
from ling.domains.memory.gist_store import projections_current
from ling.infra.db import session_scope
from ling.infra.models import MemoryGist, Message
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gist_library import BASE
from tests.integration.test_memory_gist_retrieval import render
from tests.integration.test_memory_gists import Router, latest, submit
from tests.integration.test_memory_policy import _new_session, _publish

pytestmark = pytest.mark.w0_web
CLOCK = "每周四晚上七点一刻到八点"
RULE = "这学期旁听生能在楼下练琴的时间只有" + CLOCK + "。门牌是339号。"
REQUEST = "我也是旁听生。以后聊练琴时，帮我记住刚才这个时段。"
GIST = "对方说这学期旁听生只有周四晚上能借用楼下的琴。"


def proposal(text: str = CLOCK) -> dict:
    return {"events": [{
        "previous": None, "title": {"text": "楼下的琴房", "refs": ["a"]},
        "gist": [{"text": GIST, "refs": ["a", "b"]}], "detail": None,
        "time_window": {"value": text, "source": "a", "request": "b"},
    }]}


@pytest.mark.parametrize("value", [RULE, "339号", "每周四晚上七点一刻到九点", "只有" + CLOCK, "琴房暗号是蓝鹭"])
def test_only_literal_time_expressions_allowed(value: str) -> None:
    material = {"a": RULE + "琴房暗号是蓝鹭。", "b": REQUEST}
    good = validate_proposal(proposal(), material, set())
    assert good.events[0].time_window is not None
    with pytest.raises(ValueError):
        validate_proposal(proposal(value), material, set())


@pytest.mark.parametrize("literal", ["周二 18:30–20:00", "工作日早上八点半", "每周四晚上七点一刻到八点"])
def test_time_value_is_still_bound_to_both_source_handles(literal: str) -> None:
    data = proposal(literal)
    evidence = {"a": "只限" + literal, "b": REQUEST}
    assert validate_proposal(data, evidence, set()).events[0].time_window.value == literal
    data["events"][0]["time_window"]["request"] = "z"
    with pytest.raises(ValueError):
        validate_proposal(data, evidence, set())


@pytest.mark.parametrize("truncated", ["8:30", "18:30", "18:30–20:00", "20:00"])
def test_do_not_cherry_pick_fragments_of_a_condition(truncated: str) -> None:
    evidence = {"a": "只限周二 18:30–20:00", "b": REQUEST}
    with pytest.raises(ValueError):
        validate_proposal(proposal(truncated), evidence, set())


async def test_time_stays_out_of_the_map_and_follows_its_sources(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = logged_in.client
    window = await _new_session(logged_in)
    for text in (RULE, REQUEST):
        await submit(logged_in, window, text)
    await _publish(logged_in, {"memory": {"gist_mode": "active"}})
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=10),
        ))
    assert (await client.post(BASE + "/refresh", json={"action": "history"})).json()["queued"] == 2

    class ClockRouter(Router):
        async def stream(self, *args, **kwargs):
            self.result = {"回忆": GIST, "依据": ["a", "b"]} if self.calls else proposal()
            if not self.calls:
                self.result["events"][0]["gist"][0]["text"] = GIST + "具体是" + CLOCK
            async for item in super().stream(*args, **kwargs):
                yield item

    router = ClockRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_memory_gist(await latest())
    assert len(router.calls) == 2
    async with session_scope() as db:
        item = (await db.scalars(select(MemoryGist))).one()
        assert CLOCK not in json.dumps(item.evidence, ensure_ascii=False)
        assert item.gist == GIST and item.detail is None

    graph = await client.get("/v1/memory/graph?part=events")
    index = await client.get(BASE)
    descriptor, = index.json()["items"]
    path, rev = f"{BASE}/{descriptor['id']}", descriptor["revision"]
    detail = await client.get(path, params={"revision": rev})
    assert detail.json()["time_source"] == 0
    assert all(CLOCK not in response.text and "339号" not in response.text for response in (graph, index, detail))
    source = await client.get(path + "/source/0", params={"revision": rev})
    assert source.json()["text"] == RULE
    ordinary, text = await render(logged_in, window, "还记得楼下的琴房吗？")
    assert ordinary.memory_ids == [descriptor["id"]] and GIST in text and CLOCK not in text
    for question in ("楼下的琴房不用说具体时间，提一下就好。", "楼下的琴房要收费吗？", "你现在有时间吗？"):
        assert CLOCK not in (await render(logged_in, window, question))[1]
    question = "楼下的琴房周四几点能用？"
    explicit, prompt = await render(logged_in, window, question)
    assert CLOCK in prompt and GIST in prompt and RULE not in prompt and "339号" not in prompt
    assert "未确认预约" in prompt
    assert CLOCK in (await render(logged_in, window, "还记得琴房的可用时段吗？"))[1]
    assert CLOCK in (await render(logged_in, window, "还记得楼下的琴房时间吗？"))[1]
    async with session_scope() as db:
        args = dict(subject_id=logged_in.subject_id, sources=explicit.context_sources, window_id=window)
        assert await projections_current(db, **args)

    other = await _new_session(logged_in)
    assert CLOCK not in (await render(logged_in, other, question))[1]
    from ling.contracts.v1 import Origin, Visibility
    from ling.domains.memory.gist_time import with_requested_times
    from ling.domains.memory.recall import MemoryHit

    async def on_same_hit(query: str) -> str:
        hit = MemoryHit(
            memory_id=descriptor["id"], kind="gist", text=GIST, origin=Origin.external_observation,
            visibility=Visibility.window_private, confidence=1.0, score=1.0, valid_until=None,
            source_window_id=window, source_event_ids=list(explicit.context_sources),
        )
        async with session_scope() as db:
            result, = await with_requested_times(
                db, [hit], subject=logged_in.subject_id, window=window, question=query, retention_days=3650,
            )
        return result.text

    assert CLOCK in await on_same_hit(question)
    for negative in (
        "还记得楼下的琴房吗？几点开始就不用说了。",
        "琴房几点开始不用告诉我，先说地点。",
        "还记得楼下的琴房吗？书局几点关门？",
        "还记得琴房吗，书局几点能用？",
        "琴房什么时候能用先别说。",
    ):
        assert await on_same_hit(negative) == GIST
        assert CLOCK not in (await render(logged_in, window, negative))[1], negative
    plan = {"action": "forget", "position": 1, "revision": rev}
    ticket = (await client.post(path + "/impact", json=plan)).json()["ticket"]
    assert (await client.post(path, json={**plan, "ticket": ticket})).status_code == 200
    assert CLOCK not in (await render(logged_in, window, question))[1]
    async with session_scope() as db:
        assert not await projections_current(db, **args)


async def test_retract_mistaken_inference_while_preserving_original(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ling.infra.models import MemoryGistBatch
    from tests.integration.test_memory_gists import RAW, start

    window = await start(logged_in)
    router = Router()
    router.result["recent"] = {"topic": {"text": "聊到那次下班绕路", "refs": ["a"]}, "open_questions": []}
    with monkeypatch.context() as patch:
        patch.setattr(worker, "_MEMORY_ROUTER", router)
        await worker.handle_memory_gist(await latest())
    async with session_scope() as db:
        old = (await db.scalars(select(MemoryGist))).one()
        assert (await db.get(MemoryGistBatch, old.batch_id)).recent

    correction = "发错聊天了，刚才那条请忽略，那是别人的故事。"
    await submit(logged_in, window, correction)
    payload = await latest()
    assert payload["batch_id"] == old.batch_id
    discard = {"previous": "e0", "source": "a"}
    router.result = {"events": [], "discard": [discard]}
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    with pytest.raises((RuntimeError, ValueError)):
        await worker.handle_memory_gist(payload)
    async with session_scope() as db:
        assert await db.get(MemoryGist, old.id)
    discard["source"] = next(m["id"] for m in router.calls[-1]["messages"] if m["text"] == correction)
    await worker.handle_memory_gist(payload)
    async with session_scope() as db:
        assert not await db.get(MemoryGist, old.id)
        batch = await db.get(MemoryGistBatch, old.batch_id)
        assert not batch.recent and batch.processed == payload["version"]
        assert await db.scalar(select(Message.id).where(Message.text == RAW, Message.retracted_at.is_(None)))


def test_discard_needs_one_known_reference_and_no_parallel_edit() -> None:
    material = {"a": RULE, "b": REQUEST}
    record = {"previous": "e0", "source": "b"}
    update = proposal()
    update["events"][0]["previous"] = "e0"
    for data in (
        {"events": [], "discard": [{**record, "source": "z"}]},
        {"events": [], "discard": [{**record, "previous": "e1"}]},
        {"events": [], "discard": [record, record]},
        {**update, "discard": [record]},
    ):
        with pytest.raises(ValueError):
            validate_proposal(data, material, {"e0"})


@pytest.mark.parametrize("wording", [
    "别记这个时间，之后也不需要提醒。",
    "先不要帮我记住这个时段。",
    "别记了，哪怕我刚说过帮我记住这个时段也作废。",
    "天气凉了，帮我记住花卉市场的新地址。",
    "下次帮我记着楼下那家奶茶店的开门时间。",
    "我记得这个时间段，你也是吗？",
    "帮我记住收件地址，这个时段还要看情况。",
])
def test_model_cannot_invent_a_request_for_a_time_window(wording: str) -> None:
    from ling.domains.memory.gist_proposal import TimeWindow
    from ling.domains.memory.gist_time import locate_time_window

    source = Message(id="source", text=RULE, role="user", sequence=1)
    form = TimeWindow(value=CLOCK, source="a", request="b")

    def check(text: str):
        proof = Message(id="other", text=text, role="user", sequence=2)
        return locate_time_window(form, {"a": source, "b": proof})

    assert check(REQUEST)
    with pytest.raises(ValueError):
        check(wording)


def test_no_request_cannot_be_supplied_by_the_event_itself() -> None:
    from ling.domains.memory.gist_proposal import TimeWindow
    from ling.domains.memory.gist_time import locate_time_window

    source = Message(id="self", text="我昨天21:36离开了公园。", role="user", sequence=1)
    form = TimeWindow(value="21:36", source="a", request="a")
    with pytest.raises(ValueError):
        locate_time_window(form, {"a": source})
    source.text = "以后每周二21:36才开门，帮我记住这个时间。"
    form.value = "每周二21:36"
    assert locate_time_window(form, {"a": source})["source"] == source.id


@pytest.mark.parametrize("literal", [
    "每周三晚七点到八点", "周三晚7点到8点", "每周三早晨七点到八点", "周三早七点", "早晨八点",
    "周三 7 点至 8 点", "星期三19时至20时", "上午七点到八点", "周末19:15–20:00",
])
def test_time_cannot_bypass_abstraction_if_model_omits_the_pointer(literal: str) -> None:
    from ling.domains.memory.gist_proposal import needs_compaction

    data = proposal()
    event = data["events"][0]
    del event["time_window"]
    event["gist"][0]["text"] = f"旁听生现在{literal}能借琴。"
    event["detail"] = {"text": f"开放时间{literal}。", "refs": ["a"]}
    inputs = {"a": "这学期能用的时间只有" + literal + "。", "b": REQUEST}
    prepared = validate_proposal(data, inputs, set(), before_compaction=True)
    assert needs_compaction(prepared.events[0], inputs)
    assert prepared.events[0].detail is None
    event["title"]["text"] = "琴房" + literal
    with pytest.raises(ValueError, match="title"):
        validate_proposal(data, inputs, set(), before_compaction=True)


def test_miniature_quote_in_a_title_is_not_a_summary() -> None:
    material = {"a": RULE + "我总觉得那是整座城抱不住的一池月光。", "b": REQUEST}
    data = proposal()
    data["events"][0]["title"]["text"] = "一池月光"
    assert validate_proposal(data, material, set()).events
    data["events"][0]["title"]["text"] = "整座城抱不住的一池月光"
    with pytest.raises(ValueError, match="title"):
        validate_proposal(data, material, set())


def test_metaphor_does_not_trigger_clock_compression() -> None:
    from ling.domains.memory.gist_proposal import needs_compaction

    material = {"a": RULE, "b": REQUEST}
    data = proposal()
    data["events"][0]["gist"][0]["text"] = "对方说离开琴房只是一时兴起，一点也不后悔。"
    prepared = validate_proposal(data, material, set())
    assert not needs_compaction(prepared.events[0], material)


@pytest.mark.parametrize("fragment", [
    "站台写着216号，乍看像公交站。", "她管这种星光叫给天空缝钮扣。", "就像给一直在躲雨的人披上围巾。",
])
def test_optional_detail_should_not_preserve_numbers_or_distinctive_wording(fragment: str) -> None:
    data = proposal()
    material = {"a": RULE, "b": REQUEST + "远处站台写了216号，把头顶那片光叫作给天空缝钮扣，"
                "像给一直在躲雨的人送了件外套。"}
    event = data["events"][0]
    event["detail"] = {"text": "想起雨停后那阵琴声。", "refs": ["b"]}
    assert validate_proposal(data, material, set()).events[0].detail
    event["detail"]["text"] = fragment
    checked = validate_proposal(data, material, set()).events[0]
    assert checked.detail is None and checked.gist[0].text == GIST


def test_shift_request_and_reminder_are_distinct() -> None:
    from ling.domains.memory.gist_proposal import TimeWindow
    from ling.domains.memory.gist_time import locate_time_window

    shift = "每周日早上八点四十到九点二十五"
    material = Message(id="1", role="user", sequence=1, text="以后" + shift + "要去值班。")
    request = Message(id="2", role="user", sequence=2, text="把我这个班记牢啊。这一段得空出来，不用提醒。")
    window = TimeWindow(value=shift, source="a", request="b")
    assert locate_time_window(window, {"a": material, "b": request})["request"] == "2"
    request.text = "我不需要你记牢这段时间。"
    with pytest.raises(ValueError):
        locate_time_window(window, {"a": material, "b": request})
    material.text += "还有，帮我记住取件地址。"
    window.request = "a"
    with pytest.raises(ValueError):
        locate_time_window(window, {"a": material, "b": request})
