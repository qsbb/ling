"""只有行为请求正常收尾后才能确定目标。"""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from ling.kernel.behavior import request_behavior
from ling.kernel.self_recall import RecallOffer, SelfMessage
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk, ModelChunkKind

COMMAND = '{"action":"recall","code":"7K4P","target":"r1"}'
TARGET = SelfMessage("first", "turn", datetime.now(UTC), None, "金黄色。")
OFFER = RecallOffer("7K4P", "window", "actor", "web", None, None, {"r1": TARGET}, "source")
STOP = ModelChunk(done=True, finish_reason="stop")


async def _choose(*chunks, cancelled=None, timeout=2):
    async def stream(*args, **kwargs):
        outcome = StreamOutcome()
        for chunk in chunks:
            if chunk == "block":
                await asyncio.Event().wait()
            else:
                yield chunk, outcome

    decision = await request_behavior(
        SimpleNamespace(stream=stream), None, prompt="test", observation={},
        require_stop=True, cancelled=cancelled, timeout=timeout, limit=256,
    )
    return OFFER.resolve(decision)


async def test_split_behavior_choice():
    for i in range(len(COMMAND) + 1):
        assert await _choose(ModelChunk(COMMAND[:i]), ModelChunk(COMMAND[i:]), STOP) is TARGET


@pytest.mark.parametrize("raw", [
    "示例 " + COMMAND, "`" + COMMAND + "`", COMMAND + "正文",
    "<<撤回>>", "<<撤回 r1>>", "<<动作 7K4P 撤回 r1>>", COMMAND.replace("7K4P", "8K4P"),
    COMMAND.replace("r1", "r2"), COMMAND.replace("r1", "first"), COMMAND.replace("r1", "m1"),
    COMMAND.replace("r1", "r1 | 戳 u1"), COMMAND + COMMAND, COMMAND[:-1],
    COMMAND.replace('"r1"', '["r1"]'), COMMAND.replace('"r1"', 'null'),
    COMMAND.replace('"action"', '"action":"continue","action"'),
    COMMAND.replace('"target"', '"target":"r2","target"'),
    COMMAND.replace('"code"', '"code":"xxxx","code"'),
    COMMAND.replace('"action"', '"other":true,"action"'),
    COMMAND.replace('"recall"', '"continue"'), '{"action":"continue"}',
    COMMAND + " " * 256, "[" + COMMAND + "]",
])
async def test_no_implicit_fallback_or_normalization(raw):
    assert await _choose(ModelChunk(raw), STOP) is None


@pytest.mark.parametrize("tail", [
    [], [ModelChunk(done=True)], [ModelChunk(done=True, finish_reason="length")],
    [STOP, STOP], [STOP, ModelChunk("extra")], [ModelChunk(tool_call_complete=True), STOP],
    [ModelChunk(kind=ModelChunkKind.tool_call), STOP], [ModelChunk(provider_call_id="tool"), STOP],
])
async def test_only_a_single_clean_terminal_frame(tail):
    assert await _choose(ModelChunk(COMMAND), *tail) is None


async def test_stop_and_actual_deadline_discard_complete_looking_json():
    assert await _choose(ModelChunk(COMMAND), STOP, cancelled=lambda: True) is None
    assert await _choose(ModelChunk(COMMAND), "block", STOP, timeout=0.01) is None
