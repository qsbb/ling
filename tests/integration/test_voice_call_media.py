"""Use a real loopback WebSocket with a synthetic speech stream and a real SQL session."""

import asyncio

import pytest
from sqlalchemy import func, select

from ling.contracts.voice_calls import AudioPacket
from ling.infra.db import session_scope
from ling.infra.models import Message, Turn
from ling.infra.voice_calls import CallOutput, CallVoiceVersion, VoiceCall
from ling.models.bailian_call import BailianAudio
from ling.ports.speech import SpeechUsage, TtsChunk
from tests.integration.test_universal_links import serving
from tests.integration.voice_call_support import (
    VOICES,
    add_voice,
    configure,
    handshake,
    media_socket,
    receive,
    send,
)

pytestmark = pytest.mark.w0_web


@pytest.fixture
def speech(monkeypatch):
    events = []

    async def synth(self, phrase, *, call):
        events.append((self._voice, phrase, call))
        yield TtsChunk(0, bytes(201))
        yield TtsChunk(1, bytes(759))
        await self._usage(
            "tts",
            SpeechUsage(input_tokens=2, output_tokens=8, usage_source="provider"),
            complete=True,
        )

    async def prepare(self):
        pass

    monkeypatch.setattr(BailianAudio, "prepare_synthesis", prepare)
    monkeypatch.setattr(BailianAudio, "synthesize", synth)
    return events


async def invite(env, sample="quiet"):
    await configure(env)
    ref = await add_voice(env)
    response = await env.client.post(
        f"{VOICES}/{ref}/preview", json={"request_id": "p1", "sample": sample}
    )
    assert response.status_code == 200, response.text
    return ref, response.json()


async def read_preview(ws):
    opened = await receive(ws, "output.open")
    assert opened["kind"] == "preview"
    part = await receive(ws, "output.part")
    assert "text" not in part and part["start_sample"] == 0
    packet = AudioPacket.decode(await receive(ws), uplink=False)
    assert packet.stream_id == opened["output_id"] and packet.seq == packet.start_sample == 0
    assert len(packet.pcm) == 960
    assert (await receive(ws, "output.boundary"))["end_sample"] == 480
    assert (await receive(ws, "output.end"))["total_samples"] == 480
    return packet.stream_id


async def test_authenticated_preview_waits_for_playback_and_charges_once(logged_in, speech):
    env = logged_in
    ref, invitation = await invite(env)
    async with serving(env.app) as host:
        async with media_socket(env, host, invitation, origin="http://other.test") as bad:
            await send(bad, "bind", call_id=invitation["call_id"], ticket=invitation["ticket"])
            assert (await receive(bad, "ended"))["reason"] == "invalid_ticket"
        async with media_socket(env, host, invitation) as ws:
            assert (await handshake(ws, invitation))["mic_id"] is None
            output = await read_preview(ws)
            async with session_scope() as db:
                assert not (await db.get(CallVoiceVersion, ref)).previewed_at
            await send(ws, "playback", output_id=output, state="done", played_until=481)
            assert (await receive(ws, "error"))["code"] == "invalid_cursor"
            await send(ws, "playback", output_id=output, state="done", played_until=480)
            result = await receive(ws, "settled")
            assert result["confirmed_until"] == 480 and result["state"] == "completed"
            assert (await receive(ws, "ended"))["reason"] == "completed"
        async with media_socket(env, host, invitation) as replay:
            await send(replay, "bind", call_id=invitation["call_id"], ticket=invitation["ticket"])
            assert (await receive(replay, "ended"))["reason"] == "invalid_ticket"
    assert len(speech) == 1 and speech[0][2].window_id == "preview"
    usage = (await env.client.get("/v1/settings/usage")).json()
    assert usage["usage"]["live"]["used_tokens"] == 10
    assert [(u["profile"], u["calls"], u["tokens"]) for u in usage["profile_usage"]] == [
        ("realtime.voice", 1, 10)
    ]
    async with session_scope() as db:
        assert (await db.get(CallVoiceVersion, ref)).previewed_at
        row = await db.get(VoiceCall, invitation["call_id"])
        assert row.ended_at and row.tts_tokens == 10 and not row.unconfirmed_charges
        out = (await db.scalars(select(CallOutput))).one()
        assert out.state == "completed" and not out.sealed_prefix and not out.message_id
        for table in [Turn, Message]:
            assert not await db.scalar(select(func.count()).select_from(table))
    assert not env.app.state.voice_calls


@pytest.mark.parametrize("mode", ["disconnect", "hangup", "interrupt", "revoke", "mic", "text"])
async def test_preview_does_not_consume_input_or_claim_unplayed_text(logged_in, speech, mode):
    env = logged_in
    ref, invitation = await invite(env)
    async with serving(env.app) as host, media_socket(env, host, invitation) as ws:
        await handshake(ws, invitation)
        output = await read_preview(ws)
        if mode == "disconnect":
            await ws.close()
        else:
            if mode == "hangup":
                await send(ws, "hangup", event_id="e", output_id=output, played_until=220)
            elif mode == "interrupt":
                await send(
                    ws,
                    "interrupt",
                    event_id="e",
                    output_id=output,
                    played_until=220,
                    reason="manual",
                )
            elif mode == "revoke":
                assert (await env.client.delete(f"{VOICES}/{ref}")).status_code == 200
            elif mode == "mic":
                await ws.send(AudioPacket(1, 0, 0, bytes(640)).encode())
            else:
                await send(ws, "input.text", event_id="e", text="不能提交")
            result = await receive(ws, "settled")
            assert result["confirmed_until"] == 0 and result["state"] in ("interrupted", "unknown")
            reason = (await receive(ws, "ended"))["reason"]
            if mode in ("text", "mic"):
                assert reason == "input_forbidden"
            if mode == "revoke":
                assert reason == "revoked"
    async with session_scope() as db:
        assert not (await db.get(CallVoiceVersion, ref)).previewed_at
        assert (await db.get(VoiceCall, invitation["call_id"])).ended_at
        assert not await db.scalar(select(func.count()).select_from(Turn))
    assert not env.app.state.voice_calls


async def test_closing_before_audio_cancels_vendor_iterator(logged_in, monkeypatch):
    env = logged_in
    _, invitation = await invite(env)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow(self, phrase, *, call):
        try:
            started.set()
            await asyncio.Event().wait()
            yield TtsChunk(0, bytes(960))
        finally:
            cancelled.set()

    monkeypatch.setattr(BailianAudio, "synthesize", slow)
    async with serving(env.app) as host, media_socket(env, host, invitation) as ws:
        await handshake(ws, invitation)
        out = (await receive(ws, "output.open"))["output_id"]
        await asyncio.wait_for(started.wait(), 3)
        await send(ws, "interrupt", event_id="x", output_id=out, played_until=0, reason="manual")
        assert (await receive(ws, "settled"))["state"] == "interrupted"
        assert cancelled.is_set()
        await receive(ws, "ended")
