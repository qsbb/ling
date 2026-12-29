"""A real private coordinator. Only the upstream model and audio are scripted."""

import asyncio
import json
import re

import pytest
from sqlalchemy import select

from ling.contracts.voice_calls import AudioCursor, AudioPacket
from ling.domains.memory.core import CoreMemoryService
from ling.infra.db import session_scope
from ling.infra.models import (
    ActorEvent,
    MemoryRow,
    Message,
    OutboxEvent,
    Persona,
    SpeechSynthesisJob,
    Subject,
    Turn,
    utcnow,
)
from ling.infra.voice_calls import CallInput, CallOutput
from ling.models.bailian_call import BailianAudio
from ling.ports.model import ModelChunk
from ling.ports.speech import AsrEvent
from ling.voice_calls.evidence import Prefix
from tests.integration.test_universal_links import serving
from tests.integration.test_voice_call_media import speech as speech
from tests.integration.voice_call_support import (
    call_args,
    configured,
    handshake,
    media_socket,
    receive,
    send,
)
from tests.regression.chat_fixture import ReplyProvider, install_provider, new_window

pytestmark = pytest.mark.w0_web
FIRST = "好，周日下午。"
SECOND = "我们去公园吧？"


async def setup(
    env, *, mic=False, captions=True, answer=None, listen=None, render=None, quiet=None
):
    await configured(env)
    wid = await new_window(env)
    path = f"/v1/sessions/{wid}/voice-calls"
    profile = (await env.client.get(path)).json()
    response = await env.client.post(path, json=call_args(profile, mic=mic, captions=captions))
    assert response.status_code == 200, response.text

    async def script(request):
        system = request.messages[0].content
        if "接听选择" in system:
            value = json.dumps(answer or {"act": "accept"})
        elif "话轮选择" in system:
            value = json.dumps(listen.pop(0) if listen else {"act": "submit"})
        elif "双方仍然安静" in system:
            value = json.dumps(quiet or {"act": "wait"})
        elif render:
            async for chunk in render(request):
                yield chunk
            return
        else:
            value = FIRST + SECOND
        yield ModelChunk(delta=value)
        yield ModelChunk(done=True, finish_reason="stop")

    model = ReplyProvider(script)
    install_provider(env, model)
    return wid, response.json(), model


async def history(wid):
    async with session_scope() as db:
        rows = await db.scalars(
            select(Message).where(Message.window_id == wid).order_by(Message.sequence)
        )
        return [(row.role, row.text) for row in rows]


async def part(ws, output, start=0, text=None):
    item = await receive(ws, "output.part")
    assert item["output_id"] == output and item["start_sample"] == start
    assert item.get("text") == text
    packet = AudioPacket.decode(await receive(ws), uplink=False)
    assert packet.stream_id == output and packet.start_sample == start
    assert (await receive(ws, "output.boundary"))["end_sample"] == start + 480


async def text_turn(ws, text, event="input"):
    await send(ws, "input.text", event_id=event, text=text)
    opened = await receive(ws, "output.open")
    accepted = await receive(ws, "input.accepted")
    assert accepted["event_id"] == event and accepted["input_id"] == opened["input_id"]
    assert opened["kind"] == "reply"
    return opened["output_id"]


async def hangup(ws):
    await send(ws, "hangup", event_id="bye")
    assert (await receive(ws, "ended"))["reason"] == "hangup"


async def test_text_reply_settles_only_played_prefix_once(logged_in, speech):
    env = logged_in
    wid, ticket, model = await setup(env)
    async with serving(env.app) as host, media_socket(env, host, ticket) as ws:
        await handshake(ws, ticket)
        out = await text_turn(ws, "周日有空吗")
        await send(ws, "input.text", event_id="input", text="周日有空吗")
        await part(ws, out, text=FIRST)
        await part(ws, out, 480, SECOND)
        assert (await receive(ws, "output.end"))["total_samples"] == 960
        assert await history(wid) == [("user", "周日有空吗")]
        async with session_scope() as db:
            turn_id = (await db.scalars(select(Turn.id))).one()
            assert env.app.state.cancels.partial(turn_id) == ""
            assert not await db.scalar(
                select(OutboxEvent).where(OutboxEvent.topic == "memory.extract")
            )
        await send(ws, "playback", state="playing", output_id=out, played_until=480)
        await send(
            ws, "interrupt", event_id="cut", played_until=720, output_id=out, reason="button"
        )
        end = await receive(ws, "settled")
        assert end["confirmed_until"] == 480 and end["state"] == "interrupted"
        await hangup(ws)
    assert await history(wid) == [("user", "周日有空吗"), ("actor", FIRST)]
    assert len(speech) == 2
    assert any("正在实时通话" in m.content for r in model.requests for m in r.messages)
    async with session_scope() as db:
        output = (await db.scalars(select(CallOutput))).one()
        source = (await db.scalars(select(CallInput))).one()
        turn = (await db.scalars(select(Turn))).one()
        assert turn.id == output.turn_id == source.turn_id and output.message_id
        assert turn.state == "completed"
        user = (await db.scalars(select(Message).where(Message.role == "user"))).one()
        assert user.handled_as == "replied"
        assert (
            not output.sealed_prefix
            and output.played_until == 720
            and output.confirmed_until == 480
        )
        assert source.source == "text" and turn.client_turn_id.startswith("call:")
        assert not await db.scalar(select(SpeechSynthesisJob))
        async_events = (await db.scalars(select(OutboxEvent))).all()
        assert [e.payload["actor_text"] for e in async_events if e.topic == "memory.extract"] == [
            FIRST
        ]
        assert SECOND not in repr([e.payload for e in async_events])
        assert SECOND not in repr(list(await db.scalars(select(ActorEvent.payload))))


