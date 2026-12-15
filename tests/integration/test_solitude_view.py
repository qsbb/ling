"""A private life note stays with the active persona and depends on live sources."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.api.routes import activity_continuity
from ling.infra.db import session_scope
from ling.infra.models import User
from tests.integration.test_solitude import THOUGHT, _desk, _history, _start
from tests.integration.test_solitude import route as route

pytestmark = pytest.mark.w0_web
PATH = "/v1/life/reflection"
CLEAR = f"{PATH}/clear"


@pytest.fixture
async def visible(logged_in, route, monkeypatch):
    monkeypatch.setattr(activity_continuity, "utcnow", lambda: route.now)
    paths = _desk(logged_in)
    route.answers.append({"reflection": THOUGHT})
    payload = await _start(logged_in, route.now)
    await worker.handle_activity_intent_consider(payload)
    visible = await logged_in.client.get(PATH)
    assert visible.status_code == 200 and visible.headers["cache-control"] == "no-store"
    activity_id = payload["source_activity_id"]
    assert visible.json() == {"text": THOUGHT, "kind": "reflection", "activity_id": activity_id}
    return paths, {"expected_activity_id": activity_id}


async def test_access_requires_owner_and_same_origin_write(logged_in, visible):
    _, body = visible
    client = logged_in.client
    response = await client.post(CLEAR, json=body, headers={"Origin": "https://elsewhere.example"})
    assert response.status_code == 403
    assert (await client.get(PATH)).json()["text"] == THOUGHT
    async with session_scope() as db:
        owner = await db.scalar(select(User).where(User.subject_id == logged_in.subject_id))
        owner.role = "member"
    denied = await client.get(PATH)
    assert denied.status_code == 403 and THOUGHT not in denied.text
    assert (await client.post(CLEAR, json=body)).status_code == 403
    assert (await _history())[-1].text == THOUGHT


async def test_view_does_not_fall_back_or_expose_another_persona(logged_in, visible):
    _, body = visible
    client = logged_in.client
    new_id = (await client.post("/v1/personas", json={"display_name": "画家"})).json()["persona_id"]
    assert (await client.post(f"/v1/personas/{new_id}/activate")).status_code == 200
    assert (await client.get(PATH)).json() is None
    assert (await client.post(CLEAR, json=body)).status_code == 409
    assert (await _history())[-1].text == THOUGHT


async def test_unavailable_work_does_not_expose_or_mutate_text_on_get(logged_in, visible):
    paths, body = visible
    paths[-1].unlink()
    assert (await logged_in.client.get(PATH)).json() is None
    assert (await logged_in.client.post(CLEAR, json=body)).status_code == 409
    assert (await _history())[-1].text == THOUGHT


async def test_stale_view_cannot_delete_newer_note_and_clear_preserves_originals(logged_in, route, visible):
    paths, stale = visible
    client = logged_in.client
    route.now += timedelta(days=1)
    route.answers.append({"outcome": "question", "text": "开头要不要再改？"})
    await worker.handle_activity_intent_consider(await _start(logged_in, route.now))
    assert (await client.post(CLEAR, json=stale)).status_code == 409
    note = (await client.get(PATH)).json()
    assert note["kind"] == "question" and note["text"] == "开头要不要再改？"
    assert (await client.post(CLEAR, json={"expected_activity_id": note["activity_id"]})).status_code == 204
    assert (await client.get(PATH)).json() is None
    history = await _history()
    assert len(history) == 2 and all(row.text is None and not row.sources for row in history)
    assert all(path.exists() for path in paths)


async def test_inflight_result_cannot_restore_a_cleared_note(logged_in, route, visible):
    _, body = visible
    route.now += timedelta(days=1)
    route.answers.append({"reflection": "刚想到的另一件事。"})
    cleared = []

    async def clear_during_request(_):
        cleared.append((await logged_in.client.post(CLEAR, json=body)).status_code)

    route.before_reply = clear_during_request
    await worker.handle_activity_intent_consider(await _start(logged_in, route.now))
    assert cleared == [204] and THOUGHT in route.entries[-1]
    assert (await logged_in.client.get(PATH)).json() is None
    [row] = await _history()
    assert row.text is None
