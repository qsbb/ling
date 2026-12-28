"""Synthetic signal checks on the audio clock, no recording or external endpoint."""

import math
import random
import struct

import pytest

from ling.contracts.voice_calls import AudioPacket
from ling.ports.speech import AsrEvent
from ling.ports.voice_calls import Phrase
from ling.voice_calls.listening import Microphone, Observations
from ling.voice_calls.reply import phrasing


def tone(hz, amplitude, ms=400):
    return b"".join(
        struct.pack("<h", round(amplitude * math.sin(n * 2 * math.pi * hz / 16_000)))
        for n in range(16 * ms)
    )


def event(start=0, end=400, final=True):
    return AsrEvent("u", 1, "好，今天。", final, start, end)


def test_only_final_audio_with_timing_contributes_prosody_not_a_mood():
    samples = Observations()
    samples.add(tone(200, 4000), False)
    assert not samples.describe(event(final=False))
    assert not samples.describe(event(start=None))
    assert not samples.describe(event(end=4200))
    one = samples.describe(event())
    assert "200、200、200Hz" in one and "0.40秒" in one and "dB" not in one
    samples.add(bytes(16 * 200 * 2), False)
    samples.add(tone(250, 2000), False)
    two = samples.describe(event(600, 1000))
    assert "200毫秒" in two and "-6.0dB" in two and "250、250、250Hz" in two
    assert not samples.describe(event(600, 1000))
    samples.add(tone(200, 4000), True)
    three = samples.describe(event(1000, 1400))
    assert "回声" in three and "Hz" not in three and "dB" not in three


@pytest.mark.parametrize("data", [bytes(12800), random.Random(1).randbytes(12800), tone(220, 20)])
def test_no_estimated_pitch_on_silence_weak_signal_or_noise(data):
    samples = Observations()
    samples.add(data, False)
    assert "Hz" not in samples.describe(event())


async def test_stop_drops_every_queued_audio_frame():
    mic = Microphone(1)
    mic.put(AudioPacket(1, 0, 0, bytes(640)), overlap=False)
    mic.stop()
    mic.put(AudioPacket(1, 1, 320, bytes(640)), overlap=False)
    assert not [frame async for frame in mic._uplink()]
    assert mic.cursor.position == 320


def test_phrase_boundaries_preserve_original_text_and_action_once():
    raw = Phrase("“是 3.5 吗？”\n嗯……是呀。", "轻快", "giggles", "g1")
    parts = phrasing(raw)
    assert [item.text for item in parts] == ["“是 3.5 吗？”\n", "嗯……", "是呀。"]
    assert "".join(item.text for item in parts) == raw.text
    assert all(item.instruction == raw.instruction for item in parts)
    assert [item.action for item in parts] == ["g1", "", ""]
    assert [item.effect for item in parts] == ["giggles", "", ""]
    assert phrasing(Phrase("")) == []