async def test_greeting_does_not_invent_user_turn(logged_in, speech):
    env = logged_in
    wid, ticket, _ = await setup(
        env, answer={"act": "accept", "text": "你来啦。", "tone": "带一点笑意", "effect": "giggles"}
    )
    async with serving(env.app) as host, media_socket(env, host, ticket) as ws:
        await handshake(ws, ticket)
        opened = await receive(ws, "output.open")
        assert opened["kind"] == "initiative" and "input_id" not in opened
        out = opened["output_id"]
        await part(ws, out, text="你来啦。")
        await receive(ws, "output.end")
        assert await history(wid) == []
        await send(ws, "playback", state="done", output_id=out, played_until=480)
        assert (await receive(ws, "settled"))["state"] == "completed"
        await hangup(ws)
    assert await history(wid) == [("actor", "你来啦。")]
    assert speech[0][1].effect == "giggles" and speech[0][1].instruction == "带一点笑意"
    async with session_scope() as db:
        assert not await db.scalar(select(Turn))


@pytest.fixture
def asr(monkeypatch):
    results = []
    uploads = []

    async def recognition(self, frames, options, *, call):
        async for frame in frames:
            uploads.append((call, frame.sequence, frame.data))
            if results:
                item = results.pop(0)
                if isinstance(item, Exception):
                    raise item
                yield item

    monkeypatch.setattr(BailianAudio, "recognize_stream", recognition)
    return results, uploads


async def say(ws, asr, cursor, text, *, utterance="u1", final=True, revision=1):
    asr[0].append(AsrEvent(utterance, revision, text, final))
    await ws.send(cursor.send(bytes(640)))


async def test_partial_wait_and_correction_are_one_utterance(logged_in, speech, asr):
    env = logged_in
    wid, ticket, model = await setup(
        env,
        mic=True,
        listen=[
            {"act": "wait", "text": "嗯哼。", "tone": "轻快地应一声"},
            {"act": "submit"},
        ],
    )
    async with serving(env.app) as host, media_socket(env, host, ticket) as ws:
        cursor = AudioCursor((await handshake(ws, ticket, mic=True))["mic_id"])
        await say(ws, asr, cursor, "周四", final=False)
        first = await receive(ws, "listen.start")
        assert not (await receive(ws, "transcript"))["final"]
        assert await history(wid) == [] and len(model.requests) == 1
        await say(ws, asr, cursor, "周六……", revision=2)
        assert (await receive(ws, "transcript"))["final"]
        listener = await receive(ws, "output.open")
        assert listener["kind"] == "listener" and listener["listen_id"] == first["listen_id"]
        await part(ws, listener["output_id"], text="嗯哼。")
        await receive(ws, "output.end")
        await send(ws, "playback", state="done", output_id=listener["output_id"], played_until=480)
        await receive(ws, "settled")
        await say(ws, asr, cursor, "被重发的定稿", revision=3)
        await say(ws, asr, cursor, "不对，是周日。", utterance="u2")
        assert (await receive(ws, "transcript"))["utterance_id"] == "u2"
        assert (await receive(ws, "listen.end"))["listen_id"] == first["listen_id"]
        reply = await receive(ws, "output.open")
        assert reply["kind"] == "reply" and reply["listen_id"] == first["listen_id"]
        assert (await receive(ws, "input.accepted"))["source"] == "asr"
        await part(ws, reply["output_id"], text=FIRST)
        await part(ws, reply["output_id"], 480, SECOND)
        await receive(ws, "output.end")
        await send(ws, "playback", state="done", output_id=reply["output_id"], played_until=960)
        await receive(ws, "settled")
        await hangup(ws)
    assert await history(wid) == [
        ("actor", "嗯哼。"),
        ("user", "周六……不对，是周日。"),
        ("actor", FIRST + SECOND),
    ]
    assert len(asr[1]) == 4
    assert len(speech) == 3


