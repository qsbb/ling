"""Check resumable history, owner-confirmed retention and cross-batch life cycles."""

import pytest
from sqlalchemy import func, select

from ling import worker
from ling.domains.audience import AudienceSnapshot
from ling.domains.memory import gist_history
from ling.infra.db import session_scope
from ling.infra.models import MemoryGistBatch, Message
from ling.kernel.memory_tools import recall_experience, recall_memory_lookup
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gist_library import BASE
from tests.integration.test_memory_gists import RAW, consolidate, start, submit
from tests.integration.test_memory_policy import _publish

pytestmark = pytest.mark.w0_web


async def test_history_pause_resume_and_idempotence(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(gist_history, "PAGE", 1)
    client = logged_in.client
    origin = await start(logged_in, mode="off")
    await submit(logged_in, origin, "桥那边的小店在卖桂花糕。")
    await _publish(logged_in, {"memory": {"gist_mode": "active"}})
    path = BASE + "/history"
    assert (await client.get(path)).json()["eligible"] == 2
    assert (await client.get(path)).json()["state"] == "idle"
    job = (await client.post(path, json={"action": "start"})).json()
    assert job["state"] == "running" and job["queued"] == 0
    run = job["run"]
    assert (await client.post(path, json={"action": "start"})).json()["run"] == run

    async def page(step):
        await worker.handle_memory_gist({"sweep": run, "step": step})
        return (await client.get(path)).json()

    first = await page(0)
    assert first["queued"] == 1 and first["eligible"] == 1
    assert await page(0) == first
    assert (await client.post(path, json={"action": "pause", "run": "unrelated"})).status_code == 404
    assert (await client.post(path, json={"action": "pause", "run": run})).json()["state"] == "paused"
    assert (await page(1))["queued"] == 1
    assert (await client.post(path, json={"action": "resume", "run": run})).json()["state"] == "running"
    last = await page(3)
    assert last["state"] == "complete" and last["queued"] == 2 and last["eligible"] == 0
    assert (await page(3)) == last
    async with session_scope() as db:
        batch = (await db.scalars(select(MemoryGistBatch))).one()
        assert batch.kind == "history" and len(batch.message_ids) == 2
    new = (await client.post(path, json={"action": "start"})).json()
    assert (await client.post(path, json={"run": new["run"], "action": "cancel"})).json()["state"] == "cancelled"
    await worker.handle_memory_gist({"sweep": new["run"], "step": 0})
    assert (await client.get(path)).json()["state"] == "cancelled"


async def test_keep_only_confirmed_gist(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch):
    window = await consolidate(logged_in, monkeypatch)
    client = logged_in.client
    item, = (await client.get(BASE)).json()["items"]
    path = f"{BASE}/{item['id']}/retain"
    original = f"{BASE}/{item['id']}/source/0?revision=1"
    data = {"title": "雨里的街", "gist": "记得雨后那排路灯。", "revision": 1}
    preview = (await client.post(path, json=data)).json()
    assert preview["turns"] == 1 and (await client.get(original)).json()["text"] == RAW
    from datetime import datetime

    from ling.domains.memory import gist_retain

    assert preview["events"] == 1 and preview["stops_memory_use"]
    confirm = dict(data, ticket=preview["ticket"])
    with monkeypatch.context() as patch:
        expires = datetime.fromisoformat(preview["expires_at"])
        patch.setattr(gist_retain, "utcnow", lambda: expires)
        assert (await client.post(path, json=confirm)).status_code == 422
    remove = (await client.post(path.removesuffix("retain") + "impact", json={
        "revision": 1, "action": "remove",
    })).json()
    assert (await client.post(path, json={**data, "ticket": remove["ticket"]})).status_code == 422
    assert (await client.post(path, json={**confirm, "gist": "记得街上的雨。"})).status_code == 422
    assert (await client.get(original)).status_code == 200
    result = await client.post(path, json=confirm)
    assert result.status_code == 200, result.text
    assert (await client.post(path, json=confirm)).status_code == 404
    assert (await client.get(original)).status_code == 404
    current, = (await client.get(BASE)).json()["items"]
    assert current["kind"] == "confirmed" and current["source_count"] == 0
    assert current["id"] != item["id"]
    async with session_scope() as db:
        assert await db.scalar(select(func.count()).select_from(Message).where(
            Message.text == RAW, Message.memory_hidden_at.is_not(None),
        )) == 1
        audience = await AudienceSnapshot.freeze(
            db, subject_id=logged_in.subject_id, window_id=window, window_visibility="subject_private",
        )
    assert data["gist"] in await recall_memory_lookup({"query": "路灯"}, audience=audience)
    assert RAW not in await recall_experience(
        {"query": "路灯"}, audience=audience, requested_text="我说路灯的原话是什么？",
    )
    assert (await client.get(BASE + "/history")).json()["eligible"] == 0


async def test_everyday_experiences_form_one_revocable_impression(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
):
    from datetime import timedelta

    from ling.infra.models import MemoryGist, OutboxEvent
    from tests.integration.test_memory_gists import Router, latest, proposal

    client = logged_in.client
    window = await consolidate(logged_in, monkeypatch)
    async with session_scope() as db:
        first = (await db.scalars(select(MemoryGistBatch))).one()
        first.last_at -= timedelta(days=8)
        initial = (await db.scalars(select(MemoryGist))).one()
        initial.mentioned_at = first.last_at
        original_key = initial.id
    await submit(logged_in, window, "最近晚上不走那边了，我改去天桥等最后一趟电车。")
    payload = await latest()
    router = Router()
    router.result = proposal("最近改到天桥看末班电车了。")
    router.result["events"][0]["title"]["text"] = "天桥的电车"
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_memory_gist(payload)
    async with session_scope() as db:
        task = await db.scalar(select(OutboxEvent.payload).where(OutboxEvent.payload["period"].as_string().is_not(None)))
        assert task and task["period"] == payload["batch_id"]
    replacement = "以前看雨后路灯，后来改去天桥等电车。"
    router.result = {"memories": [
        {"kind": "update", "title": "换了晚上的去处", "gist": replacement, "refs": ["e0", "e1"]},
    ]}
    await worker.handle_memory_gist(task)
    assert len(router.calls) == 2 and RAW not in str(router.calls[-1])
    await worker.handle_memory_gist(task)
    assert len(router.calls) == 2
    result = (await client.get(BASE)).json()
    row, = result["items"]
    assert row["kind"] == "period" and row["relation"] == "update" and row["source_count"] == 2
    assert result["total"] == 1
    async with session_scope() as db:
        audience = await AudienceSnapshot.freeze(
            db, subject_id=logged_in.subject_id, window_id=window, window_visibility="subject_private",
        )
    assert replacement in await recall_memory_lookup({"query": "路灯"}, audience=audience)
    old_edit = {"action": "correct", "revision": 1, "title": "下班时的夜色", "gist": "曾经看过街上的灯。"}
    # An old editor must reload its base after the merge. Underlying incidents
    # remain available under the authorized period detail, without the transcript.
    assert (await client.post(f"{BASE}/{original_key}", json=old_edit)).status_code == 409
    detail = await client.get(f"{BASE}/{row['id']}?revision=1")
    assert detail.status_code == 200 and RAW not in detail.text
    related = detail.json()["related"]
    assert len(related) == 2 and all("gist" not in event for event in related)
    fresh = next(e["revision"] for e in related if e["id"] == original_key)
    assert fresh > 1
    edit = await client.post(f"{BASE}/{original_key}", json={**old_edit, "revision": fresh})
    assert edit.status_code == 200, edit.text
    assert (await client.get(f"{BASE}/{row['id']}?revision=1")).status_code == 404
    assert replacement not in await recall_memory_lookup({"query": "路灯"}, audience=audience)
    assert (await client.get(BASE)).json()["total"] == 2
