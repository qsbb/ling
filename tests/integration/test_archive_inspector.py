"""Owners can verify the result for one historical source without re-uploading it."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import ActorAccount, MemoryRow, utcnow
from tests.integration.test_archive_gists import HISTORY, _compile, _index, _job, _upload
from tests.integration.test_archive_processing import LONG, QUOTE, _setup
from tests.integration.test_astrbot_memory_import import _bind
from tests.integration.test_memory_gists import latest
from tests.integration.test_memory_policy import _new_session, _publish

pytestmark = pytest.mark.w0_web
BASE = "/v1/memory/gists/imports/"


async def _entry(text: str | None = None) -> str:
    async with session_scope() as db:
        q = select(MemoryRow.id).where(MemoryRow.import_key.is_not(None))
        if text:
            q = q.where(MemoryRow.text == text)
        return BASE + (await db.scalars(q)).one()


async def test_import_window_survives_a_competing_history_scan_until_projection(logged_in):
    env, c = logged_in, logged_in.client
    await _bind(env)
    await _publish(env, {"memory": {"gist_mode": "active"}})
    first, other = await _new_session(env), await _new_session(env)
    _, receipt = await _upload(env, path="?window_id=" + first)
    assert receipt["queued"] == 1
    # Another scan must not pick up a row while its original worker is pending.
    assert (await c.get(HISTORY, params={"window_id": other})).json()["imports"]["eligible"] == 0
    job = (await c.post(HISTORY, json={"action": "start", "scope": "imports", "window_id": other})).json()
    await worker.handle_memory_gist({"sweep": job["run"], "step": 0})
    assert not await _index(env)
    url = await _entry()
    state = (await c.get(url)).json()
    assert state["state"] == "queued" and state["window_id"] == first
    assert (await c.get(url, params={"window_id": other})).status_code == 404
    await worker.handle_memory_gist(await _job())
    assert "街景" in (await _compile(env, first))[0]
    assert "街景" not in (await _compile(env, other))[0]


async def test_inspect_and_project_only_one_import_and_respect_a_decision(logged_in):
    env, c = logged_in, logged_in.client
    proof = await _bind(env)
    await _upload(env, "旧书店外，银杏树的叶子黄了。")
    await _upload(env, "春天要到海边写生。", key="unselected")
    url = await _entry("旧书店外，银杏树的叶子黄了。")
    assert (await c.get(url)).json()["state"] == "disabled"
    await _publish(env, {"memory": {"gist_mode": "active"}})
    first, other = await _new_session(env), await _new_session(env)
    state = (await c.get(url)).json()
    assert state["state"] == "choose" and not state.get("scope_ref")
    plan = (await c.get(url, params={"window_id": first})).json()
    assert plan["state"] == "ready" and not plan.get("model")
    payload = {"window_id": first, "scope_ref": plan["scope_ref"]}
    assert (await c.post(url, json={**payload, "window_id": other})).status_code == 409
    response = await c.post(url, json=payload)
    assert response.status_code == 200 and response.json()["state"] == "processed", response.text
    [item] = response.json()["items"]
    assert len(await _index(env)) == 1 and "银杏树" in item["title"]
    assert (await c.post(url, json=payload)).status_code == 409
    assert (await c.post("/v1/memory/gists/" + item["id"], json={"revision": 1, "action": "mute"})).status_code == 200
    current = (await c.get(url)).json()
    assert current["items"][0]["muted"] and current["items"][0]["revision"] == 2
    assert current["window_id"] == first and not current.get("scope_ref")
    async with session_scope() as db:
        binding = await db.get_one(ActorAccount, proof)
        binding.revoked_at = utcnow()
    result = await c.get(url)
    assert result.status_code == 404 and "银杏树" not in result.text


async def test_individual_long_summary_consent_does_not_authorize_a_second_file(logged_in, monkeypatch):
    env, c = logged_in, logged_in.client
    window, model = await _setup(env, monkeypatch)
    url = await _entry()
    await _upload(env, LONG + "另一次去的。", key="unselected")
    other = await _entry(LONG + "另一次去的。")
    state = (await c.get(url)).json()
    assert state["state"] == "needs_model" and state["characters"] == len(LONG)
    payload = {"window_id": window, "scope_ref": state["scope_ref"], "model_ref": state["model"]["model_ref"]}
    assert (await c.post(url, json=payload)).status_code == 403
    payload["allow_model_transfer"] = True
    assert (await c.post(other, json=payload)).status_code == 409
    assert (await c.post(url, json=payload)).json()["state"] == "queued"
    assert not model.calls and not await _index(env)
    await worker.handle_memory_gist(await latest())
    current = (await c.get(url)).json()
    assert len(model.calls) == 1 and "".join(model.calls[0]["summary"].values()) == LONG
    assert current["state"] == "processed" and current["items"][0]["title"] == QUOTE[:-1]
    assert (await c.get(other)).json()["state"] == "needs_model"


async def test_first_generation_imports_need_the_original_owner_private_session(logged_in):
    env, c = logged_in, logged_in.client
    await _bind(env)
    for i in range(3):
        await _upload(env, f"旧书店的第{i}个故事。", key=f"r{i}")
    async with session_scope() as db:
        rows = list(await db.scalars(select(MemoryRow).order_by(MemoryRow.text)))
        for i, row in enumerate(rows):
            old = {k: row.import_source[k] for k in (
                "source", "platform", "bot_qq", "owner_qq", "session_id", "record_id", "memory_type",
            )}
            if i:
                old["session_id"] = ("qq:GroupMessage:" + old["owner_qq"]) if i == 1 else "qq:FriendMessage:99887766"
            row.import_source = old
        actual = rows[0].id
    await _publish(env, {"memory": {"gist_mode": "active"}})
    await _new_session(env)
    preview = (await c.get(HISTORY)).json()["imports"]
    assert preview["eligible"] == 1
    assert (await c.get(BASE + actual)).json()["state"] == "ready"