async def test_false_hold_resumes_same_stream_then_correction_cuts_it(logged_in, speech, asr):
    env = logged_in
    wid, ticket, _ = await setup(
        env, mic=True, captions=False, listen=[{"act": "backchannel"}, {"act": "submit"}]
    )
    async with serving(env.app) as host, media_socket(env, host, ticket) as ws:
        cursor = AudioCursor((await handshake(ws, ticket, mic=True))["mic_id"])
        out = await text_turn(ws, "你还记得上次吗？")
        await part(ws, out)
        await part(ws, out, 480)
        await receive(ws, "output.end")
        await send(ws, "hold", event_id="h", output_id=out, played_until=320)
        await say(ws, asr, cursor, "嗯")
        await receive(ws, "listen.start")
        await receive(ws, "listen.end")
        assert await receive(ws, "resume") == {
            "type": "resume",
            "hold_id": "h",
            "output_id": out,
            "reason": "backchannel",
        }
        await send(ws, "hold", event_id="h2", output_id=out, played_until=580)
        await say(ws, asr, cursor, "等下，是早上。", utterance="u2")
        await receive(ws, "listen.start")
        await receive(ws, "listen.end")
        cancel = await receive(ws, "cancel")
        assert cancel["hold_id"] == "h2"
        await send(
            ws, "interrupt", event_id="final", output_id=out, played_until=580, reason="new_input"
        )
        assert (await receive(ws, "settled"))["confirmed_until"] == 480
        out2 = (await receive(ws, "output.open"))["output_id"]
        assert out2 != out
        assert (await receive(ws, "input.accepted"))["source"] == "asr"
        await send(ws, "playback", output_id=out, state="done", played_until=960)
        await part(ws, out2)
        await part(ws, out2, 480)
        await receive(ws, "output.end")
        await send(ws, "hangup", event_id="bye", output_id=out2, played_until=120)
        assert (await receive(ws, "settled"))["confirmed_until"] == 0
        assert (await receive(ws, "ended"))["reason"] == "hangup"
    assert await history(wid) == [
        ("user", "你还记得上次吗？"),
        ("actor", FIRST),
        ("user", "等下，是早上。"),
    ]
    assert len(speech) == 4


async def test_mute_discards_partial_fresh_stream_and_asr_failure_keeps_text(
    logged_in, speech, asr
):
    from ling.ports.speech import SpeechError, SpeechErrorKind

    env = logged_in
    wid, ticket, _ = await setup(env, mic=True)
    async with serving(env.app) as host, media_socket(env, host, ticket) as ws:
        cursor = AudioCursor((await handshake(ws, ticket, mic=True))["mic_id"])
        await say(ws, asr, cursor, "半句话", final=False)
        await receive(ws, "listen.start")
        await receive(ws, "transcript")
        await send(ws, "mute", muted=True, event_id="mute")
        await receive(ws, "listen.end")
        assert (await receive(ws, "mic.state"))["mic_id"] is None
        await ws.send(cursor.send(b"\x03" * 640))
        await send(ws, "mute", muted=False, event_id="unmute")
        second = AudioCursor((await receive(ws, "mic.state"))["mic_id"])
        assert second.stream_id > cursor.stream_id
        await ws.send(cursor.send(b"\x04" * 640))
        asr[0].append(SpeechError(SpeechErrorKind.unavailable, "供应商内部细节"))
        await ws.send(second.send(bytes(640)))
        assert (await receive(ws, "mic.state"))["muted"]
        assert (await receive(ws, "error"))["code"] == "asr_unavailable"
        out = await text_turn(ws, "这句打字")
        await part(ws, out, text=FIRST)
        await part(ws, out, 480, SECOND)
        await receive(ws, "output.end")
        await send(ws, "playback", state="done", output_id=out, played_until=960)
        await receive(ws, "settled")
        await hangup(ws)
    assert await history(wid) == [("user", "这句打字"), ("actor", FIRST + SECOND)]
    assert [item[1:] for item in asr[1]] == [(0, bytes(640)), (0, bytes(640))]


@pytest.mark.parametrize(
    ("end", "handled", "reason"),
    [
        ("interrupted", "stopped", "这次回复被打断了"),
        ("unknown", "stopped", "未能确认这次回复的播放进度"),
        ("failed", "failed", "这次语音没能完整播出"),
    ],
    ids=["cut", "disconnect", "player"],
)
async def test_no_complete_phrase_keeps_real_playback_outcome(
    logged_in, speech, end, handled, reason
):
    env = logged_in
    wid, ticket, _ = await setup(env)
    async with serving(env.app) as host, media_socket(env, host, ticket) as ws:
        await handshake(ws, ticket)
        out = await text_turn(ws, "说到哪里了")
        await part(ws, out, text=FIRST)
        await part(ws, out, 480, SECOND)
        await receive(ws, "output.end")
        if end == "unknown":
            await ws.close()
        else:
            if end == "interrupted":
                await send(
                    ws,
                    "interrupt",
                    event_id="cut",
                    played_until=190,
                    output_id=out,
                    reason="button",
                )
            else:
                await send(ws, "playback", state="failed", output_id=out, played_until=190)
            assert (await receive(ws, "settled"))["state"] == end
            await hangup(ws)

    assert await history(wid) == [("user", "说到哪里了")]
    async with session_scope() as db:
        row = (await db.scalars(select(Message).where(Message.window_id == wid))).one()
        assert (row.handled_as, row.handled_reason) == (handled, reason)
        turn = await db.get(Turn, row.turn_id)
        assert turn.state == ("stopped" if handled == "stopped" else "completed")
        output = (await db.scalars(select(CallOutput))).one()
        assert output.state == end and not output.message_id and not output.sealed_prefix
        assert not await db.scalar(select(OutboxEvent).where(OutboxEvent.topic == "memory.extract"))


