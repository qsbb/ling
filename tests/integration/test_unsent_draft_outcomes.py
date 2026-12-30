"""An unsent thought is neither a statement nor a receipt."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from ling.domains.proactive.unsent_drafts import (
    UNSENT_DRAFTS_FILENAME,
    UnsentDraft,
    UnsentDraftStore,
)
from ling.infra.db import session_scope
from ling.kernel.context import ContextCompiler
from ling.models.fake import FakeProvider
from ling.ports.model import ChatMessageIn, ModelChunk
from tests.integration.conftest import TestEnv
from tests.integration.test_audience_snapshot import _window

pytestmark = pytest.mark.w0_web

THOUGHT = "明天要不要去看那场画展？"


def _draft(env: TestEnv) -> UnsentDraftStore:
    now = datetime.now(UTC)
    store = UnsentDraftStore(env.settings.data_dir / UNSENT_DRAFTS_FILENAME)
    store.add_draft(UnsentDraft("draft-id", env.subject_id, THOUGHT, "暂存", now, now + timedelta(hours=1)))
    return store


async def _record(env: TestEnv) -> dict:
    response = await env.client.get("/v1/living/unsent-drafts")
    assert response.status_code == 200
    record, = response.json()["drafts"]
    assert record["text"] == THOUGHT
    return record


async def test_prompt_can_be_used_once_without_mentioning_the_draft(logged_in: TestEnv, monkeypatch):
    env = logged_in
    window = await _window(env)
    store = _draft(env)
    inputs = []

    async def reply(self, request):
        if request.profile == "dialogue.fast":
            inputs.append(any(THOUGHT in message.content for message in request.messages))
        yield ModelChunk(delta="我听着呢。")
        yield ModelChunk(done=True, finish_reason="stop")

    monkeypatch.setattr(FakeProvider, "stream", reply)

    async def send(number):
        response = await env.client.post(
            f"/v1/sessions/{window}/turns",
            json={"client_turn_id": f"listen-{number}", "text": "能听我说一下今天的烦心事吗？"},
        )
        assert response.status_code == 200 and "event: turn.completed" in response.text
        assert THOUGHT not in response.text

    with monkeypatch.context() as patch:
        patch.setenv("LING_CONTEXT_SOFT_CHARS", "1")
        patch.setenv("LING_CONTEXT_HARD_CHARS", "1")
        await send(0)
    assert inputs == [False]
    assert not (await _record(env))["selected_for_prompt"]
    await send(1)
    await send(2)
    assert inputs == [False, True, False]
    item = await _record(env)
    assert not item["mentioned"]
    assert item["selected_for_prompt"]
    assert not store.list_drafts(subject_id=env.subject_id)


async def test_preview_and_clipped_draft_are_not_consumed(logged_in: TestEnv, monkeypatch):
    env = logged_in
    private = await _window(env)
    group = await _window(env, visibility="group_scope")
    store = _draft(env)

    async def compile_for(window: str, **options):
        async with session_scope() as db:
            return await ContextCompiler(db, data_dir=env.settings.data_dir).compile(
                subject_id=env.subject_id, window_id=window, user_text="今天做了什么？", **options,
            )

    unselected = await compile_for(group, current_turn_id="group")
    assert THOUGHT not in str(unselected.messages)
    preview = await compile_for(private)
    assert THOUGHT in str(preview.messages)
    assert store.list_drafts(subject_id=env.subject_id)
    with monkeypatch.context() as patch:
        patch.setenv("LING_CONTEXT_SOFT_CHARS", "1")
        patch.setenv("LING_CONTEXT_HARD_CHARS", "1")
        clipped = await compile_for(private, current_turn_id="clipped")
    assert THOUGHT not in str(clipped.messages)
    assert not (await _record(env))["selected_for_prompt"]
    assert clipped.unsent_draft is None
    compiled = await compile_for(private, current_turn_id="actual", defer_draft_use=True)
    assert not (await _record(env))["selected_for_prompt"]
    assert THOUGHT not in str(compiled.meta)
    assert "draft-id" not in str(compiled.meta)
    selection = compiled.draft_in_request(compiled.messages)
    assert selection and selection == compiled.unsent_draft
    assert not compiled.draft_in_request([ChatMessageIn(role="user", content=selection.prompt)])
    assert not compiled.draft_in_request([ChatMessageIn(role="system", content=selection.prompt[:-1])])
    assert THOUGHT not in repr(selection)


async def test_legacy_claim_is_not_evidence_of_expression(logged_in: TestEnv):
    store = _draft(logged_in)
    data = json.loads(store.path.read_text())
    legacy = data["drafts"][logged_in.subject_id]
    legacy = {k: legacy[k] for k in (
        "subject_id", "created_at", "expires_at", "text", "reason_unsent", "draft_id",
    )}
    legacy["mentioned"] = True
    store.path.write_text(json.dumps({"version": 1, "drafts": {logged_in.subject_id: legacy}}))
    item = await _record(logged_in)
    assert not item["mentioned"]
    assert item["selected_for_prompt"]
    assert not store.list_drafts(subject_id=logged_in.subject_id)


@pytest.mark.parametrize("confirmed", ["", "我听着呢。", "明天要不要去", "你想看画展吗？", THOUGHT])
async def test_only_full_original_in_confirmed_part_counts_as_a_mention(logged_in: TestEnv, confirmed):
    env = logged_in
    store = _draft(env)
    candidate = store.candidate(subject_id=env.subject_id, is_group=False, purge_open=False)
    assert candidate and not store.candidate(subject_id=env.subject_id, is_group=True, purge_open=False)
    assert not store.candidate(subject_id=env.subject_id, is_group=False, purge_open=True)
    options = dict(subject_id=env.subject_id, draft=candidate, turn_id="one", attempt=2)
    assert store.record_outcome(**options, reply_text=confirmed)
    item = await _record(env)
    assert item["selected_for_prompt"] and item["mentioned"] is (confirmed == THOUGHT)
    assert "prompt_turn_id" not in item and "prompt_attempt" not in item
    assert not store.candidate(subject_id=env.subject_id, is_group=False, purge_open=False)
    assert not store.record_outcome(**{**options, "attempt": 1}, reply_text=THOUGHT)
    assert not store.record_outcome(**{**options, "turn_id": "other"}, reply_text=THOUGHT)
    assert await _record(env) == item
    # A later receipt covers the entire reply. Stale shorter acknowledgements cannot undo it.
    assert store.record_outcome(**options, reply_text=f"想到一件事。{THOUGHT}")
    assert store.record_outcome(**options, reply_text="")
    assert (await _record(env))["mentioned"]
    assert "想到一件事" not in store.path.read_text()


async def test_draft_result_cannot_claim_a_replacement_or_expired_draft(logged_in: TestEnv):
    env = logged_in
    store = _draft(env)
    first, = store.list_drafts(subject_id=env.subject_id)
    candidate = first.selection()
    assert store.record_outcome(
        subject_id=env.subject_id, draft=candidate, turn_id="attempt", attempt=1,
        reply_text=THOUGHT, now=first.expires_at,
    ) is None
    store.add_draft(UnsentDraft(
        "replacement", env.subject_id, THOUGHT, "留待下次", first.created_at, first.expires_at,
    ))
    assert store.consume(subject_id=env.subject_id, expected=candidate) is None
    assert store.record_outcome(
        subject_id=env.subject_id, draft=candidate, turn_id="attempt", attempt=1, reply_text=THOUGHT,
    ) is None
    row, = store.list_drafts(subject_id=env.subject_id)
    assert row.draft_id == "replacement" and not row.selected_for_prompt
