"""A former statement and a witnessed outcome are different kinds of evidence."""

from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.domains.persona.self_canon import SELF_CANON_FILENAME, SelfCanonStore
from ling.infra.db import independent_session_scope, session_scope
from ling.infra.models import ConversationAttemptSnapshot, Message, OutboxEvent, Window, utcnow
from ling.kernel import turn
from ling.kernel.context import ContextCompiler
from ling.kernel.living_effects import flush_effects
from ling.kernel.pending_reply import projections_current, uses_projection
from ling.models.fake import FakeProvider
from ling.ports.config import MemoryPolicy
from ling.ports.model import ModelChunk
from tests.integration.conftest import read_sse
from tests.integration.test_audience_snapshot import _window
from tests.integration.test_turn_draft_effects import _answer
from tests.integration.test_turn_settlement import _facts

pytestmark = pytest.mark.w0_web

PATH = "/v1/living/self-canon"
FIRST = "我喜欢蓝莓汽水，但只在夏天。"
SECOND = "我喜欢蓝莓汽水，但现在只喝温的。"
PLAN = "明天我准备画两颗蓝莓。"
WORK = "说到童话，我写了月亮，还没画完。"


async def _say(env, monkeypatch, text, *, where=None):
    wid = where or await _window(env)
    _answer(monkeypatch, text)
    response = await env.client.post(
        f"/v1/sessions/{wid}/turns",
        json={"client_turn_id": f"words_{wid}", "text": "聊一下你的近况好吗？"},
    )
    events = await read_sse(response)
    _, source, (reply,), _ = await _facts(events[0][1]["turn_id"])
    return wid, source, reply


async def _prompt(env, window, **kwargs):
    async with session_scope() as db:
        compiled = await ContextCompiler(db, data_dir=env.settings.data_dir, **kwargs).compile(
            subject_id=env.subject_id, window_id=window, user_text="你之前怎么说的？",
        )
    return "\n".join(m.content for m in compiled.messages if m.role == "system"), compiled.context_sources


async def _read(env, window=None):
    response = await env.client.get(PATH, params={"window_id": window} if window else {})
    assert response.status_code == 200, response.text
    return response.json()


async def test_conditions_belong_to_the_speaker_and_the_time_of_the_original(logged_in, monkeypatch):
    env = logged_in
    zone = ZoneInfo("Asia/Shanghai")
    saved = await env.client.put("/v1/settings/preferences", json={"timezone": zone.key})
    assert saved.status_code == 200
    wid, _, reply = await _say(env, monkeypatch, FIRST + "这里不涉及旁边那句话。" + PLAN + WORK)
    other = await _window(env)
    before = (env.settings.data_dir / SELF_CANON_FILENAME).read_bytes()
    system, refs = await _prompt(env, other)
    assert all(sentence in system for sentence in (FIRST, PLAN, WORK))
    assert "这里不涉及旁边" not in system
    assert "完成凭据" in system and "当时的打算" in system
    stamp = reply.created_at.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")
    assert stamp in system and f"message:{reply.id}" in refs
    for window in (None, other, wid):
        result = await _read(env, window)
        assert {item["quote"] for item in result["entries"]} == {FIRST, PLAN, WORK}
        assert {item["basis"] for item in result["entries"]} == {"said"}
        assert all(item["statement"] in item["quote"] for item in result["entries"])
        assert str(reply.id) not in str(result) and "这里不涉及旁边" not in str(result)
        assert not result.get("experiences")
    assert (env.settings.data_dir / SELF_CANON_FILENAME).read_bytes() == before


@pytest.mark.parametrize("text", [
    "我喜欢赏月，\n但只在月圆时去。", "仅限月圆时，\n我喜欢赏月。",
    "仅限夏天\n我喜欢赏月\n但只在月圆时去。", "我喜欢赏月——\n但只在月圆时去。",
    "仅限夏天，\n\n我喜欢赏月，\n\n但只在月圆时去。",
])
async def test_line_breaks_preserve_qualifications(logged_in, monkeypatch, text):
    await _say(logged_in, monkeypatch, "说起别的事\n\n" + text + "\n今天还有一件别的事。")
    window = await _window(logged_in)
    assert [row["quote"] for row in (await _read(logged_in, window))["entries"]] == [text]
    prompt, _ = await _prompt(logged_in, window)
    assert text in prompt and "别的事" not in prompt


async def test_a_delayed_write_keeps_the_time_of_the_reply(logged_in, monkeypatch):
    pending = []

    async def delay(key, *, data_dir):
        if key:
            pending.append(key)

    with monkeypatch.context() as delayed:
        delayed.setattr(turn, "flush_effects", delay)
        await _say(logged_in, delayed, FIRST)
    await _say(logged_in, monkeypatch, SECOND)
    assert pending
    for key in pending:
        await flush_effects(key, data_dir=logged_in.settings.data_dir)
    assert [row["quote"] for row in (await _read(logged_in))["entries"]] == [SECOND, FIRST]
    system, _ = await _prompt(logged_in, await _window(logged_in), memory_policy=MemoryPolicy(max_injected_memories=1))
    assert SECOND in system and FIRST not in system


