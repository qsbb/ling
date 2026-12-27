"""The model sees only approved historical summaries. A partial result has no readers."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.memory import archive_model
from ling.infra.db import session_scope
from ling.infra.models import EntityRow, MemoryGist, MemoryGistBatch, MemoryRow
from ling.kernel import archive_generation
from tests.integration.test_archive_gists import HISTORY, _compile, _index, _upload
from tests.integration.test_astrbot_memory_import import BOT_QQ, OWNER_QQ, _bind
from tests.integration.test_memory_gists import Router, latest
from tests.integration.test_memory_policy import _new_session, _publish

pytestmark = pytest.mark.w0_web

QUOTE = "在青苔街旧书店外画了银杏，把画送到画展报名，尚未公布入选结果。"
TAIL = "收养了一只名叫曲奇的三花猫，常拍它趴在窗台看鸟的样子。"
FILLER = "路上和朋友聊了一下天气，接着各自回家。"
LONG = QUOTE + FILLER * 15
EVENT = {"title": "画展的报名", "gist": "青苔街的银杏画已投稿，结果当时还未知。",
         "objects": [{"kind": "place", "name": "青苔街"}], "quote": QUOTE}
SECOND = {"title": "收养曲奇", "gist": "对方给领回来的猫曲奇拍了些窗边照。", "quote": TAIL}


def _groups(text: str, start: int = 0) -> dict:
    lines = archive_generation.numbered(archive_generation.section(text, start))
    assert lines
    return {i: {QUOTE: "银杏画", TAIL: "曲奇"}.get(line) for i, line in lines.items()}


async def _setup(env, monkeypatch, text=LONG):
    await _bind(env)
    await _publish(env, {"memory": {"gist_mode": "active"}})
    w = await _new_session(env)
    router = Router()
    first = archive_generation.section(text, 0)
    router.result = _groups(text) if archive_generation.numbered(first) else {"events": [EVENT]}
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    plan, receipt = await _upload(env, text)
    assert receipt["queued"] == 0 and plan["needs_model"] == 1 and not router.calls
    return w, router


async def _request(env, w):
    state = (await env.client.get(HISTORY, params={"window_id": w})).json()
    info = state["imports"]
    assert info["needs_model"] >= 1 and info["model_characters"] >= len(LONG)
    assert info["model"] and info["model"]["destination"] and info["model"]["model_id"]
    return {"action": "start", "scope": "imports", "window_id": w, "scope_ref": info["scope_ref"],
            "allow_model_transfer": True, "model_ref": info["model"]["model_ref"]}


async def _run_sweep(env, req):
    c = env.client
    start = await c.post(HISTORY, json=req)
    assert start.status_code == 200, start.text
    await worker.handle_memory_gist({"sweep": start.json()["run"], "step": 0})
    state = (await c.get(HISTORY)).json()
    assert state["state"] == "complete", state
    return state


async def test_long_summary_requires_current_destination_and_exact_approved_set(logged_in, monkeypatch):
    env = logged_in
    w, router = await _setup(env, monkeypatch)
    req = await _request(env, w)
    without = await _run_sweep(env, {"action": "start", "window_id": w})
    assert not without["queued"] and without["imports"]["needs_model"] == 1 and not router.calls
    for changes, status in [
        ({"allow_model_transfer": False}, 403), ({"model_ref": "x" * 64}, 409),
        ({"scope_ref": "y" * 64}, 409),
    ]:
        assert (await env.client.post(HISTORY, json={**req, **changes})).status_code == status
    start = await env.client.post(HISTORY, json=req)
    await _upload(env, "后传的另一份材料" + LONG, key="after")
    await worker.handle_memory_gist({"sweep": start.json()["run"], "step": 0})
    pending = (await env.client.get(HISTORY)).json()
    assert pending["imports"]["needs_model"] == 1 and pending["queued"] == 1
    assert not await _index(env)
    job = await latest()
    await worker.handle_memory_gist(job)
    await worker.handle_memory_gist(job)
    assert len(router.calls) == 1
    assert set(router.calls[0]) == {"summary", "persona"}
    assert "".join(router.calls[0]["summary"].values()) == LONG
    assert all(x not in str(router.calls) for x in (BOT_QQ, OWNER_QQ, "后传的另一份材料"))
    [event] = await _index(env)
    assert event["kind"] == "archive"
    response = await env.client.get(f"/v1/memory/gists/{event['id']}/source/0?revision=1")
    original = response.json()
    assert original["role"] == "archive" and original["span"] == [0, len(QUOTE)]
    async with session_scope() as db:
        assert not await db.scalar(select(EntityRow.id))
    text, _ = await _compile(env, w, "青苔街的银杏画怎么样了？")
    assert QUOTE in text and FILLER not in text
    assert (await env.client.post(HISTORY, json=req)).status_code == 409


async def test_processing_resumes_at_last_verified_boundary_and_hides_partial_results(logged_in, monkeypatch):
    env = logged_in
    text = QUOTE + FILLER * 110 + TAIL
    w, router = await _setup(env, monkeypatch, text)
    await _run_sweep(env, await _request(env, w))
    first = await latest()
    await worker.handle_memory_gist(first)
    assert len(router.calls) == 1
    initial = "".join(router.calls[0]["summary"].values())
    assert initial.endswith("。") and TAIL not in initial
    second = await latest()
    assert second["batch_id"] == first["batch_id"] and second["version"] == 2
    await worker.handle_memory_gist(first)
    assert not await _index(env) and len(router.calls) == 1
    valid = _groups(text, len(initial))
    for invalid in ({}, {**valid, "0": "未授权的编号"}, {**valid, "1": {}}, {**valid, "1": "无效\x00文字"}):
        router.result = invalid
        with pytest.raises(RuntimeError, match="依据校验") as failure:
            await worker.handle_memory_gist(second)
        assert TAIL not in str(failure.value)
    async with session_scope() as db:
        assert not await db.scalar(select(MemoryGist.id)) and not await db.scalar(select(EntityRow.id))
        b = await db.get_one(MemoryGistBatch, first["batch_id"])
        assert not b.processed and b.basis["cursor"] == len(initial)
        assert QUOTE not in json.dumps(b.basis, ensure_ascii=False)
    router.result = valid
    await worker.handle_memory_gist(second)
    assert len(await _index(env)) == 2
    assert initial + "".join(router.calls[-1]["summary"].values()) == text
    assert all(r == router.calls[-1] for r in router.calls[1:])
    async with session_scope() as db:
        b = await db.get_one(MemoryGistBatch, first["batch_id"])
        assert b.processed == b.version == 2 and b.sealed and "drafts" not in b.basis


async def test_destination_change_requires_reapproval_and_midflight_forgetting_wins(logged_in, monkeypatch):
    env = logged_in
    w, router = await _setup(env, monkeypatch)
    await _run_sweep(env, await _request(env, w))
    stale = await latest()
    monkeypatch.setattr(archive_model, "destination", lambda _: {
        "model_id": "changed", "model_ref": "1" * 64, "destination": "example.test",
    })
    await worker.handle_memory_gist(stale)
    assert not router.calls
    await _run_sweep(env, await _request(env, w))
    current = await latest()
    assert current["batch_id"] != stale["batch_id"]
    async with session_scope() as db:
        source = await db.scalar(select(MemoryRow.id))
    stream = router.stream

    async def interrupted(*args, **kwargs):
        async for frame in stream(*args, **kwargs):
            yield frame
        assert (await env.client.post(f"/v1/memory/{source}/forget")).status_code == 200

    monkeypatch.setattr(router, "stream", interrupted)
    await worker.handle_memory_gist(current)
    assert len(router.calls) == 1 and not await _index(env)
    async with session_scope() as db:
        assert not await db.scalar(select(MemoryGistBatch.id))
        assert not await db.scalar(select(EntityRow.id))


def test_piece_boundaries_preserve_text_for_very_long_single_lines():
    text = "语" * 2300 + "\n" + QUOTE + FILLER * 350 + ("🐾。\n" * 900) + "\n" * 300 + "完"
    remaining = text
    while remaining:
        part = archive_generation.section(text, len(text) - len(remaining))
        assert part.text and len(part.text) <= 2000 and remaining.startswith(part.text)
        numbered = archive_generation.numbered(part)
        if numbered:
            assert "".join(numbered.values()) == part.text
            outputs = archive_generation.grouped(dict.fromkeys(numbered, "同一主题"), part, numbered)
            segments = [text[item["start"]:item["end"]] for item in outputs]
            assert "".join(segments) == part.text and all(0 < len(s) <= 240 for s in segments)
        remaining = remaining[len(part.text):]
        assert part.final == (not remaining)


async def test_grouping_never_publishes_invented_outcomes_or_uncited_neighbors(logged_in, monkeypatch):
    env = logged_in
    entry = "🐾那次投稿的银杏画收到了回信。只知道收件成功，入选结果尚未公布。"
    middle = FILLER * 15
    source = entry + "\n" + middle + "\n" + entry + "\n" + TAIL
    window, router = await _setup(env, monkeypatch, source)
    parts = archive_generation.numbered(archive_generation.section(source, 0))
    assert parts
    repeated = [n for n, s in parts.items() if s.strip() == entry]
    assert len(repeated) == 2
    # The first copy and uninteresting lines were omitted. An invented
    # label must not enter the title, gist, object index, or the recall text.
    wrong = "银杏画已经入选"
    router.result = {n: wrong if n == repeated[-1] else "曲奇" if v == TAIL else None for n, v in parts.items()}
    await _run_sweep(env, await _request(env, window))
    await worker.handle_memory_gist(await latest())
    items = await _index(env)
    assert len(items) == 2 and wrong not in str(items)
    event = next(item for item in items if "投稿" in item["title"])
    path = f"/v1/memory/gists/{event['id']}"
    info = (await env.client.get(path + "?revision=1")).json()
    assert info["gist"] == entry
    original = (await env.client.get(path + "/source/0?revision=1")).json()
    assert original["span"][0] == source.rindex(entry)
    text, _ = await _compile(env, window, "上次投稿的银杏画有结果了吗？")
    assert entry in text and all(value not in text for value in (wrong, FILLER, TAIL))
    async with session_scope() as db:
        assert not await db.scalar(select(EntityRow.id))


def test_grouping_reuses_adjacent_evidence_without_crossing_a_skipped_sentence():
    text = "约好去写生。下雨延期了。今天还没定时间。中午聊了天气。之后决定不再改期。"
    part = archive_generation.section(text, 0)
    parts = archive_generation.numbered(part)
    assert parts and len(parts) == 5
    labels = dict.fromkeys(reversed(parts), "写生")
    labels["4"] = None
    groups = archive_generation.grouped(labels, part, parts)
    assert [text[g["start"]:g["end"]] for g in groups] == [
        "约好去写生。下雨延期了。今天还没定时间。", "之后决定不再改期。",
    ]
    assert all("gist" not in g and "title" not in g for g in groups)


async def test_explicit_cue_can_find_only_the_cited_span_of_an_unbroken_line(logged_in, monkeypatch):
    env = logged_in
    entry = "🐾小日记，" + QUOTE[:-1] + "，" + (FILLER[:-1] + "，") * 15 + TAIL
    w, router = await _setup(env, monkeypatch, entry)
    await _run_sweep(env, await _request(env, w))
    task = await latest()
    for invalid in (
        {**SECOND, "quote": QUOTE}, {**SECOND, "objects": [{"name": "凭空造的名字", "kind": "person"}]},
        {**SECOND, "gist": "对方收养了86只猫。"},
    ):
        router.result = {"events": [invalid]}
        with pytest.raises(RuntimeError, match="依据校验") as failure:
            await worker.handle_memory_gist(task)
        assert TAIL not in str(failure.value)
    router.result = {"events": [{**EVENT, "quote": QUOTE[:-1]}, SECOND]}
    await worker.handle_memory_gist(task)
    assert all(r["summary"] == entry for r in router.calls)
    async with session_scope() as db:
        assert (await db.scalars(select(EntityRow.name))).all() == ["青苔街"]
    # The model kept the painting but did not include the name of the bookshop.
    question = "你还记得旧书店外的事吗？"
    text, _ = await _compile(env, w, question)
    assert EVENT["gist"] in text and SECOND["gist"] not in text and QUOTE[:-1] not in text, text
    text, _ = await _compile(env, w, "你还记得朋友聊的天气吗？")
    assert EVENT["gist"] not in text and SECOND["gist"] not in text and FILLER not in text
    [item] = [i for i in await _index(env) if i["title"] == EVENT["title"]]
    r = await env.client.post("/v1/memory/gists/" + item["id"], json={
        "action": "correct", "revision": item["revision"], "title": "银杏画",
        "gist": "银杏画参加了征集，结果还不清楚。",
    })
    assert r.status_code == 200, r.text
    assert "银杏画参加" not in (await _compile(env, w, question))[0]
