"""Exercise the actual stream consumer, including explicit failure and no-change outcomes."""

from __future__ import annotations

import logging

import pytest

from ling.kernel.reflection import ReflectionFailure, request_reflection
from ling.models.registry import bootstrap_config
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk

PRIVATE = "回查限定的私有短语"


@pytest.mark.parametrize(("case", "error"), [
    ("empty_object", None),
    ("invalid", "invalid"),
    ("tool", "invalid"),
    ("extra_chunk", "invalid"),
    ("partial", "invalid"),
    ("fallback", "invalid"),
    ("transport", "transport"),
    ("timeout", "timeout"),
])
async def test_private_calls_are_bounded_and_classified(case, error, caplog):
    caplog.set_level(logging.INFO)
    calls = []

    class Model:
        async def stream(self, config, *, profile, messages, **kwargs):
            calls.append((profile, messages, kwargs))
            if case == "transport":
                raise RuntimeError(PRIVATE)
            if case == "timeout":
                raise TimeoutError(PRIVATE)
            if case == "tool":
                yield ModelChunk(tool_arguments_delta=PRIVATE), StreamOutcome()
            yield ModelChunk(
                delta=PRIVATE if case == "invalid" else "{}",
                done=True, finish_reason="length" if case == "partial" else "stop",
            ), StreamOutcome(fallback_used=case == "fallback")
            if case == "extra_chunk":
                yield ModelChunk(delta=PRIVATE), StreamOutcome()

    async def ask():
        return await request_reflection(
            Model(), bootstrap_config(test_mode=True), prompt="只留结论", observation={"原话": PRIVATE},
        )

    if error:
        with pytest.raises(ReflectionFailure) as exc:
            await ask()
        assert exc.value.reason == error and PRIVATE not in str(exc.value)
    else:
        assert await ask() == {}
    [(profile, messages, options)] = calls
    assert profile == "reflection" and PRIVATE in messages[-1].content
    assert options == {"allow_fallback": False}
    assert PRIVATE not in caplog.text