@pytest.mark.parametrize("lost", ["old", "new"])
async def test_two_conditions_with_one_prefix_keep_independent_sources(logged_in, monkeypatch, lost):
    env = logged_in
    _, first_input, first_reply = await _say(env, monkeypatch, FIRST)
    # Both replies were composed independently, before either one saw the
    # other. Model a delayed projection without editing the saved witnesses.
    with monkeypatch.context() as delayed:
        delayed.setattr(SelfCanonStore, "list_active", lambda *args, **kwargs: [])
        _, second_input, second_reply = await _say(env, delayed, SECOND)
    assert f"message:{first_reply.id}" not in (second_reply.context_sources or [])
    other = await _window(env)
    system, refs = await _prompt(env, other)
    assert FIRST in system and SECOND in system
    assert {f"message:{first_reply.id}", f"message:{second_reply.id}"} <= set(refs)
    assert [item["quote"] for item in (await _read(env))["entries"]] == [SECOND, FIRST]
    async with session_scope() as db:
        source = first_input if lost == "old" else second_input
        (await db.get_one(Message, source.id)).retracted_at = utcnow()
    keep, drop, good, gone = (
        (SECOND, FIRST, second_reply, first_reply) if lost == "old" else (FIRST, SECOND, first_reply, second_reply)
    )
    system, refs = await _prompt(env, other)
    assert keep in system and drop not in system
    assert f"message:{good.id}" in refs and f"message:{gone.id}" not in refs
    assert [item["quote"] for item in (await _read(env))["entries"]] == [keep]


async def test_a_dependent_later_statement_does_not_revive_a_withdrawn_input(logged_in, monkeypatch):
    env = logged_in
    _, first_input, first_reply = await _say(env, monkeypatch, FIRST)
    _, _, second_reply = await _say(env, monkeypatch, SECOND)
    assert f"message:{first_reply.id}" in second_reply.context_sources
    assert {item["quote"] for item in (await _read(env))["entries"]} == {FIRST, SECOND}
    async with session_scope() as db:
        (await db.get_one(Message, first_input.id)).retracted_at = utcnow()
    assert not (await _read(env))["entries"]
    system, refs = await _prompt(env, await _window(env))
    assert "蓝莓汽水" not in system and f"message:{second_reply.id}" not in refs


@pytest.mark.parametrize("reason", [
    "withdraw_user", "withdraw_reply", "source_gone", "binding", "replaced", "persona", "unconfirmed", "archived",
])
async def test_inspector_and_chat_reject_the_same_missing_evidence(logged_in, monkeypatch, reason):
    env = logged_in
    wid, source, reply = await _say(env, monkeypatch, FIRST)
    other = await _window(env)
    assert (await _read(env))["entries"]
    async with session_scope() as db:
        row = await db.get_one(Message, reply.id)
        if reason == "withdraw_user":
            (await db.get_one(Message, source.id)).memory_hidden_at = utcnow()
        if reason == "withdraw_reply":
            row.recalled_at = utcnow()
        if reason == "source_gone":
            job = await db.scalar(select(OutboxEvent).where(
                OutboxEvent.topic == "living.project", OutboxEvent.payload["message_id"].as_string() == reply.id,
            ))
            await db.delete(job)
        if reason == "binding":
            (await db.get_one(Window, wid)).connector_window_ref = "another"
        if reason == "archived":
            (await db.get_one(Window, wid)).archived = True
        if reason == "replaced":
            row.text = "另一件毫不相关的事。"
        if reason == "persona":
            (await db.get_one(ConversationAttemptSnapshot, (row.turn_id, row.attempt))).persona_id = "someone_else"
        if reason == "unconfirmed":
            row.output_modality = "voice"
            row.speech_delivery_state = "failed"
    assert not (await _read(env))["entries"]
    assert not (await _read(env, other))["entries"]
    system, refs = await _prompt(env, other)
    assert "蓝莓汽水" not in system and f"message:{reply.id}" not in refs


async def test_self_account_remains_a_view_not_a_second_route_to_protected_originals(logged_in, monkeypatch):
    env = logged_in
    wid, _, reply = await _say(env, monkeypatch, FIRST)
    other = await _window(env)
    for policy in (MemoryPolicy(max_injected_memories=0), MemoryPolicy(gist_mode="records"),
                   MemoryPolicy(gist_mode="active")):
        system, refs = await _prompt(env, other, memory_policy=policy)
        assert "蓝莓汽水" not in system and f"message:{reply.id}" not in refs
    other_persona, _ = await _prompt(env, other, persona_id="another")
    assert "蓝莓汽水" not in other_persona
    assert (await env.client.get(PATH, params={"window_id": "other_unowned"})).status_code == 404
    async with session_scope() as db:
        await AwarenessService(db).set_mode(env.subject_id, IsolationMode.sealed)
    system, refs = await _prompt(env, other)
    assert "蓝莓汽水" not in system and f"message:{reply.id}" not in refs
    assert not (await _read(env, wid))["entries"]
    # The authorized viewer still has the administrative history for their own records.
    assert (await _read(env))["entries"]