async def test_disconnect_keeps_checkpoint_no_unheard_promise(logged_in, speech):
    env = logged_in
    wid, ticket, _ = await setup(env)
    async with serving(env.app) as host, media_socket(env, host, ticket) as ws:
        await handshake(ws, ticket)
        out = await text_turn(ws, "去哪里")
        await part(ws, out, text=FIRST)
        await part(ws, out, 480, SECOND)
        await receive(ws, "output.end")
        await send(ws, "playback", state="playing", output_id=out, played_until=640)
        await send(ws, "playback", state="playing", output_id=out, played_until=320)
        assert (await receive(ws, "error"))["code"] == "invalid_cursor"
        async with session_scope() as db:
            checkpoint = (await db.scalars(select(CallOutput))).one()
            assert checkpoint.sealed_prefix and FIRST not in checkpoint.sealed_prefix
            sealed = env.app.state.secret_box.decrypt(checkpoint.sealed_prefix)
            prefix = Prefix.model_validate_json(sealed)
            assert prefix.text == FIRST and prefix.confirmed == 480 and SECOND not in sealed
            assert prefix.context.source_ids and prefix.turn_id == checkpoint.turn_id
        await ws.close()
    assert await history(wid) == [("user", "去哪里"), ("actor", FIRST)]
    async with session_scope() as db:
        result = (await db.scalars(select(CallOutput))).one()
        assert result.state == "unknown" and result.message_id and result.confirmed_until == 480
        assert not result.sealed_prefix


async def test_manual_stop_before_audio_cancels_only_current_generation(logged_in, speech):
    env = logged_in
    prepared = asyncio.Event()
    gate = asyncio.Event()

    async def held(request):
        if not prepared.is_set():
            prepared.set()
            yield ModelChunk(delta="这段话不能送进播放器。")
            await gate.wait()
        yield ModelChunk(delta="重新开口。")
        yield ModelChunk(done=True, finish_reason="stop")

    wid, ticket, _ = await setup(env, render=held)
    async with serving(env.app) as host, media_socket(env, host, ticket) as ws:
        await handshake(ws, ticket)
        out = await text_turn(ws, "第一件事")
        await asyncio.wait_for(prepared.wait(), 3)
        await send(ws, "interrupt", event_id="cut", output_id=out, played_until=0, reason="button")
        result = await receive(ws, "settled")
        assert result["state"] == "interrupted" and not speech
        gate.set()
        out2 = await text_turn(ws, "第二件事", "other")
        await send(ws, "interrupt", event_id="late", output_id=out, played_until=0, reason="button")
        await part(ws, out2, text="重新开口。")
        await receive(ws, "output.end")
        await send(ws, "playback", state="done", output_id=out2, played_until=480)
        await receive(ws, "settled")
        await hangup(ws)
    assert await history(wid) == [
        ("user", "第一件事"),
        ("user", "第二件事"),
        ("actor", "重新开口。"),
    ]


@pytest.mark.parametrize("optional", [
    {"after_seconds": 4000}, {"tone": "[轻声]"}, {"effect": "unknown"}, {"text": "<invalid>"},
])
async def test_answer_without_unusable_optional_detail(logged_in, speech, optional):
    wid, ticket, _ = await setup(logged_in, answer={"act": "accept", **optional})
    async with serving(logged_in.app) as host, media_socket(logged_in, host, ticket) as ws:
        await handshake(ws, ticket)
        await hangup(ws)
    assert not speech and await history(wid) == []


async def test_multiline_greeting_does_not_cancel_a_call(logged_in, speech):
    wid, ticket, _ = await setup(logged_in, answer={"act": "accept", "text": "好呀。\n我在听。"})
    async with serving(logged_in.app) as host, media_socket(logged_in, host, ticket) as ws:
        await handshake(ws, ticket)
        out = (await receive(ws, "output.open"))["output_id"]
        await part(ws, out, text="好呀。 ")
        await part(ws, out, 480, "我在听。")
        await receive(ws, "output.end")
        await send(ws, "playback", state="done", output_id=out, played_until=960)
        assert (await receive(ws, "settled"))["state"] == "completed"
        await hangup(ws)
    assert await history(wid) == [("actor", "好呀。 我在听。")]


