"""An old summary and a live conversation can support the same recollection."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select, update

from ling import worker
from ling.domains.memory.gist_store import TOPIC, projections_current
from ling.infra.db import session_scope
from ling.infra.models import (
    ActorAccount,
    MemoryEpisode,
    MemoryGist,
    MemoryGistBatch,
    MemoryRow,
    Message,
    OutboxEvent,
    utcnow,
)
from ling.kernel.context import ContextCompiler
from ling.ports.config import MemoryPolicy
from tests.integration.test_astrbot_memory_import import (
    HEADERS,
    NATIVE_HEADERS,
    PREFIX,
    _bind,
    _native_archive,
    _native_entry,
)
from tests.integration.test_memory_gists import GIST, Router, consolidate, latest, start
from tests.integration.test_memory_policy import _new_session, _publish

pytestmark = pytest.mark.w0_web

HISTORY = "/v1/memory/gists/history"
GRAPH = "/v1/memory/graph"
EARLY = "在旧书店外的银杏树下，用蓝色铅笔画了一张街景。"


async def _upload(env, text=EARLY, path="", key="before"):
    c = env.client
    data = _native_archive(_native_entry(key, content=text))
    p = await c.post(PREFIX + "/preview" + path, content=data, headers=HEADERS)
    assert p.status_code == 200, p.text
    preview = p.json()
    assert preview["accepted"] == 1, preview
    result = await c.post(PREFIX + "/commit" + path, content=data, headers={
        **NATIVE_HEADERS, "X-Ling-Import-Token": preview["confirmation_token"],
    })
    assert result.status_code == 200, result.text
    assert result.json()["imported"] == 1
    return preview, result.json()


async def _job() -> dict:
    async with session_scope() as db:
        payload = await db.scalar(select(OutboxEvent.payload).where(
            OutboxEvent.topic == TOPIC, OutboxEvent.payload["imports"].is_not(None),
        ).order_by(OutboxEvent.created_at.desc()).limit(1))
        assert payload and EARLY not in str(payload)
        return payload


async def _compile(env, window, query="还记得银杏树下的蓝色铅笔吗？", **changes):
    async with session_scope() as db:
        compiled = await ContextCompiler(
            db, memory_policy=MemoryPolicy(**{"gist_mode": "active", **changes}),
        ).compile(subject_id=env.subject_id, window_id=window, user_text=query)
        return "\n".join(m.content for m in compiled.annotated), compiled.context_sources


async def _index(env):
    result = await env.client.get("/v1/memory/gists")
    assert result.status_code == 200, result.text
    return result.json()["items"]


async def test_preexisting_import_reaches_history_and_context_without_inventing_a_turn(logged_in, monkeypatch):
    env, c = logged_in, logged_in.client
    await _bind(env)
    _, receipt = await _upload(env)
    assert receipt["queued"] == 0
    async with session_scope() as db:
        assert not await db.scalar(select(func.count()).select_from(Message))
        assert not await db.scalar(select(func.count()).select_from(MemoryEpisode))
        # Pre-upgrade rows have no information about the current role.
        original = (await db.scalars(select(MemoryRow))).one()
        original.import_source = {k: v for k, v in original.import_source.items() if not k.startswith("target_")}
        old_id = original.id
    window = await start(env, "off")
    async with session_scope() as db:
        await db.execute(update(Message).values(created_at=Message.created_at - timedelta(days=7)))
    await _publish(env, {"memory": {"gist_mode": "active"}})
    preview = (await c.get(HISTORY)).json()
    assert preview["eligible"] == 2 and preview["imports"]["eligible"] == 1, preview
    job = (await c.post(HISTORY, json={"action": "start"})).json()
    await worker.handle_memory_gist({"sweep": job["run"], "step": 0})
    after = (await c.get(HISTORY)).json()
    assert after["projected"] == after["queued"] == 1 and after["eligible"] == 0
    model = Router()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_memory_gist(await latest())
    assert len(model.calls) == 1 and "银杏树" not in str(model.calls)
    items = await _index(env)
    assert {i["kind"] for i in items} == {"archive", "history"}
    old = next(i for i in items if i["kind"] == "archive")
    original = await c.get(f"/v1/memory/gists/{old['id']}/source/0?revision=1")
    assert original.status_code == 200 and original.json()["role"] == "archive"
    assert original.json()["memory_id"] == old_id and original.json()["text"] == EARLY
    text, refs = await _compile(env, window, "还记得旧书店外的银杏树、蓝色铅笔和路灯倒影吗？")
    assert "画了一张街景" in text and "旧插件摘要" in text and GIST in text, text
    assert not any(ref == "message:" + old_id for ref in refs)
    assert (await c.get(GRAPH)).json()["total_events"] == 2
    for policy in ({"max_injected_memories": 0}, {"gist_mode": "records"}):
        assert "画了一张街景" not in (await _compile(env, window, **policy))[0]
    assert "画了一张街景" not in (await _compile(env, await _new_session(env)))[0]


async def test_late_import_idempotence_correction_and_forget(logged_in, monkeypatch):
    env, c = logged_in, logged_in.client
    await _bind(env)
    window = await consolidate(env, monkeypatch)
    preview, receipt = await _upload(env)
    assert preview["window_id"] == window and receipt["queued"] == 1, (preview, receipt)
    payload = await _job()
    await worker.handle_memory_gist(payload)
    await worker.handle_memory_gist(payload)
    assert len(await _index(env)) == 2
    text, refs = await _compile(env, window)
    assert "画了一张街景" in text and any(r.startswith("gist:") for r in refs), text
    async with session_scope() as db:
        assert await projections_current(db, sources=refs, subject_id=env.subject_id, window_id=window)
    response = await c.post("/v1/memory/" + payload["imports"][0] + "/supersede", json={
        "text": "在旧书店外的银杏树下用红色铅笔画了一只小猫。", "reason": "记错了颜色和画的内容",
    })
    assert response.status_code == 200, response.text
    async with session_scope() as db:
        assert not await projections_current(db, sources=refs, subject_id=env.subject_id, window_id=window)
    await worker.handle_memory_gist(payload)
    await worker.handle_memory_gist(await _job())
    text, refs = await _compile(env, window, "还记得银杏树下的铅笔吗？")
    assert "一只小猫" in text and "一张街景" not in text
    old = next(i for i in await _index(env) if i["kind"] == "archive")
    url = "/v1/memory/gists/" + old["id"]
    action = {"action": "forget", "position": 0, "revision": old["revision"]}
    review = await c.post(url + "/impact", json=action)
    assert review.status_code == 200, review.text
    forgotten = await c.post(url, json={**action, "ticket": review.json()["ticket"]})
    assert forgotten.status_code == 200, forgotten.text
    assert [i["kind"] for i in await _index(env)] == ["live"]
    async with session_scope() as db:
        assert not await db.scalar(select(MemoryGist.id).where(MemoryGist.gist.contains("小猫")))
        assert not await projections_current(db, sources=refs, subject_id=env.subject_id, window_id=window)
    assert (await c.get(HISTORY)).json()["eligible"] == 0


async def test_import_needs_unambiguous_private_destination_and_current_proof(logged_in):
    env, c = logged_in, logged_in.client
    binding = await _bind(env)
    await _publish(env, {"memory": {"gist_mode": "active"}})
    w1, w2 = await _new_session(env), await _new_session(env)
    p, r = await _upload(env)
    assert {w["id"] for w in p["windows"]} == {w1, w2}
    assert r["queued"] == 0
    assert (await c.get(HISTORY)).json()["imports"]["needs_window"] == 1
    assert (await c.post(HISTORY, json={"action": "start", "scope": "imports"})).status_code == 404
    job = (await c.post(HISTORY, json={"action": "start", "scope": "imports", "window_id": w1})).json()
    await worker.handle_memory_gist({"sweep": job["run"], "step": 0})
    assert len(await _index(env)) == 1
    assert "画了一张街景" not in (await _compile(env, w2))[0]
    _, refs = await _compile(env, w1)
    async with session_scope() as db:
        account = await db.get_one(ActorAccount, binding)
        account.revoked_at = utcnow()
    assert not await _index(env)
    assert (await c.get(HISTORY)).json()["imports"]["covered"] == 0
    async with session_scope() as db:
        assert not await projections_current(db, sources=refs, subject_id=env.subject_id, window_id=w1)
        assert await db.scalar(select(MemoryGistBatch.id).where(MemoryGistBatch.kind == "archive"))


async def test_shared_clue_and_confirmed_place_link_both_directions(logged_in, monkeypatch):
    env, c = logged_in, logged_in.client
    await _bind(env)
    window = await consolidate(env, monkeypatch)
    async with session_scope() as db:
        await db.execute(update(Message).values(created_at=Message.created_at - timedelta(days=7)))
        episode = (await db.scalars(select(MemoryEpisode.id))).one()
    await _upload(env)
    job = await _job()
    await worker.handle_memory_gist(job)
    graph = (await c.get(GRAPH)).json()
    assert graph["total_events"] == 2 and graph["total_themes"] == 1, graph
    theme = graph["themes"][0]
    assert theme["summary_origin"] == "shared_topic" and theme["summary"] == "旧书店", theme
    detail = await c.get(GRAPH + "/themes/" + theme["id"])
    assert len(detail.json()["events"]) == 2
    for event in graph["events"]:
        row = (await c.get(GRAPH + "/events/" + event["id"])).json()["experience"]
        assert len(row["related"]) == 1 and row["related"][0]["label"] == "旧书店"
        assert row["id"] != row["related"][0]["id"]
    for query in ("还记得蓝色铅笔吗？", "还记得雨后路灯的倒影吗？"):
        text, refs = await _compile(env, window, query)
        assert "画了一张街景" in text and GIST in text, text
        assert len([r for r in refs if r.startswith("gist:")]) == 2
    label = {"kind": "place", "name": "旧书店"}
    old_id = job["imports"][0]
    first = await c.post(f"/v1/memory/{old_id}/objects", json=label)
    assert first.status_code == 200
    second = await c.post(f"/v1/memory/{episode}/objects", json={**label, "object_id": first.json()["entity_id"]})
    assert second.status_code == 200
    current = (await c.get(GRAPH)).json()
    assert current["themes"][0]["summary_origin"] == "shared_object"
    assert (await c.get(GRAPH + "/themes/" + theme["id"])).status_code == 404
    old = next(i for i in await _index(env) if i["kind"] == "archive")
    url = "/v1/memory/gists/" + old["id"]
    assert (await c.post(url, json={"action": "mute", "revision": 1})).status_code == 200
    assert not (await c.get(GRAPH)).json()["themes"]
    assert "画了一张街景" not in (await _compile(env, window, "还记得雨后路灯的倒影吗？"))[0]
    assert (await c.post(url, json={"action": "resume", "revision": 2})).status_code == 200
    assert len((await c.get(GRAPH)).json()["themes"]) == 1


async def test_paged_history_resumes_without_reviving_muted_or_removed_summaries(logged_in, monkeypatch):
    from ling.domains.memory import gist_history

    env, c = logged_in, logged_in.client
    monkeypatch.setattr(gist_history, "PAGE", 1)
    await _bind(env)
    await _upload(env)
    await _upload(env, "去广场看了露天电影。", key="second")
    await _upload(env, "回家路上顺便买了早餐。" * 30, key="long")
    await _publish(env, {"memory": {"gist_mode": "active"}})
    w = await _new_session(env)
    preview = (await c.get(HISTORY)).json()["imports"]
    assert preview["eligible"] == 2 and preview["needs_model"] == 1
    job = (await c.post(HISTORY, json={"action": "start", "scope": "imports", "window_id": w})).json()
    payload = {"sweep": job["run"], "step": 0}
    await worker.handle_memory_gist(payload)
    await worker.handle_memory_gist(payload)
    assert len(await _index(env)) == 1
    await c.post(HISTORY, json={"action": "pause", "run": job["run"]})
    await worker.handle_memory_gist({**payload, "step": 1})
    assert len(await _index(env)) == 1
    await c.post(HISTORY, json={"action": "resume", "run": job["run"]})
    await worker.handle_memory_gist({**payload, "step": 3})
    items = await _index(env)
    assert len(items) == 2
    url = "/v1/memory/gists/" + items[0]["id"]
    review = {"revision": 1, "action": "remove"}
    ticket = (await c.post(url + "/impact", json=review)).json()["ticket"]
    assert (await c.post(url, json={**review, "ticket": ticket})).status_code == 200
    assert (await c.get(HISTORY)).json()["eligible"] == 0
    assert len(await _index(env)) == 1
    async with session_scope() as db:
        assert await db.scalar(select(func.count()).select_from(MemoryRow)) == 3


async def test_legacy_direct_read_invalidates_pending_reply_when_owner_retracts(logged_in):
    from ling.kernel import pending_reply

    env, c = logged_in, logged_in.client
    await _bind(env)
    await _upload(env)
    w = await _new_session(env)
    text, refs = await _compile(env, w, gist_mode="off")
    assert "画了一张街景" in text
    assert any(ref.startswith("archive:") for ref in refs)
    async with session_scope() as db:
        assert await pending_reply.projections_current(db, sources=refs, subject_id=env.subject_id, window_id=w)
        old = (await db.scalars(select(MemoryRow.id))).one()
    r = await c.post(f"/v1/memory/{old}/retract", json={"reason": "撤回摘要"})
    assert r.status_code == 200, r.text
    async with session_scope() as db:
        assert not await pending_reply.projections_current(db, sources=refs, subject_id=env.subject_id, window_id=w)
