"""Check connections at actual media, embedding and speech provider boundaries."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, nullcontext

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.engine import Engine

from ling import worker
from ling.infra import coordination
from ling.infra.db import get_session_factory, session_scope
from ling.infra.models import MemoryEmbeddingRow, SpeechSynthesisJob
from tests.integration import test_embedding_backfill as vectors
from tests.integration import test_voice_reply_acceptance as voice
from tests.integration.turn_transactions import observe_wait

pytestmark = pytest.mark.w0_web


async def test_inspector_detects_a_held_transaction(logged_in):
    async with session_scope() as session:
        await session.execute(text("SELECT 1"))
        with pytest.raises(AssertionError, match="deliberate-hold"):
            async with observe_wait(logged_in) as capture:
                await session.execute(text("SELECT 1"))
                await capture("deliberate-hold")
                await capture("deliberate-hold")


@pytest.mark.parametrize("loan", ["none", "child", "poll"])
async def test_wait_distinguishes_overlapping_stop_read_from_idle_loans(
    logged_in, monkeypatch, loan,
):
    # Pause a real control lookup after its SELECT, before its connection returns.
    queried, release = asyncio.Event(), asyncio.Event()
    control = logged_in.app.state.turn_control

    async with get_session_factory()() as extra:
        @asynccontextmanager
        async def pause_lookup():
            async with session_scope() as session:
                yield session
                if loan == "poll":
                    # A control read that leaks a second checkout must fail too.
                    await extra.connection()
                queried.set()
                await release.wait()

        monkeypatch.setattr(coordination, "session_scope", pause_lookup)
        expected = nullcontext() if loan == "none" else pytest.raises(AssertionError, match="overlap")
        with expected:
            async with observe_wait(logged_in) as capture:
                if loan == "child":
                    # Checked out in a different task, idle, no SQL executed.
                    await asyncio.create_task(extra.connection())
                poll = asyncio.create_task(control.is_stop_requested("test-stop"))
                try:
                    async with asyncio.timeout(5):
                        await queried.wait()
                    assert not poll.done()
                    # The sampler snapshots both loans before the next loop iteration.
                    asyncio.get_running_loop().call_soon(release.set)
                    await capture("overlap")
                finally:
                    release.set()
                    assert await poll is False
                await extra.close()
                await capture("after-release")


@pytest.mark.parametrize("keep_extra", [False, True])
async def test_wait_removes_only_invalidated_loan(logged_in, keep_extra):
    # Hard invalidation checks the record back in with no DBAPI connection.
    # A different idle connection is still held at the first boundary.
    async with get_session_factory()() as extra:
        expected = pytest.raises(AssertionError, match="after-discard") if keep_extra else nullcontext()
        with expected:
            async with observe_wait(logged_in) as capture:
                async with get_session_factory()() as original:
                    pid = await original.scalar(text("SELECT pg_backend_pid()"))
                    if keep_extra:
                        await extra.connection()
                    await original.invalidate()
                await capture("after-discard")
                await extra.close()
                async with session_scope() as replacement:
                    assert await replacement.scalar(text("SELECT pg_backend_pid()")) != pid
                await capture("after-replacement")


async def test_wait_rejects_incomplete_sample_even_if_provider_recovers(logged_in):
    def fail_reader(*_):
        raise RuntimeError("reader unavailable")

    with pytest.raises(AssertionError, match="missing-sample"):
        async with observe_wait(logged_in) as capture:
            async with session_scope() as session:
                await session.execute(text("SELECT 1"))
            await capture("first")
            event.listen(Engine, "before_cursor_execute", fail_reader)
            try:
                with pytest.raises(RuntimeError, match="reader unavailable"):
                    await capture("missing-sample")
            finally:
                event.remove(Engine, "before_cursor_execute", fail_reader)
            await capture("last")


async def test_embedding_backfill_releases_connection(logged_in, monkeypatch):
    await vectors._clean()
    try:
        ids = await vectors._seed_memories(2)
        stub = vectors._install_stub(monkeypatch)
        embed = stub.embed

        async def slow(texts):
            await capture("embedding-enter")
            result = await embed(texts)
            await capture("embedding-return")
            return result

        monkeypatch.setattr(stub, "embed", slow)
        async with observe_wait(logged_in) as capture:
            await worker.handle_embedding_backfill({})
        await worker.handle_embedding_backfill({})
        assert len(stub.batches) == 1
        async with session_scope() as db:
            rows = await db.scalars(select(MemoryEmbeddingRow.memory_id).where(
                MemoryEmbeddingRow.model_id == stub.model_id,
            ))
            assert sorted(rows) == ids
    finally:
        await vectors._clean()


async def test_voice_reply_releases_connection_and_keeps_reservation(logged_in, monkeypatch):
    model = voice._VoiceModelEndpoint("<<动作 {code} 语音>>\n听见了吗？")
    tts = voice._VoiceTtsEndpoint()
    voice._install_voice_runtime(logged_in, monkeypatch, model, tts)
    await voice._publish_voice_settings(logged_in)
    observed = []

    async def inspect(_body):
        await capture("tts-enter")
        async with session_scope() as db:
            observed.extend(await db.scalars(select(SpeechSynthesisJob.state)))
        await asyncio.sleep(0)
        await capture("tts-return")

    tts.on_request = inspect
    async with observe_wait(logged_in) as capture:
        window, events = await voice._start_web_turn(logged_in)
    assert len(tts.calls) == 1 and observed == ["running"]
    reply = voice._completed_message(events)
    assert reply["audio_asset_id"]
    row, = await voice._actor_messages(window)
    assert row.speech_state == "ready"
    await voice._assert_audio_playback(logged_in, row.id, voice._wav_bytes())


@pytest.mark.parametrize("cancelled", [False, True])
async def test_recovery_during_synthesis_keeps_uncertain_claim(logged_in, monkeypatch, cancelled):
    from datetime import timedelta

    from ling.capabilities.voice_reply import VoiceReplyService, recover_synthesis_jobs
    from ling.domains.speech.orchestration import SYNTHESIS_SCOPE, SynthesisState, decode_state
    from ling.infra.models import IdempotencyKey, utcnow

    model = voice._VoiceModelEndpoint("<<动作 {code} 语音>>\n不应在恢复后出现。")
    tts = voice._VoiceTtsEndpoint(cancel_after_start=cancelled)
    voice._install_voice_runtime(logged_in, monkeypatch, model, tts)
    await voice._publish_voice_settings(logged_in)
    recovered = []
    interrupted = asyncio.Event()
    synthesize = VoiceReplyService.synthesize

    async def observe(*args, **kwargs):
        try:
            return await synthesize(*args, **kwargs)
        except asyncio.CancelledError:
            interrupted.set()
            raise

    monkeypatch.setattr(VoiceReplyService, "synthesize", observe)

    async def recover(_body):
        async with session_scope() as db:
            await db.execute(text("SET LOCAL lock_timeout = '2s'"))
            recovered.append(await recover_synthesis_jobs(db, cutoff=utcnow() + timedelta(minutes=1)))

    tts.on_request = recover
    window, events = await voice._start_web_turn(logged_in)
    assert len(tts.calls) == 1 and recovered == [1]
    assert interrupted.is_set() is cancelled
    row, = await voice._actor_messages(window)
    assert row.speech_state == "cancelled" and not row.audio_asset_id
    assert "不应在恢复后出现" not in voice._event_text(events)
    async with session_scope() as db:
        assert await db.scalar(select(SpeechSynthesisJob.state).where(
            SpeechSynthesisJob.message_id == row.id,
        )) == "uncertain"
        ref = await db.scalar(select(IdempotencyKey.result_ref).where(
            IdempotencyKey.scope == SYNTHESIS_SCOPE,
            IdempotencyKey.key == f"{row.turn_id}:{row.id}",
        ))
        assert decode_state(ref)[0] is SynthesisState.uncertain