async def test_decline_no_mic_no_fake_turn(logged_in, speech, asr):
    env = logged_in
    wid, ticket, _ = await setup(env, mic=True, answer={"act": "decline", "text": "这句不该念出来"})
    async with serving(env.app) as host, media_socket(env, host, ticket) as ws:
        await send(ws, "bind", call_id=ticket["call_id"], ticket=ticket["ticket"])
        await receive(ws, "bound")
        await send(ws, "ready", capture=True, playback=True)
        assert (await receive(ws, "ended"))["reason"] == "declined"
    assert not speech and not asr[1] and await history(wid) == []


async def test_retracted_source_stops_unplayed_reply(logged_in, speech):
    env = logged_in
    wid, ticket, _ = await setup(env)
    async with serving(env.app) as host, media_socket(env, host, ticket) as ws:
        await handshake(ws, ticket)
        out = await text_turn(ws, "我改主意了")
        await part(ws, out, text=FIRST)
        await part(ws, out, 480, SECOND)
        await receive(ws, "output.end")
        async with session_scope() as db:
            message = (await db.scalars(select(Message).where(Message.window_id == wid))).one()
            message.retracted_at = utcnow()
        assert (await receive(ws, "cancel"))["reason"] == "source_changed"
        await send(
            ws, "interrupt", event_id="gate", output_id=out, played_until=0, reason="revoked"
        )
        assert (await receive(ws, "settled"))["confirmed_until"] == 0
        await hangup(ws)
    assert await history(wid) == [("user", "我改主意了")]


async def test_voice_controls_are_executed_only_from_the_issued_menu(logged_in, speech):
    env = logged_in

    async def render(request):
        match = next(
            m
            for msg in request.messages
            if msg.role == "system" and "语气 说话方式" in msg.content and "叹气" in msg.content
            and (m := re.search(r"<<动作 (\S+) 动作名和参数>>", msg.content))
        )
        yield ModelChunk(delta=f"<<动作 {match[1]} 语气 轻声慢一点 | 叹气>>\n没事，我在呢。")
        yield ModelChunk(done=True, finish_reason="stop")

    wid, ticket, _ = await setup(env, render=render)
    async with serving(env.app) as host, media_socket(env, host, ticket) as ws:
        await handshake(ws, ticket)
        out = await text_turn(ws, "没事")
        await part(ws, out, text="没事，我在呢。")
        await receive(ws, "output.end")
        await send(ws, "playback", state="done", output_id=out, played_until=480)
        await receive(ws, "settled")
        await hangup(ws)
    assert speech[0][1].instruction == "轻声慢一点" and speech[0][1].effect == "sighing"
    assert await history(wid) == [("user", "没事"), ("actor", "没事，我在呢。")]


async def test_wait_timer_is_invalidated_by_new_partial_and_mute(logged_in, speech, asr):
    env = logged_in
    wid, ticket, model = await setup(env, mic=True, listen=[{"act": "wait", "after_seconds": 0.1}])
    async with serving(env.app) as host, media_socket(env, host, ticket) as ws:
        cursor = AudioCursor((await handshake(ws, ticket, mic=True))["mic_id"])
        await say(ws, asr, cursor, "那个……")
        await receive(ws, "listen.start")
        await receive(ws, "transcript")
        async with asyncio.timeout(3):
            while len(model.requests) < 2:
                await asyncio.sleep(0.01)
        await say(ws, asr, cursor, "其实", utterance="u2", final=False)
        await receive(ws, "transcript")
        await send(ws, "mute", muted=True, event_id="stop")
        await receive(ws, "listen.end")
        await receive(ws, "mic.state")
        await asyncio.sleep(0.15)
        await hangup(ws)
    assert not speech and await history(wid) == []


async def test_mic_acknowledges_distinct_packets_not_words(logged_in, speech, asr):
    wid, ticket, _ = await setup(logged_in, mic=True, captions=False)
    async with serving(logged_in.app) as host, media_socket(logged_in, host, ticket) as ws:
        cursor = AudioCursor((await handshake(ws, ticket, mic=True))["mic_id"])
        first = cursor.send(bytes(640))
        await ws.send(first)
        await ws.send(first)
        for _ in range(9):
            await ws.send(cursor.send(bytes(640)))
        ack = await receive(ws, "mic.ack")
        assert ack == {"type": "mic.ack", "mic_id": cursor.stream_id, "received_until": 3200}
        await hangup(ws)
    assert await history(wid) == []


