import asyncio
import json
from pathlib import Path

import pytest

from ling.contracts.voice_calls import (
    AudioCursor,
    AudioPacket,
    ControlFrame,
    Hold,
    Interrupt,
    Playback,
)
from ling.ports.speech import SpeechCall, TtsChunk
from ling.ports.voice_calls import Phrase
from ling.voice_calls.playback import LEAD_SAMPLES, Output

VECTORS = json.loads((Path(__file__).parents[2] / "contracts/voice-calls/vectors.json").read_text())
CALL = SpeechCall("op", "attempt", "window", "turn", 1)


@pytest.mark.parametrize("trace", VECTORS["traces"], ids=lambda t: t["name"])
def test_public_cursor_traces(trace):
    outputs = {}
    parts = {}
    inputs = []
    cues = {}
    for step in trace["steps"]:
        event = step.get("s") or step.get("c") or {}
        kind = event.get("type")
        if kind == "output.open":
            active = Output(
                event["output_id"],
                event["kind"],
                input_id=event.get("input_id"),
                listen_id=event.get("listen_id"),
            )
            assert active.id not in outputs
            outputs[active.id] = active
        elif kind == "input.accepted":
            assert active.input_id == event["input_id"] and active.kind == "reply"
            assert active.listen_id == event.get("listen_id")
            assert event["source"] == ("asr" if active.listen_id else "text")
            inputs.append(active.input_id)
        elif kind == "cue":
            assert event["cue_id"] not in cues
            assert event["anchor"].get("output_id") == active.id or (
                active.listen_id and event["anchor"].get("listen_id") == active.listen_id
            )
            cues[event["cue_id"]] = (event["operation_id"], "sent")
        elif kind == "cue.receipt":
            assert cues[event["cue_id"]][0] == event["operation_id"]
            cues[event["cue_id"]] = (event["operation_id"], event["state"])
        elif kind == "output.part":
            parts[event["part_id"]] = event["text"]
        elif "audio" in step:
            packet = step["audio"]
            assert active.active and active.sent == packet["from"]
            assert not active.hold_id and active.id == packet["output_id"]
            assert active.sent < packet["until"] <= active.played + LEAD_SAMPLES
            active.sent = packet["until"]
        elif kind == "output.boundary":
            active.boundary(event["end_sample"], parts[event["part_id"]])
        elif kind == "output.end":
            assert active.sent == event["total_samples"]
            active.eof = True
        elif kind == "cancel":
            active.freeze()
        elif kind == "resume":
            assert active.resume(event["hold_id"])
        elif kind in ("playback", "hold", "interrupt"):
            result = active.receipt(ControlFrame.model_validate(event).root)
            assert result == (
                active.id == event["output_id"] and "reject_progress" not in trace["expect"]
            )
        elif kind == "settled":
            assert active.result().state == event["state"]
            assert active.confirmed == event["confirmed_until"]
        elif step.get("test") == "disconnect":
            active.seal("unknown")
        elif step.get("test") == "late_tts_chunk":
            assert not active.active
    result = next(iter(outputs.values())).result()
    expected = trace["expect"]
    assert inputs == expected["accepted_inputs"]
    assert {cue: status for cue, (_, status) in cues.items()} == expected.get("cues", {})
    assert (result.state, result.text, result.confirmed_until) == (
        expected["output_state"],
        expected["confirmed_text"],
        expected["confirmed_until"],
    )
    if "active_output" in expected:
        assert active.id == expected["active_output"] and active.active


def progress(position, state="playing", output=1):
    return Playback(type="playback", output_id=output, played_until=position, state=state)


def hold(token, position):
    return Hold(type="hold", event_id=token, output_id=1, played_until=position)


def interrupt(position):
    return Interrupt(
        type="interrupt", event_id="i", output_id=1, played_until=position, reason="manual"
    )


def test_late_boundary_stale_and_mismatched_cursors():
    out = Output(1, "reply")
    out.sent = 1800
    assert out.receipt(progress(1300))
    assert not out.text
    out.boundary(1200, "甲")
    assert out.text == "甲"
    out.boundary(1800, "乙")
    assert not out.receipt(progress(1600, output=9))
    assert not out.receipt(progress(0))
    assert not out.receipt(progress(1800, "done"))
    assert out.receipt(hold("h1", 1300))
    assert not out.receipt(progress(1800))
    assert not out.receipt(hold("h2", 1300))
    assert out.resume("h1") and out.receipt(hold("h2", 1300))
    assert not out.resume("h1") and out.hold_id == "h2"
    assert out.receipt(interrupt(1300))
    assert not out.resume("h2")
    assert not out.receipt(progress(1800, "done"))
    out.boundary(1800, "改写")
    assert out.result().state == "interrupted" and out.result().text == "甲"


class TestSink:
    __test__ = False

    def __init__(self):
        self.events = []
        self.cursor = AudioCursor(1)
        self.packets = asyncio.Queue()
        self.done = asyncio.Event()

    async def check(self, out):
        pass

    async def checkpoint(self, out):
        out.persisted = out.confirmed

    async def send(self, kind, **fields):
        self.events.append((kind, fields))
        if kind == "output.end":
            self.done.set()

    async def frame(self, raw):
        packet = AudioPacket.decode(raw, uplink=False)
        assert self.cursor.accept(packet)
        self.packets.put_nowait(self.cursor.position)
        await asyncio.sleep(0)

    async def cue(self, out, action, start):
        self.events.append(("cue", {"start": start, "action": action}))


