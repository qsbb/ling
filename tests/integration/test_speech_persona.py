"""A voice from the past belongs to the persona that actually spoke."""

import pytest

from ling.infra.db import session_scope
from ling.kernel.pending_reply import projections_current
from ling.models.fake import FakeProvider
from ling.ports.model import ModelChunk
from tests.integration.conftest import read_sse
from tests.integration.test_audience_snapshot import _window
from tests.integration.test_self_account import FIRST, _prompt, _read, _say
from tests.integration.test_turn_settlement import _facts
from tests.integration.test_window_dialogue_policy import preview_operation, save_operation

pytestmark = pytest.mark.w0_web


async def _select(env, wid, pid):
    body = {"set": {"persona_id": pid}, "clear": []}
    preview = await preview_operation(env, wid, body)
    assert preview.status_code == 200, preview.text
    response = await save_operation(env, wid, body, preview.json()["preview_token"])
    assert response.status_code == 200, response.text
    assert response.json()["fields"]["persona_id"]["effective"] == pid


async def _role(env):
    response = await env.client.post(
        "/v1/personas", json={"display_name": "书店新职员", "system_prompt": "负责收拾旧书。"},
    )
    assert response.status_code == 201, response.text
    return response.json()["persona_id"]


async def _valid(env, wid, refs):
    async with session_scope() as db:
        return await projections_current(db, sources=refs, subject_id=env.subject_id, window_id=wid)


@pytest.mark.parametrize("mode", ["another", "empty", "unchanged"])
async def test_live_quote_rechecks_session_persona_after_the_prompt(logged_in, monkeypatch, mode):
    env = logged_in
    wid, _, _ = await _say(env, monkeypatch, FIRST)
    system, refs = await _prompt(env, wid)
    assert FIRST in system and await _valid(env, wid, refs)
    if mode != "unchanged":
        await _select(env, wid, await _role(env) if mode == "another" else None)
    assert await _valid(env, wid, refs) == (mode == "unchanged")
    assert bool((await _read(env, wid))["entries"]) == (mode == "unchanged")
    assert (FIRST in (await _prompt(env, wid))[0]) == (mode == "unchanged")


async def test_the_selected_persona_can_return_to_its_words_after_an_edit(logged_in, monkeypatch):
    env = logged_in
    pid = await _role(env)
    wid = await _window(env)
    await _select(env, wid, pid)
    await _say(env, monkeypatch, FIRST, where=wid)
    for edited in (False, True):
        if edited:
            response = await env.client.put(f"/v1/personas/{pid}", json={"system_prompt": "还负责装订。"})
            assert response.status_code == 200
        original = (await _read(env, wid))["entries"]
        assert [row["quote"] for row in original] == [FIRST]
        assert not (await _read(env))["entries"]
        system, refs = await _prompt(env, wid, persona_id=pid)
        assert FIRST in system and await _valid(env, wid, refs)


@pytest.mark.parametrize("switch", [False, True])
async def test_switch_before_the_first_visible_word(logged_in, monkeypatch, switch):
    env = logged_in
    wid, _, _ = await _say(env, monkeypatch, FIRST)
    other = await _role(env)
    systems = []

    async def answer(self, request):
        if request.profile.startswith("dialogue"):
            systems.append([m.content for m in request.messages if m.role == "system"])
            yield ModelChunk(delta="因为盛夏很热。")
            if switch:
                await _select(env, wid, other)
        yield ModelChunk(done=True, finish_reason="stop")

    monkeypatch.setattr(FakeProvider, "stream", answer)
    events = await read_sse(await env.client.post(
        f"/v1/sessions/{wid}/turns", json={"client_turn_id": "why", "text": "为什么？"},
    ))
    assert systems and FIRST in str(systems[0])
    assert ("盛夏" in str(events)) is not switch
    _, _, replies, _ = await _facts(events[0][1]["turn_id"])
    assert ("盛夏" in str([row.text for row in replies])) is not switch


@pytest.mark.parametrize("quote", [False, True])
async def test_prior_persona_is_not_the_current_speaker(logged_in, monkeypatch, quote):
    env = logged_in
    wid, source, original = await _say(env, monkeypatch, FIRST)
    pid = await _role(env)
    await _select(env, wid, pid)
    seen = []

    async def answer(self, request):
        if request.profile.startswith("dialogue"):
            seen.extend((m.role, m.content) for m in request.messages)
            yield ModelChunk(delta="我正在给旧书包封皮。")
        yield ModelChunk(done=True, finish_reason="stop")

    monkeypatch.setattr(FakeProvider, "stream", answer)
    body = {"client_turn_id": "after_switch", "text": "说到哪了？"}
    if quote:
        body["reply_to_message_id"] = original.id
    events = await read_sse(await env.client.post(f"/v1/sessions/{wid}/turns", json=body))
    assert "包封皮" in str(events)
    assert any(source.text in text and role == "user" for role, text in seen)
    mentions = [(role, text) for role, text in seen if FIRST in text]
    if quote:
        assert len(mentions) == 1
        assert mentions[0][0] == "user" and "另一位角色" in mentions[0][1]
    else:
        assert not mentions
    history = await env.client.get(f"/v1/sessions/{wid}/messages")
    assert history.status_code == 200 and FIRST in history.text
