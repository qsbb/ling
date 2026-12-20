"""A draft reference must survive the final request, the commit and visibility checks."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.proactive.unsent_drafts import UnsentDraft, UnsentDraftStore
from ling.infra import db
from ling.infra.models import Message, OutboxEvent, Subject, Turn
from ling.kernel import turn
from ling.kernel.autonomy import SILENCE_MARKER
from ling.models.fake import FakeProvider
from ling.ports.model import ModelChunk
from tests.integration.conftest import read_sse
from tests.integration.test_audience_snapshot import _window
from tests.integration.test_turn_settlement import _facts, _fault
from tests.integration.test_unsent_draft_outcomes import THOUGHT, _draft, _record

pytestmark = pytest.mark.w0_web

OTHER = "我听着呢。"
QUESTION = "能听我说一下今天的烦心事吗？"


async def _send(env, window, token="first"):
    res = await env.client.post(
        f"/v1/sessions/{window}/turns", json={"text": QUESTION, "client_turn_id": token},
    )
    assert res.status_code == 200
    return await read_sse(res)


def _answer(monkeypatch, text, *, before=None):
    requests = []

    async def stream(self, request):
        if request.profile.startswith("dialogue"):
            requests.append(any(
                m.role == "system" and "曾想发给对方" in m.content and THOUGHT in m.content
                for m in request.messages
            ))
            if before:
                before()
        yield ModelChunk(delta=text)
        yield ModelChunk(done=True, finish_reason="stop")

    monkeypatch.setattr(FakeProvider, "stream", stream)
    return requests


@pytest.mark.parametrize("reply,crop,mentioned", [
    (OTHER, False, False), (THOUGHT, False, True), (THOUGHT[:-2], False, False),
    (SILENCE_MARKER, False, False), (THOUGHT, True, False),
])
async def test_final_web_request_and_retained_reply(logged_in, monkeypatch, reply, crop, mentioned):
    env = logged_in
    store = _draft(env)
    before = store.path.read_bytes()
    during = []
    requests = _answer(monkeypatch, reply, before=lambda: during.append(store.path.read_bytes()))
    with monkeypatch.context() as patch:
        if crop:
            original = turn._repair_model_messages

            def cut(messages):
                return [
                    replace(m, content=m.content.replace(THOUGHT, "…")) if m.role == "system" else m
                    for m in original(messages)
                ]

            patch.setattr(turn, "_repair_model_messages", cut)
        events = await _send(env, await _window(env))
    assert events[-1][0] == "turn.completed" and requests == [not crop]
    tid = events[0][1]["turn_id"]
    _, _, replies, facts = await _facts(tid)
    if reply == SILENCE_MARKER:
        assert not replies and facts[0].payload["message_id"] is None
    else:
        assert len(replies) == 1 and replies[0].text == reply
    item = await _record(env)
    assert (item["selected_for_prompt"], item["mentioned"]) == (not crop, mentioned)
    assert during == [before]
    rows = store.list_drafts(subject_id=env.subject_id, include_mentioned=True)
    if not crop:
        assert (rows[0].prompt_turn_id, rows[0].prompt_attempt) == (tid, 1)
    assert THOUGHT not in json.dumps(facts[0].payload, ensure_ascii=False)
    await _send(env, await _window(env), "next")
    assert requests == [not crop, crop]


@pytest.mark.parametrize("mode", ["event", "commit", "ack", "unknown"])
async def test_draft_commit_boundary_and_retry(logged_in, monkeypatch, mode):
    env = logged_in
    store = _draft(env)
    before = store.path.read_bytes()
    requests = _answer(monkeypatch, THOUGHT)
    with monkeypatch.context() as patch:
        hits = _fault(patch, mode)
        events = await _send(env, await _window(env))
    tid = events[0][1]["turn_id"]
    assert hits == [mode] and requests == [True]
    saved, _, answers, _ = await _facts(tid)
    if mode != "ack":
        assert store.path.read_bytes() == before
    if mode in {"event", "commit"}:
        assert not answers and events[-1][0] == "turn.failed" and saved.state == "failed"
        retry = await read_sse(await env.client.post(f"/v1/turns/{tid}/retry"))
        assert requests == [True, True] and retry[-1][0] == "turn.completed"
    else:
        assert saved.state == "completed" and answers[0].text == THOUGHT
        if mode == "unknown":
            assert events[-1][0] == "turn.checking"
            await _recover(env, monkeypatch)
        else:
            assert events[-1][0] == "turn.completed"
    item, = store.list_drafts(subject_id=env.subject_id, include_mentioned=True)
    assert item.mentioned and item.prompt_turn_id == tid and item.prompt_attempt == len(requests)


async def _recover(env, monkeypatch):
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    claim = await worker.claim_next_outbox_event(only_topic="living.project")
    assert claim and claim.subject_id == env.subject_id
    payload = json.dumps(claim.payload, ensure_ascii=False)
    assert THOUGHT not in payload and QUESTION not in payload and "曾想发给对方" not in payload
    assert await worker._run_claim(claim)
    assert await worker.claim_next_outbox_event(only_topic="living.project") is None


@pytest.mark.parametrize("changed", ["none", "forgotten", "withdrawn", "retry", "replaced", "source"])
async def test_file_retry_rechecks_the_committed_facts(logged_in, monkeypatch, changed):
    env = logged_in
    store = _draft(env)
    before = store.path.read_bytes()
    requests = _answer(monkeypatch, THOUGHT)
    errors = []

    def unavailable(*args, **kwargs):
        errors.append(1)
        raise OSError("temporary fault")

    with monkeypatch.context() as patch:
        patch.setattr(UnsentDraftStore, "record_outcome", unavailable)
        events = await _send(env, await _window(env))
    assert events[-1][0] == "turn.completed" and requests == [True]
    assert errors == [1] and store.path.read_bytes() == before
    tid = events[0][1]["turn_id"]
    _, source, answers, _ = await _facts(tid)
    async with db.session_scope() as session:
        job, = (await session.scalars(select(OutboxEvent).where(
            OutboxEvent.topic == "living.project", OutboxEvent.state == "pending",
        ))).all()
        assert job.subject_id == env.subject_id
        if changed == "forgotten":
            (await session.get(Subject, env.subject_id)).forget_generation += 1
        elif changed == "withdrawn":
            (await session.get(Message, answers[0].id)).recalled_at = datetime.now(UTC)
        elif changed == "source":
            (await session.get(Message, source.id)).retracted_at = datetime.now(UTC)
        elif changed == "retry":
            (await session.get(Turn, tid)).attempt += 1
        elif changed == "replaced":
            now = datetime.now(UTC)
            store.add_draft(UnsentDraft("replacement", env.subject_id, THOUGHT, "新版", now, now + timedelta(hours=1)))
    await _recover(env, monkeypatch)
    item, = store.list_drafts(subject_id=env.subject_id, include_mentioned=True)
    assert item.mentioned == item.selected_for_prompt == (changed == "none")
