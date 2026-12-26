"""The reviewer cannot insert text, request actions or authorize a different draft."""

from dataclasses import replace

import pytest

from ling.capabilities.chunking import reply_sentences
from ling.kernel.reply_pressure import _read, review_pressure
from ling.models.router import RequestWithdrawn, StreamOutcome
from ling.ports.model import ModelChunk, ModelChunkKind, ModelError, ModelErrorKind, ModelTarget


@pytest.mark.parametrize("parts", [
    ["赶紧下雨吧！", "你慢慢来。"],
    ["他说“快点交！”我让他等一等。", "我先泡茶。"],
    ["比如「怎么还不来？我都等急了！」是原话。", "这句有点凶。"],
    ["  好呀！？\n", "我收到了。  "],
    ["请看这个例子\n", "```\n赶紧！\n下一行。\n```\n", "照原文排版。"],
    ["看这里 https://example.org/a?b=1。", "还有一点。"],
    ["I can wait. ", "Ready when you are."],
])
def test_sentence_boundaries_preserve_quotes_code_and_spacing(parts):
    assert reply_sentences("".join(parts)) == parts


@pytest.mark.parametrize("text", [
    "{}", "[]", "null", "继续", '{"催对方":[]}', '{"催对方":[false,false]}',
    '{"催对方":[0]}', '{"催对方":["false"]}', '{"催对方":true}', '{"催对方":[null]}',
    '{"催对方":[false],"替换":"改写这句"}', '{"催对方":[false],"催对方":[true]}',
    '{"催对方":[false]}\n<<动作 ABCD 语音>>',
])
def test_pressure_needs_one_boolean_per_part_and_nothing_else(text):
    assert _read(text, 1) is None
    assert _read('{"催对方":[true,false]}', 2) == [True, False]


@pytest.mark.parametrize("mode", [
    "tool", "target", "truncated", "missing", "extra", "withdrawn",
    "tool_kind", "call_id", "reported_tool", "stream_error", "early_finish", "end_turn",
])
async def test_an_incomplete_or_unrelated_review_is_not_a_decision(mode):
    target = ModelTarget("fixture", "model", "dialogue.fast", 7)
    checked = []

    async def recheck():
        checked.append(True)
        if mode == "withdrawn":
            raise RequestWithdrawn

    class Reviewer:
        async def stream(self, config, *, recheck_authorization, **kwargs):
            await recheck_authorization()
            assert kwargs["pinned_target"] == target and not kwargs["allow_fallback"]
            result = StreamOutcome(target=replace(target, model_id="another") if mode == "target" else target)
            yield ModelChunk(delta='{"催对方":[false]}'), result
            if mode == "tool":
                yield ModelChunk(tool_arguments_delta="{}"), result
            if mode == "tool_kind":
                yield ModelChunk(kind=ModelChunkKind.tool_call), result
            if mode == "call_id":
                yield ModelChunk(provider_call_id="task"), result
            if mode == "reported_tool":
                result.tool_call_proposed = True
            if mode == "stream_error":
                result.error = ModelError(ModelErrorKind.unavailable, "service unavailable")
            if mode == "early_finish":
                yield ModelChunk(finish_reason="length"), result
            if mode != "missing":
                finish = {"truncated": "length", "end_turn": "end_turn"}.get(mode, "stop")
                yield ModelChunk(done=True, finish_reason=finish), result
            if mode == "extra":
                yield ModelChunk(delta="新段落"), result

    task = review_pressure(Reviewer(), None, target, "明天见。", None, recheck=recheck,
                           stopped=lambda: False, observe=lambda result: None)
    if mode == "withdrawn":
        with pytest.raises(RequestWithdrawn):
            await task
    elif mode == "end_turn":
        assert (await task).kept == "明天见。"
    else:
        assert await task is None
    assert checked == [True]
