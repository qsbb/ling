"""An authorized retry still needs the same evidence as the primary response."""

from types import SimpleNamespace

import pytest

from ling.kernel.behavior import request_behavior
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk, ModelChunkKind, ModelError, ModelErrorKind

STOP = ModelChunk(done=True, finish_reason="stop")
TEXT = ModelChunk(delta='{"action":"stop"}')


async def _ask(events, *, allow_fallback=False):
    policies = []

    async def stream(config, **kwargs):
        policies.append(kwargs["allow_fallback"])
        for event in events:
            yield event

    result = await request_behavior(
        SimpleNamespace(stream=stream), None, prompt="只选一步", observation={},
        require_stop=True, allow_fallback=allow_fallback,
    )
    assert policies == [allow_fallback]
    return result


@pytest.mark.parametrize("allow", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
async def test_fallback_requires_authorization_even_on_an_apparently_valid_stream(allow, fallback):
    outcome = StreamOutcome(fallback_used=fallback)
    result = await _ask([(TEXT, outcome), (STOP, outcome)], allow_fallback=allow)
    assert result == ({"action": "stop"} if allow or not fallback else {})


@pytest.mark.parametrize("tail", [
    [],
    [ModelChunk(done=True)],
    [ModelChunk(done=True, finish_reason="length")],
    [ModelChunk(finish_reason="stop"), STOP],
    [ModelChunk(provider_call_id="id"), STOP],
    [ModelChunk(kind=ModelChunkKind.tool_call), STOP],
    [ModelChunk(tool_arguments_delta="{}"), STOP],
    [STOP, STOP],
    [STOP, ModelChunk(delta=" ")],
])
async def test_authorized_backup_cannot_relax_completion(tail):
    outcome = StreamOutcome(fallback_used=True)
    assert await _ask([(chunk, outcome) for chunk in (TEXT, *tail)], allow_fallback=True) == {}


@pytest.mark.parametrize("outcome", [
    StreamOutcome(error=ModelError(ModelErrorKind.error, "fixture")),
    StreamOutcome(tool_call_proposed=True),
    StreamOutcome(fallback_used=True),
])
async def test_cannot_finish_a_partial_answer_with_an_error_tool_or_another_model(outcome):
    assert await _ask([(TEXT, StreamOutcome()), (STOP, outcome)], allow_fallback=True) == {}


async def test_empty_primary_chunk_before_authorized_retry_is_not_a_decision():
    backup = StreamOutcome(fallback_used=True)
    assert await _ask([
        (ModelChunk(), StreamOutcome()), (TEXT, backup), (STOP, backup),
    ], allow_fallback=True) == {"action": "stop"}


async def test_existing_strict_callers_do_not_need_to_opt_out_of_fallback():
    async def stream(config, **kwargs):
        assert not kwargs["allow_fallback"]
        yield TEXT, StreamOutcome(fallback_used=True)
        yield STOP, StreamOutcome(fallback_used=True)

    assert await request_behavior(
        SimpleNamespace(stream=stream), None, prompt="只选一步", observation={}, require_stop=True,
    ) == {}
