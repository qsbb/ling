"""The optional comparison reads only the pair and keeps every original dependency."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select, update

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import MemoryGistBatch, MemoryRow, Message, OutboxEvent
from tests.integration.test_archive_gists import GRAPH, HISTORY, _compile, _index, _job, _upload
from tests.integration.test_astrbot_memory_import import BOT_QQ, OWNER_QQ, _bind
from tests.integration.test_memory_gists import GIST, RAW, Router, consolidate
from tests.integration.test_memory_policy import _new_session

pytestmark = pytest.mark.w0_web

OLD = "要给美术社画夜景明信片，想等雨停以后去找一找水里的灯影。"
REVIEW = {"kind": "followup", "title": "夜景取材", "gist": "为明信片寻灵感，后来去看了积水里的灯光。",
          "refs": ["e0", "e1"]}
BASE = "/v1/memory/gists/"
DEBUG = "/v1/memory/recall-debug"


async def setup(env, monkeypatch, text=OLD):
    await _bind(env)
    w = await consolidate(env, monkeypatch)
    await _upload(env, text)
    await worker.handle_memory_gist(await _job())
    items = {i["kind"]: i for i in await _index(env)}
    assert set(items) == {"archive", "live"}
    model = (await env.client.get(HISTORY)).json()["imports"]["model"]
    router = Router()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    router.result = {"memories": [REVIEW]}
    body = {
        "revision": 1, "other_id": items["live"]["id"], "other_revision": 1, "model_ref": model["model_ref"],
        "allow_model_transfer": True,
    }
    return w, router, BASE + items["archive"]["id"], body


async def job():
    async with session_scope() as db:
        return (await db.scalars(select(OutboxEvent.payload).where(
            OutboxEvent.payload["archive_review"].as_string().is_not(None),
        ))).one()


async def test_pair_status_distinguishes_waiting_interrupted_and_no_link(logged_in, monkeypatch):
    env, c = logged_in, logged_in.client
    _, router, url, body = await setup(env, monkeypatch)

    async def current():
        response = await c.get(url + "/review?revision=1")
        assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
        assert "fake private error" not in response.text and "archive_review" not in response.text
        [choice] = response.json()["items"]
        return choice.get("review_state")

    assert not await current()
    assert (await c.post(url + "/review", json=body)).status_code == 200
    assert await current() == "pending" and not router.calls
    first = await job()
    router.result = {"memories": [{**REVIEW, "kind": "update", "refs": ["e0"]}]}
    with pytest.raises(RuntimeError, match="未通过核对"):
        await worker.handle_memory_gist(first)
    assert len(await _index(env)) == 2
    async with session_scope() as db:
        await db.execute(update(OutboxEvent).where(
            OutboxEvent.payload["archive_review"].as_string() == first["archive_review"],
        ).values(state="dead", last_error="fake private error"))
    assert await current() == "interrupted"
    assert (await c.post(url + "/review", json=body)).json()["state"] == "pending"
    assert await current() == "pending"
    async with session_scope() as db:
        latest_job = (await db.scalars(select(OutboxEvent.payload).where(
            OutboxEvent.payload["archive_review"].as_string() == first["archive_review"],
            OutboxEvent.state == "pending",
        ))).one()
    router.result = {"memories": []}
    await worker.handle_memory_gist(latest_job)
    assert await current() == "empty"
    assert (await c.post(url + "/review", json=body)).json()["state"] == "reviewed"
    assert len(router.calls) == 2 and len(await _index(env)) == 2
    # A new revision is a different comparison. Do not inherit the old verdict.
    assert (await c.post(BASE + body["other_id"], json={
        "action": "correct", "revision": 1, "title": "取材", "gist": "那次绕路看了路灯。",
    })).status_code == 200
    assert not await current()


async def test_selected_pair_creates_a_two_way_continuation_outside_shared_keywords(logged_in, monkeypatch):
    env, c = logged_in, logged_in.client
    w, router, url, body = await setup(env, monkeypatch)
    assert not (await c.get(url + "?revision=1")).json().get("related")
    options = (await c.get(url + "/review", params={"revision": 1, "q": "倒影"})).json()
    assert options["model"]["model_ref"] == body["model_ref"]
    assert [item["gist"] for item in options["items"]] == [GIST]
    assert not (await c.get(url + "/review", params={"revision": 1, "q": "不同的线索"})).json()["items"]
    for changes, status in [
        ({"allow_model_transfer": False}, 403), ({"model_ref": "z" * 64}, 409),
        ({"other_revision": 2}, 409), ({"other_id": url.split("/")[-1]}, 409),
    ]:
        assert (await c.post(url + "/review", json={**body, **changes})).status_code == status
    for _ in range(2):
        response = await c.post(url + "/review", json=body)
        assert response.status_code == 200 and response.json()["state"] == "pending", response.text
    task = await job()
    assert not router.calls and OLD not in str(task)
    await worker.handle_memory_gist(task)
    await worker.handle_memory_gist(task)
    assert len(router.calls) == 1
    observation = router.calls[0]
    assert {e["origin"] for e in observation["experiences"]} == {"旧插件摘要", "本地经历"}
    assert [e["memory"] for e in observation["experiences"]] == [OLD, GIST]
    assert all(value not in str(observation) for value in (RAW, OWNER_QQ, BOT_QQ, body["other_id"]))
    graph = (await c.get(GRAPH)).json()
    assert graph["total_events"] == 2 and graph["total_themes"] == 1, graph
    [theme] = graph["themes"]
    assert theme["summary_origin"] == "followup" and len(theme["event_ids"]) == 2
    for item in (url, BASE + body["other_id"]):
        [link] = (await c.get(item + "?revision=1")).json()["related"]
        assert link["via"] == "followup" and link["label"] == REVIEW["title"]
    text, _ = await _compile(env, w, "你还记得美术社的明信片吗？")
    assert OLD in text and RAW in text and GIST not in text  # recent turn already supplies the scene
    async with session_scope() as db:
        await db.execute(update(Message).values(created_at=Message.created_at - timedelta(days=7)))
    text, _ = await _compile(env, w, "你还记得美术社的明信片吗？")
    assert OLD in text and GIST in text and RAW not in text, text
    assert (await c.post(url + "/review", json=body)).json()["state"] == "reviewed"
    [choice] = (await c.get(url + "/review?revision=1")).json()["items"]
    assert choice["review_state"] == "reviewed"
    async with session_scope() as db:
        period = (await db.scalars(select(MemoryGistBatch).where(MemoryGistBatch.kind == "period"))).one()
        assert len(period.import_ids) == 1 and period.message_ids
    r = await c.post(f"/v1/memory/{period.import_ids[0]}/forget")
    assert r.status_code == 200, r.text
    assert not (await c.get(GRAPH)).json()["themes"]
    assert [i["kind"] for i in await _index(env)] == ["live"]
    await worker.handle_memory_gist(task)
    assert len(router.calls) == 1


async def test_muted_while_waiting_comparison_skips_transfer_and_write(logged_in, monkeypatch):
    env, c = logged_in, logged_in.client
    _, router, url, body = await setup(env, monkeypatch)
    assert (await c.post(url + "/review", json=body)).status_code == 200
    task = await job()
    assert (await c.post(url, json={"action": "mute", "revision": 1})).status_code == 200
    await worker.handle_memory_gist(task)
    assert not router.calls
    assert (await c.post(url + "/review", json={**body, "revision": 2})).status_code == 409


async def test_revision_and_old_context_are_retired_after_confirmed_replacement(logged_in, monkeypatch):
    from ling.kernel.pending_reply import projections_current

    env, c = logged_in, logged_in.client
    old = "原先只想下班后乘青鸟专线直接回家，不打算绕道。"
    w, router, url, body = await setup(env, monkeypatch, old)
    _, refs = await _compile(env, w, "还记得下班后直接回家吗？")
    assert any(ref.startswith("gist:") for ref in refs)
    assert (await c.post(url + "/review", json=body)).status_code == 200
    router.result = {"memories": [{
        **REVIEW, "kind": "update", "title": "改道看灯", "gist": "原想直接回家，后来为看路灯倒影走了远路。",
    }]}
    await worker.handle_memory_gist(await job())
    [event] = await _index(env)
    assert event["relation"] == "update" and event["kind"] == "period"
    text, _ = await _compile(env, w, "还记得下班直接回家和路灯倒影的事吗？")
    assert router.result["memories"][0]["gist"] in text, text
    # A user can still ask by the old plan. Only the superseding account
    # can be injected, even when it no longer mentions the bus route.
    question = "还记得青鸟专线吗？"
    text, _ = await _compile(env, w, question)
    assert router.result["memories"][0]["gist"] in text and old not in text, text
    async with session_scope() as db:
        assert not await projections_current(db, sources=refs, subject_id=env.subject_id, window_id=w)
    updated = "下班顺路看了路灯。"
    response = await c.post(BASE + event["id"], json={
        "action": "correct", "revision": event["revision"], "title": "看灯", "gist": updated,
    })
    assert response.status_code == 200, response.text
    text, _ = await _compile(env, w, question)
    assert old not in text and updated not in text
    # Separating the originals must not undo a later decision from the owner.
    assert (await c.post(BASE + event["id"], json={"action": "unmerge", "revision": 2})).status_code == 422
    assert not (await c.get(BASE + event["id"] + "?revision=2")).json().get("can_unmerge")


@pytest.mark.parametrize("relation", ["merge", "update"])
async def test_undo_mistaken_pair_restores_both_originals_even_after_replay(logged_in, monkeypatch, relation):
    from sqlalchemy import delete

    from ling.domains.memory.gist_decisions import Decision
    from ling.domains.memory.restore_privacy import ForgetState
    from ling.infra.models import MemoryGist, MemoryGistDecision
    from ling.kernel.pending_reply import projections_current
    from ling.kernel.restore_privacy import replay_forgetting

    env, c = logged_in, logged_in.client
    w, router, path, body = await setup(env, monkeypatch)
    command = {"action": "unmerge", "revision": 1}
    assert (await c.post(path, json=command)).status_code == 422
    first = {item["id"] for item in await _index(env)}
    assert (await c.post(path + "/review", json=body)).status_code == 200
    router.result = {"memories": [{**REVIEW, "kind": relation}]}
    comparison = await job()
    await worker.handle_memory_gist(comparison)
    [group] = await _index(env)
    url = BASE + group["id"]
    detail = (await c.get(url + "?revision=1")).json()
    assert detail.get("can_unmerge") and {link["id"] for link in detail["related"]} == first
    assert (await c.post(url, json={**command, "revision": 2})).status_code == 409
    async with session_scope() as db:
        previous = await db.get_one(MemoryGist, group["id"])
        basis = (await db.get_one(MemoryGistBatch, previous.batch_id)).basis
    text, refs = await _compile(env, w, "那张夜景明信片是怎么取材的？")
    assert REVIEW["gist"] in text
    assert (await c.post(url, json=command)).status_code == 200
    await worker.handle_memory_gist(comparison)
    assert len(router.calls) == 1
    assert {item["id"] for item in await _index(env)} == first
    assert (await c.get(url + "?revision=1")).status_code == 404
    text, _ = await _compile(env, w, "你还记得美术社的明信片吗？")
    assert OLD in text and REVIEW["gist"] not in text
    async with session_scope() as db:
        assert not await projections_current(db, sources=refs, subject_id=env.subject_id, window_id=w)
        state = ForgetState(decisions=[
            Decision.model_validate(row) for row in await db.scalars(select(MemoryGistDecision))
        ])
        assert len(state.decisions) == 1 and OLD not in state.model_dump_json()
        # Simulate restoring the snapshot from just before the owner separated them.
        batch = await db.get_one(MemoryGistBatch, previous.batch_id)
        batch.version = batch.processed = 1
        batch.basis = basis
        await db.execute(delete(MemoryGistDecision))
        await db.merge(previous)
    assert [e["id"] for e in await _index(env)] == [group["id"]]
    for _ in range(2):
        async with session_scope() as db:
            await replay_forgetting(db, ForgetState.model_validate_json(state.model_dump_json()))
        assert {item["id"] for item in await _index(env)} == first


async def test_debug_recall_in_real_private_window_and_aggregate_view_are_distinct(logged_in, monkeypatch):
    env, c = logged_in, logged_in.client
    w, router, _, _ = await setup(env, monkeypatch, "在旧书店外给美术社画夜景明信片。")
    other = await _new_session(env)
    windows = await c.get(DEBUG + "/windows")
    assert windows.status_code == 200 and windows.json()["gist_mode"] == "active"
    assert {i["id"] for i in windows.json()["windows"]} == {w, other}
    query = {"scope": "private", "query": "还记得美术社的明信片吗？"}
    for extra in ({}, {"scope": "group"}, {"window_id": other}):
        outside = await c.post(DEBUG, json={**query, **extra})
        assert outside.status_code == 200 and GIST not in outside.text
    for extra in ({"scope": "group", "window_id": w}, {"window_id": "absent"}):
        denied = await c.post(DEBUG, json={**query, **extra})
        assert denied.status_code == 404
    inside = await c.post(DEBUG, json={**query, "window_id": w})
    assert inside.status_code == 200, inside.text
    assert len(inside.json()["hits"]) == 2 and all(h["kind"] == "gist" for h in inside.json()["hits"])
    diag = inside.json()["diagnostics"]
    assert diag["episode_fetched"] == 0 and diag["gist_candidates"] == 2
    by_origin = {h["has_archive"]: h["text"] for h in inside.json()["hits"]}
    assert "美术社" in by_origin[True] and GIST in by_origin[False]
    assert "旧插件摘要" in inside.text and GIST in inside.text and not router.calls
    async with session_scope() as db:
        assert await db.scalar(select(MemoryRow.access_count)) == 0


async def test_direct_and_linked_match_count_the_same_experience_only_once(logged_in, monkeypatch):
    from tests.integration.test_archive_gists import EARLY
    from tests.integration.test_archive_processing import QUOTE

    env = logged_in
    w, _, _, _ = await setup(env, monkeypatch, EARLY)
    await _upload(env, QUOTE, key="drawing")
    await worker.handle_memory_gist(await _job())
    actual = (await env.client.post(DEBUG, json={
        "scope": "private", "window_id": w, "query": "还记得银杏树下的蓝色铅笔吗？",
    })).json()
    assert len(await _index(env)) == 3
    assert len({h["memory_id"] for h in actual["hits"]}) == 3
    assert sum(h["has_archive"] for h in actual["hits"]) == 2
    assert actual["diagnostics"]["gist_candidates"] == 3


async def test_later_update_retires_dependent_review_but_preserves_the_other_source(logged_in, monkeypatch):
    from ling.domains.memory.gist_store import projections_current

    env, c = logged_in, logged_in.client
    w, router, url, body = await setup(env, monkeypatch)
    assert (await c.post(url + "/review", json=body)).status_code == 200
    await worker.handle_memory_gist(await job())
    async with session_scope() as db:
        await db.execute(update(Message).values(created_at=Message.created_at - timedelta(days=7)))
        previous = (await db.scalars(select(MemoryGistBatch).where(MemoryGistBatch.kind == "period"))).one()
    text, refs = await _compile(env, w, "你还记得美术社的明信片吗？")
    assert GIST in text and f"gist:{previous.id}:{previous.version}" in refs
    await _upload(env, text="拍的夜景参考图后来寄给了美术社，明信片不用再画了。", key="after")
    await worker.handle_memory_gist(await _job())
    [new] = [i for i in await _index(env) if i["kind"] == "archive" and not url.endswith(i["id"])]
    second = {**body, "other_id": new["id"], "other_revision": new["revision"]}
    response = await c.post(url + "/review", json=second)
    assert response.status_code == 200, response.text
    async with session_scope() as db:
        task = (await db.scalars(select(OutboxEvent.payload).where(
            OutboxEvent.payload["pair"][new["id"]].as_integer() == new["revision"],
        ))).one()
    router.result = {"memories": [{
        **REVIEW, "kind": "update", "gist": "本想画明信片，后来改寄夜景参考图。", "title": "改寄夜景参考图",
    }]}
    await worker.handle_memory_gist(task)
    items = await _index(env)
    assert {i["title"] for i in items if i["kind"] == "period"} == {"改寄夜景参考图"}
    assert any(i["id"] == body["other_id"] for i in items)
    async with session_scope() as db:
        assert not await projections_current(db, sources=refs, subject_id=env.subject_id, window_id=w)