async def test_media_grant_only_renews_on_a_valid_connection(logged_in, speech, monkeypatch):
    from datetime import timedelta

    from ling.infra.voice_calls import VoiceCall
    from ling.voice_calls import media

    # A bound client already has a timer. Hold admission through the first
    # renewal so the test covers a slow connection without depending on load.
    connect = asyncio.Event()
    renew = media.renew

    async def gated_renew(*args, **kwargs):
        if kwargs.get("connecting"):
            await asyncio.wait_for(connect.wait(), 8)
        return await renew(*args, **kwargs)

    monkeypatch.setattr(media, "LIVE_TTL", timedelta(seconds=3))
    monkeypatch.setattr(media, "renew", gated_renew)
    _, ticket, _ = await setup(logged_in)
    async with serving(logged_in.app) as host, media_socket(logged_in, host, ticket) as ws:
        await send(ws, "bind", call_id=ticket["call_id"], ticket=ticket["ticket"])
        assert (await receive(ws, "bound"))["ttl_ms"] == 3000
        await send(ws, "ready", capture=False, playback=True, resources=[])
        assert (await receive(ws, "grant"))["ttl_ms"] == 3000
        async with session_scope() as db:
            call = await db.get(VoiceCall, ticket["call_id"])
            assert call.status == "bound" and call.connected_at is None
        connect.set()
        async with asyncio.timeout(8):
            while (frame := await receive(ws))["type"] == "grant":
                assert frame["ttl_ms"] == 3000
        assert frame["type"] == "connected" and frame["mic_id"] is None
        assert (await receive(ws, "grant"))["ttl_ms"] == 3000
        await hangup(ws)


async def test_early_asr_loss_during_connect_keeps_text_and_no_dead_microphone(
    logged_in, speech, monkeypatch
):
    from ling.ports.speech import SpeechError, SpeechErrorKind
    from ling.voice_calls import media

    env = logged_in
    wid, ticket, _ = await setup(env, mic=True)
    admitting, failed = asyncio.Event(), asyncio.Event()
    original_renew = media.renew

    async def gate(*args, **kwargs):
        if kwargs.get("connecting"):
            admitting.set()
            await asyncio.wait_for(failed.wait(), 3)
        return await original_renew(*args, **kwargs)

    async def recognize(self, frames, options, *, call):
        reader = asyncio.create_task(anext(frames))
        try:
            await admitting.wait()
            if reader.done():
                yield AsrEvent("ignored", 1, "", True)
            raise SpeechError(SpeechErrorKind.unavailable, "不可用")
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
            asyncio.get_running_loop().call_soon(failed.set)

    monkeypatch.setattr(media, "renew", gate)
    monkeypatch.setattr(BailianAudio, "recognize_stream", recognize)
    async with serving(env.app) as host, media_socket(env, host, ticket) as ws:
        assert (await handshake(ws, ticket, mic=True))["mic_id"] is None
        assert (await receive(ws, "error"))["code"] == "asr_unavailable"
        out = await text_turn(ws, "改用文字")
        await part(ws, out, text=FIRST)
        await part(ws, out, 480, SECOND)
        await receive(ws, "output.end")
        await send(ws, "playback", state="done", output_id=out, played_until=960)
        await receive(ws, "settled")
        await hangup(ws)
    assert await history(wid) == [("user", "改用文字"), ("actor", FIRST + SECOND)]


async def test_role_can_think_while_transport_opens_no_unapproved_tts(
    logged_in, speech, monkeypatch
):
    from ling.ports.speech import SpeechError, SpeechErrorKind

    env = logged_in
    dialing, thinking, allow_reply = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def prepare(self):
        dialing.set()
        await thinking.wait()
        raise SpeechError(SpeechErrorKind.timeout, "preconnect failed")

    async def generate(request):
        thinking.set()
        await allow_reply.wait()
        yield ModelChunk(delta="好了。")
        yield ModelChunk(done=True, finish_reason="stop")

    monkeypatch.setattr(BailianAudio, "prepare_synthesis", prepare)
    wid, ticket, _ = await setup(env, render=generate)
    async with serving(env.app) as host, media_socket(env, host, ticket) as ws:
        await handshake(ws, ticket)
        out = await text_turn(ws, "在听吗")
        await asyncio.wait_for(asyncio.gather(dialing.wait(), thinking.wait()), 3)
        assert not speech
        allow_reply.set()
        await part(ws, out, text="好了。")
        await receive(ws, "output.end")
        await send(ws, "playback", state="done", output_id=out, played_until=480)
        await receive(ws, "settled")
        await hangup(ws)
    assert len(speech) == 1 and await history(wid) == [("user", "在听吗"), ("actor", "好了。")]