class Synth:
    def __init__(self, data):
        self.data = data
        self.calls = []
        self.closed = 0

    async def synthesize(self, phrase, *, call):
        self.calls.append(phrase)
        try:
            for i, part in enumerate(self.data):
                yield TtsChunk(i, part)
        finally:
            self.closed += 1


async def test_backpressure_hold_and_resume_at_exact_sample_no_resynthesis():
    async with asyncio.timeout(3):
        sink = TestSink()
        audio = Synth([b"\0", bytes(2 * LEAD_SAMPLES + 9)])
        phrase = Phrase("一段话。", action="nod")
        out = Output(1, "reply")
        task = asyncio.create_task(out.render(sink, audio, CALL, [phrase]))
        cursor = 0
        while cursor < LEAD_SAMPLES:
            cursor = await sink.packets.get()
        assert out.receipt(hold("h1", 480))
        await asyncio.sleep(0.01)
        assert sink.packets.empty() and not task.done()
        assert out.resume("h1")
        assert await sink.packets.get() == LEAD_SAMPLES + 5
        await sink.done.wait()
        assert not task.done() and not out.text
        assert out.receipt(progress(LEAD_SAMPLES + 5, "done"))
        result = await task
        assert result.state == "completed" and result.text == phrase.text
        assert audio.calls == [phrase] and audio.closed == 1
        assert sink.events[0][1].get("text") is None
        assert ("cue", {"start": 0, "action": "nod"}) in sink.events


async def test_barge_in_cancels_before_late_audio_and_keeps_confirmed_prefix():
    async with asyncio.timeout(2):
        sink = TestSink()

        class PausingSynth(Synth):
            async def synthesize(self, phrase, *, call):
                if phrase.text == "甲":
                    yield TtsChunk(0, bytes(956))
                    return
                try:
                    yield TtsChunk(0, bytes(960))
                    await asyncio.Event().wait()
                    yield TtsChunk(1, bytes(2))
                finally:
                    self.closed += 1

        audio = PausingSynth([])
        out = Output(1, "reply", captions=True)
        render = asyncio.create_task(out.render(sink, audio, CALL, [Phrase("甲"), Phrase("乙")]))
        assert await sink.packets.get() == 478
        assert await sink.packets.get() == 958
        await asyncio.sleep(0)
        assert out.receipt(hold("speech", 600))
        stopping = asyncio.create_task(out.stop(sink, "barge_in"))
        await asyncio.sleep(0)
        assert out.stopping and not out.resume("speech")
        assert out.receipt(interrupt(600))
        await stopping
        played = await render
        assert played.text == "甲" and played.confirmed_until == 478
        assert played.state == "interrupted" and audio.closed == 1
        assert sink.events[-1][0] == "cancel" and sink.events[-1][1]["hold_id"] == "speech"
        assert not sink.done.is_set()


async def test_corrupt_audio_or_cancel_before_first_sample_never_advances():
    sink = TestSink()
    out = Output(1, "reply")
    result = await out.render(sink, Synth([bytes(959)]), CALL, [Phrase("甲")])
    assert result.state == "failed" and not result.text and sink.packets.empty()
    assert sink.events[-1][0] == "error"
    out = Output(1, "reply")
    assert out.receipt(interrupt(0))
    audio = Synth([bytes(960)])
    assert (await out.render(sink, audio, CALL, [Phrase("甲")])).state == "interrupted"
    assert not audio.calls


async def test_timing_does_not_guess_missing_stages_when_cancelled(monkeypatch):
    events = []
    monkeypatch.setattr(
        "ling.voice_calls.timing.emit_event",
        lambda *args, **kwargs: events.append(kwargs["attributes"]),
    )
    out = Output(1, "reply")
    assert out.receipt(interrupt(0))
    result = await out.render(TestSink(), Synth([]), CALL, [Phrase("永远不会播放")])
    out.timing.emit(device=True, kind=out.kind, state=result.state, turn_id=None)
    assert len(events) == 1
    duration = events[0].pop("duration_ms")
    assert duration >= 0
    assert events == [{"source": "reply", "endpoint": "device", "outcome": "interrupted"}]


async def test_partial_speaker_progress_does_not_admit_an_entire_extra_packet():
    async with asyncio.timeout(3):
        sink = TestSink()
        out = Output(1, "reply")
        audio = Synth([bytes(2 * (LEAD_SAMPLES + 480))])
        task = asyncio.create_task(out.render(sink, audio, CALL, [Phrase("一段话。")]))
        try:
            while await sink.packets.get() < LEAD_SAMPLES:
                pass
            await asyncio.sleep(0)
            assert out.sent == LEAD_SAMPLES and out.receipt(progress(1))
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(sink.packets.get(), 0.05)
            assert out.receipt(progress(480))
            assert await sink.packets.get() == LEAD_SAMPLES + 480
            await sink.done.wait()
            assert out.receipt(progress(out.sent, "done"))
        finally:
            out.seal("unknown")
            await task