async def test_speaker_quote_is_atomic_within_the_existing_prompt_budget(logged_in, monkeypatch):
    env = logged_in
    await _say(env, monkeypatch, FIRST)
    await _say(env, monkeypatch, "我讨厌蜂蜜糖，" + "那是很久前的故事" * 90 + "现在完全改观。")
    other = await _window(env)
    system, _ = await _prompt(env, other)
    assert FIRST in system and "我讨厌蜂蜜糖" not in system


async def test_repeated_words_in_a_single_message_keep_both_qualifiers_without_copying_it(logged_in, monkeypatch):
    env = logged_in
    _, _, reply = await _say(env, monkeypatch, FIRST + SECOND)
    other = await _window(env)
    system, refs = await _prompt(env, other)
    assert FIRST in system and SECOND in system and f"message:{reply.id}" in refs
    assert len(SelfCanonStore(env.settings.data_dir / SELF_CANON_FILENAME).list_active(
        env.settings.actor_id, subject_id=env.subject_id,
    )) == 1
    assert [item["quote"] for item in (await _read(env))["entries"]] == [FIRST + SECOND]


async def test_rechecks_the_originating_attempt_even_when_persona_was_republished(logged_in, monkeypatch):
    env = logged_in
    _, _, reply = await _say(env, monkeypatch, FIRST)
    other = await _window(env)
    async with session_scope() as db:
        snapshot = await db.get_one(ConversationAttemptSnapshot, (reply.turn_id, reply.attempt))
        snapshot.persona_revision = 5
    system, _ = await _prompt(env, other)
    assert FIRST in system
    assert (await _read(env))["entries"][0]["persona_revision"] == 5


@pytest.mark.parametrize("change", ["none", "input", "edit", "privacy", "window"])
async def test_no_old_quote_streams_after_scope_or_original_changed(logged_in, monkeypatch, change):
    env = logged_in
    _, source, reply = await _say(env, monkeypatch, FIRST)
    other = await _window(env)
    generated = []
    content = "那天是说盛夏想喝冰的。"

    async def answer(self, request):
        if request.profile.startswith("dialogue"):
            generated.append([m.content for m in request.messages if m.role == "system"])
            yield ModelChunk(delta=content)
            async with independent_session_scope() as db:
                if change == "input":
                    (await db.get_one(Message, source.id)).retracted_at = utcnow()
                if change == "edit":
                    (await db.get_one(Message, reply.id)).text = SECOND
                if change == "privacy":
                    await AwarenessService(db).set_mode(env.subject_id, IsolationMode.sealed)
                if change == "window":
                    (await db.get_one(Window, other)).archived = True
        yield ModelChunk(done=True, finish_reason="stop")

    monkeypatch.setattr(FakeProvider, "stream", answer)
    events = await read_sse(await env.client.post(
        f"/v1/sessions/{other}/turns", json={"client_turn_id": "summer", "text": "冬天也喝吗？"},
    ))
    assert generated and FIRST in str(generated[0])
    assert ("盛夏" in str(events)) == (change == "none")
    _, _, replies, _ = await _facts(events[0][1]["turn_id"])
    assert ("盛夏" in str([m.text for m in replies])) == (change == "none")


async def test_old_utterance_authority_expires_with_this_delivery_not_the_entire_conversation(logged_in, monkeypatch):
    env = logged_in
    _, source, reply = await _say(env, monkeypatch, FIRST)
    other, wrong = await _window(env), await _window(env)
    _, refs = await _prompt(env, other)
    assert uses_projection(refs)
    assert {f"message:{reply.id}", f"message:{source.id}"} <= set(refs)
    async with session_scope() as db:
        async def valid(sources, window):
            return await projections_current(db, sources=sources, subject_id=env.subject_id, window_id=window)

        assert await valid(refs, other)
        assert not await valid(refs, wrong)
        assert not await valid(set(refs) - {f"message:{source.id}"}, other)
        assert not await valid(set(refs) | {"past_speech:unknown"}, other)
    _, _, second_reply = await _say(env, monkeypatch, "哪天试试加点柠檬吧。", where=other)
    assert second_reply.text == "哪天试试加点柠檬吧。"
    async with session_scope() as db:
        comp = await ContextCompiler(db, data_dir=env.settings.data_dir, memory_policy=MemoryPolicy(
            max_injected_memories=0,
        )).compile(subject_id=env.subject_id, window_id=other, user_text="好呀")
        assert any("柠檬" in m.content for m in comp.messages)
        assert not uses_projection(comp.context_sources)
