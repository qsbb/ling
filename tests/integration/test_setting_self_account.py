"""Reopening a private quote must not outlive the setting used to say it."""

import json
from dataclasses import replace

import pytest

from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.domains.persona.self_canon import (
    SELF_CANON_CONTEXT_LIMIT,
    SELF_CANON_FILENAME,
    SelfCanonEntry,
    SelfCanonStore,
)
from ling.infra.db import independent_session_scope, session_scope
from ling.infra.models import Message, utcnow
from ling.kernel import self_account
from ling.kernel.living_hooks import remember_self_statements
from ling.kernel.pending_reply import projections_current
from ling.kernel.relationship_setting import PREFIX
from ling.models.fake import FakeProvider
from ling.ports.model import ModelChunk
from tests.integration.conftest import read_sse
from tests.integration.test_audience_snapshot import _window
from tests.integration.test_relationship_settings import BASE, save
from tests.integration.test_self_account import FIRST, PLAN, WORK, _prompt, _read, _say
from tests.integration.test_turn_settlement import _facts

pytestmark = pytest.mark.w0_web

NOTE = "以前在校刊编辑部共事"


async def _change(env, text=NOTE):
    result = await save(env.client, BASE + "person/" + env.subject_id, text)
    assert result.status_code == 200, result.text


async def _valid(env, wid, sources):
    async with independent_session_scope() as db:
        return await projections_current(db, sources=sources, subject_id=env.subject_id, window_id=wid)


async def test_scoped_private_speech_stays_readable_without_a_permanent_copy(logged_in, monkeypatch):
    env = logged_in
    await _change(env)
    wid, source, reply = await _say(env, monkeypatch, FIRST + PLAN)
    other = await _window(env)
    system, refs = await _prompt(env, wid)
    setting, = {ref for ref in refs if ref.startswith(PREFIX)}
    assert FIRST in system and PLAN in system
    assert {f"message:{reply.id}", f"message:{source.id}"} <= set(refs)
    assert any(ref.startswith(f"past_speech:{reply.id}:") for ref in refs)
    assert await _valid(env, wid, refs)
    assert not await _valid(env, other, refs)
    assert not await _valid(env, wid, set(refs) - {setting})
    assert not await _valid(env, wid, set(refs) - {f"message:{source.id}"})
    assert FIRST not in (await _prompt(env, other))[0]
    assert not (await _read(env, other))["entries"]
    assert not (await _read(env))["entries"]
    original = await _read(env, wid)
    assert {item["quote"] for item in original["entries"]} == {FIRST, PLAN}
    assert "reference_digest" not in str(original) and setting not in str(original)
    ledger = env.settings.data_dir / SELF_CANON_FILENAME
    before = ledger.read_text(encoding="utf-8")
    assert "蓝莓" not in before and NOTE not in before and setting not in before
    records = json.loads(before)["entries"]
    assert len({record["reference_digest"] for record in records}) == 2
    assert all(record["source_message_id"] == reply.id and record["statement"] == "" for record in records)
    assert not remember_self_statements(
        data_dir=env.settings.data_dir, reply_text=reply.text, actor_id=env.settings.actor_id,
        subject_id=env.subject_id, is_group=False, now=reply.created_at,
        source_message_id=reply.id, setting_source=setting,
    )
    assert before == ledger.read_text(encoding="utf-8")
    for fields in ({"statement": FIRST}, {"source_message_id": None}, {"visibility": "actor_public"},
                   {"reference_digest": "invalid"}, {"reference_digest": None}):
        with pytest.raises(ValueError):
            SelfCanonEntry.from_dict({**records[0], **fields})


async def test_old_reference_pages_do_not_hide_earlier_visible_words(logged_in, monkeypatch):
    env = logged_in
    await _say(env, monkeypatch, WORK)
    await _change(env)
    wid, _, _ = await _say(env, monkeypatch, FIRST)
    store = SelfCanonStore(env.settings.data_dir)
    bound = next(row for row in store.list_active(env.settings.actor_id, subject_id=env.subject_id)
                 if row.reference_digest)
    for i in range(SELF_CANON_CONTEXT_LIMIT * 2):
        store.add_entry(replace(bound, entry_id=f"missing_{i}", source_message_id=f"gone_{i}"))
    reads = []
    original = self_account.background

    async def current(*args, **kwargs):
        reads.append(kwargs["window_id"])
        return await original(*args, **kwargs)

    monkeypatch.setattr(self_account, "background", current)
    assert [row["quote"] for row in (await _read(env))["entries"]] == [WORK]
    assert not reads
    for expected in ([FIRST, WORK], [WORK]):
        reads.clear()
        assert [row["quote"] for row in (await _read(env, wid))["entries"]] == expected
        assert reads == [wid]
        if FIRST in expected:
            await _change(env, "现在只在网上聊稿子")


@pytest.mark.parametrize("reason", ["change", "clear", "restore", "policy", "withdraw", "binding"])
async def test_old_quotes_cannot_regain_their_original_basis(logged_in, monkeypatch, reason):
    env = logged_in
    await _say(env, monkeypatch, WORK)
    await _change(env)
    wid, source, reply = await _say(env, monkeypatch, FIRST)
    system, refs = await _prompt(env, wid)
    assert FIRST in system and WORK in system and await _valid(env, wid, refs)
    if reason == "change":
        await _change(env, "以前在图书室一起值班")
    elif reason in ("clear", "restore"):
        await _change(env, "")
        if reason == "restore":
            await _change(env)
    elif reason == "policy":
        for mode in (IsolationMode.sealed, IsolationMode.per_window):
            async with session_scope() as db:
                await AwarenessService(db).set_mode(env.subject_id, mode)
    else:
        async with session_scope() as db:
            if reason == "withdraw":
                (await db.get_one(Message, source.id)).retracted_at = utcnow()
            else:
                (await db.get_one(Message, reply.id)).context_sources = []
    assert not await _valid(env, wid, refs)
    assert [item["quote"] for item in (await _read(env, wid))["entries"]] == [WORK]
    assert [item["quote"] for item in (await _read(env))["entries"]] == [WORK]
    _, fresh = await _prompt(env, wid)
    assert not any(ref.startswith(f"past_speech:{reply.id}:") for ref in fresh)


@pytest.mark.parametrize("clear", [False, True])
async def test_setting_rechecked_before_a_quoted_answer_can_stream(logged_in, monkeypatch, clear):
    env = logged_in
    await _change(env)
    wid, _, _ = await _say(env, monkeypatch, FIRST)
    calls = []

    async def answer(self, request):
        if request.profile.startswith("dialogue"):
            calls.append([m.content for m in request.messages if m.role == "system"])
            yield ModelChunk(delta="盛夏的时候才会想喝。")
            if clear:
                await _change(env, "")
        yield ModelChunk(done=True, finish_reason="stop")

    monkeypatch.setattr(FakeProvider, "stream", answer)
    events = await read_sse(await env.client.post(
        f"/v1/sessions/{wid}/turns", json={"client_turn_id": "season", "text": "冬天也喝吗？"},
    ))
    assert calls and FIRST in str(calls[0])
    assert ("盛夏" in str(events)) is not clear
    _, _, replies, _ = await _facts(events[0][1]["turn_id"])
    assert ("盛夏" in str([m.text for m in replies])) is not clear