async def test_call_uses_role_and_visible_memory_without_reading_out_its_context(
    logged_in, speech, asr
):
    env = logged_in
    question = "你还记得旧书店的猫叫什么吗？"
    line = "啊，想起来啦，小舟，它叫冬青。"
    prompts = []

    async def render(request):
        prompts.append("\n".join(m.content for m in request.messages))
        yield ModelChunk(delta=line)
        yield ModelChunk(done=True, finish_reason="stop")

    wid, ticket, model = await setup(env, mic=True, render=render)
    async with session_scope() as db:
        persona = await db.get(Persona, env.settings.persona_id)
        persona.system_prompt = "想起往事会脱口而出「啊，想起来啦」。"
        other = Subject(id="other-reader")
        db.add(other)
        await db.flush()
        await CoreMemoryService(db).upsert(
            subject_id=env.subject_id, label="称呼", text="叫对方小舟"
        )
        await CoreMemoryService(db).upsert(subject_id=other.id, label="称呼", text="叫对方小桥")
        for key, owner, cat in (
            ("seen", env.subject_id, "冬青"),
            ("hidden", other.id, "松果"),
            ("withdrawn", env.subject_id, "桑葚"),
        ):
            db.add(
                MemoryRow(
                    id=f"mem-cat-{key}",
                    subject_id=owner,
                    kind="assertion",
                    text=f"旧书店的猫叫{cat}",
                    origin="user_statement",
                    visibility="subject_private",
                    confidence=0.95,
                    source_event_ids=[f"story:{key}"],
                    retracted=key == "withdrawn",
                )
            )

    async with serving(env.app) as host, media_socket(env, host, ticket) as ws:
        cursor = AudioCursor((await handshake(ws, ticket, mic=True))["mic_id"])
        await say(ws, asr, cursor, question)
        await receive(ws, "listen.start")
        await receive(ws, "transcript")
        await receive(ws, "listen.end")
        out = (await receive(ws, "output.open"))["output_id"]
        assert (await receive(ws, "input.accepted"))["source"] == "asr"
        await part(ws, out, text=line)
        await receive(ws, "output.end")
        await send(ws, "playback", state="done", output_id=out, played_until=480)
        assert (await receive(ws, "settled"))["confirmed_until"] == 480
        await hangup(ws)

    dialogue = next(p for p in prompts if "正在实时通话" in p)
    assert all(
        item in dialogue for item in ("啊，想起来啦", "叫对方小舟", "旧书店的猫叫冬青", question)
    )
    every_request = "\n".join(m.content for req in model.requests for m in req.messages)
    assert all(item not in every_request for item in ("小桥", "松果", "桑葚"))
    assert [phrase.text for _, phrase, _ in speech] == [line]
    assert await history(wid) == [("user", question), ("actor", line)]


async def test_forgotten_context_stops_a_greeting_even_during_synthesis(
    logged_in, speech, monkeypatch
):
    env = logged_in
    entered = asyncio.Event()
    release = asyncio.Event()
    synth = BailianAudio.synthesize

    async def delayed(self, phrase, *, call):
        entered.set()
        await release.wait()
        async for part in synth(self, phrase, call=call):
            yield part

    monkeypatch.setattr(BailianAudio, "synthesize", delayed)
    wid, ticket, _ = await setup(env, answer={"act": "accept", "text": "那家书店又开门啦。"})
    async with serving(env.app) as host, media_socket(env, host, ticket) as ws:
        await handshake(ws, ticket)
        out = (await receive(ws, "output.open"))["output_id"]
        await asyncio.wait_for(entered.wait(), 3)
        async with session_scope() as db:
            subject = await db.get(Subject, env.subject_id)
            subject.forget_generation += 1
        release.set()
        assert (await receive(ws, "cancel"))["reason"] == "source_changed"
        await send(ws, "interrupt", event_id="forget", output_id=out, played_until=0, reason="stop")
        assert (await receive(ws, "settled"))["confirmed_until"] == 0
        await hangup(ws)
    assert await history(wid) == []


@pytest.mark.parametrize("mode", ["quiet", "partial", "interrupted", "mute"])
async def test_role_may_revisit_silence_once_after_a_spoken_reply(logged_in, speech, asr, mode):
    env = logged_in
    first = "好，你慢慢看。"
    again = "刚翻到哪儿啦？"

    async def render(request):
        code = next(
            match[1]
            for m in request.messages
            if m.role == "system" and "安静后再想 秒数" in m.content
            and (match := re.search(r"<<动作 (\S+) 动作名和参数>>", m.content))
        )
        yield ModelChunk(delta=f"<<动作 {code} 安静后再想 1>>\n{first}")
        yield ModelChunk(done=True, finish_reason="stop")

    wid, ticket, model = await setup(
        env,
        mic=True,
        render=render,
        quiet={"act": "initiative", "text": again, "tone": "轻一点", "after_seconds": 0.1},
    )
    async with serving(env.app) as host, media_socket(env, host, ticket) as ws:
        cursor = AudioCursor((await handshake(ws, ticket, mic=True))["mic_id"])
        out = await text_turn(ws, "我找找那本书，你等一下。")
        await part(ws, out, text=first)
        await receive(ws, "output.end")
        if mode == "interrupted":
            await send(
                ws, "interrupt", event_id="stop", output_id=out, played_until=260, reason="button"
            )
        else:
            await send(ws, "playback", state="done", output_id=out, played_until=480)
        await receive(ws, "settled")
        if mode == "quiet":
            opened = await receive(ws, "output.open")
            assert opened["kind"] == "initiative" and "input_id" not in opened
            out = opened["output_id"]
            await part(ws, out, text=again)
            await receive(ws, "output.end")
            await send(ws, "playback", state="done", output_id=out, played_until=480)
            await receive(ws, "settled")
        elif mode == "partial":
            await say(ws, asr, cursor, "找到", final=False)
            await receive(ws, "listen.start")
            await receive(ws, "transcript")
        elif mode == "mute":
            await send(ws, "mute", event_id="mute", muted=True)
            await receive(ws, "mic.state")
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(ws.recv(), 1.2)
        await hangup(ws)
    rechecks = [r for r in model.requests if "双方仍然安静" in r.messages[0].content]
    assert len(rechecks) == int(mode == "quiet")
    if rechecks:
        assert first in "\n".join(m.content for m in rechecks[0].messages)
    assert [task[1].text for task in speech] == ([first, again] if mode == "quiet" else [first])
    history_items = await history(wid)
    assert history_items == [("user", "我找找那本书，你等一下。")] + (
        [] if mode == "interrupted" else [("actor", first)]
    ) + ([("actor", again)] if mode == "quiet" else [])


@pytest.mark.parametrize("followup", ["correction", "noise", "muted"])
async def test_continued_speech_before_first_audio_keeps_the_floor(
    logged_in, speech, asr, followup
):
    env = logged_in
    entered = asyncio.Event()
    ready = asyncio.Event()

    async def render(request):
        entered.set()
        await ready.wait()
        yield ModelChunk(
            delta=SECOND if any("改成上午" in m.content for m in request.messages) else FIRST
        )
        yield ModelChunk(done=True, finish_reason="stop")

    wid, ticket, _ = await setup(env, mic=True, captions=False, render=render)
    async with serving(env.app) as host, media_socket(env, host, ticket) as ws:
        cursor = AudioCursor((await handshake(ws, ticket, mic=True))["mic_id"])
        out = await text_turn(ws, "周日见吗？")
        await asyncio.wait_for(entered.wait(), 3)
        await say(ws, asr, cursor, "改", final=False)
        await receive(ws, "listen.start")
        ready.set()
        # A partial transcription cannot cancel a turn or let its opening audio talk over us.
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(ws.recv(), 0.65)
        if followup == "muted":
            await send(ws, "mute", muted=True, event_id="m1")
        else:
            await say(ws, asr, cursor, "改成上午。" if followup == "correction" else "", revision=2)
        await receive(ws, "listen.end")
        if followup == "muted":
            await receive(ws, "mic.state")
        if followup == "correction":
            assert (await receive(ws, "cancel"))["output_id"] == out
            await send(
                ws, "interrupt", event_id="next", output_id=out, played_until=0, reason="new_input"
            )
            assert (await receive(ws, "settled"))["confirmed_until"] == 0
            out = (await receive(ws, "output.open"))["output_id"]
            assert (await receive(ws, "input.accepted"))["source"] == "asr"
        await part(ws, out)
        await receive(ws, "output.end")
        await send(ws, "playback", state="done", output_id=out, played_until=480)
        await receive(ws, "settled")
        await hangup(ws)
    history_items = await history(wid)
    assert [r for r, _ in history_items].count("actor") == 1
    assert [m for r, m in history_items if r == "user"] == ["周日见吗？"] + (
        ["改成上午。"] if followup == "correction" else []
    )
    expected = SECOND if followup == "correction" else FIRST
    assert [phrase.text for _, phrase, _ in speech] == [expected]
    assert history_items[-1] == ("actor", expected)


async def test_private_commands_fail_only_their_own_output(logged_in, speech, asr):
    env = logged_in
    wid, ticket, _ = await setup(env, mic=True, captions=False)
    async with serving(env.app) as host, media_socket(env, host, ticket) as ws:
        cursor = AudioCursor((await handshake(ws, ticket, mic=True))["mic_id"])
        await send(ws, "input.text", event_id="cmd", text="/reset")
        for source in ("text", "asr"):
            if source == "asr":
                await say(ws, asr, cursor, "请忘记我的住址。")
                await receive(ws, "listen.start")
                await receive(ws, "listen.end")
            rejected = (await receive(ws, "output.open"))["output_id"]
            assert await receive(ws, "error") == {
                "type": "error",
                "scope": "output",
                "output_id": rejected,
                "code": "private_chat_required",
                "retryable": False,
                **({"event_id": "cmd"} if source == "text" else {}),
            }
            assert (await receive(ws, "settled"))["state"] == "failed"
        assert await history(wid) == [] and not speech
        await say(ws, asr, cursor, "周日见吗？", utterance="u2")
        await receive(ws, "listen.start")
        await receive(ws, "listen.end")
        out = (await receive(ws, "output.open"))["output_id"]
        assert (await receive(ws, "input.accepted"))["source"] == "asr"
        await part(ws, out)
        await part(ws, out, 480)
        await receive(ws, "output.end")
        await send(ws, "playback", output_id=out, state="done", played_until=960)
        assert (await receive(ws, "settled"))["state"] == "completed"
        await hangup(ws)
    assert len(speech) == 2
    assert await history(wid) == [("user", "周日见吗？"), ("actor", FIRST + SECOND)]
