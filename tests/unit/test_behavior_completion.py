"""An authorized retry still needs the same evidence as the primary response."""

from types import SimpleNamespace

import pytest

from ling.kernel import behavior
from ling.kernel.behavior import request_behavior
from ling.models.router import ModelRouter, StreamOutcome
from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig
from ling.ports.model import ModelChunk, ModelChunkKind, ModelError, ModelErrorKind

STOP = ModelChunk(done=True, finish_reason="stop")
TEXT = ModelChunk(delta='{"action":"stop"}')


@pytest.mark.parametrize(("seconds", "elapsed", "budget", "accept"), [
    (None, 59.9, None, True),
    (None, 60.0, None, False),
    (7, 7.5, None, False),
    (90, 61, None, False),
    (90, 59, None, True),
    (90, 8, 5, False),
])
async def test_model_timeout_and_explicit_action_deadlines(monkeypatch, seconds, elapsed, budget, accept):
    config = EffectiveConfig(
        revision=1,
        providers={"chosen": ProviderConfig("chosen", "openai_compatible", **(
            {"timeout_seconds": seconds} if seconds is not None else {}
        ))},
        profiles={"life.action": ProfileBinding("life.action", "chosen", "test")},
    )
    now = 0
    monkeypatch.setattr(behavior, "time", SimpleNamespace(monotonic=lambda: now))

    monkeypatch.setattr("ling.models.router.time", SimpleNamespace(monotonic=lambda: now))

    async def stream(request):
        nonlocal now
        now += elapsed
        yield TEXT
        yield STOP

    router = ModelRouter(SimpleNamespace(provider_for=lambda *_: SimpleNamespace(stream=stream)))
    failures = []
    result = await request_behavior(
        router, config, prompt="选一步", observation={}, require_stop=True, on_failure=failures.append,
        **({"timeout": budget} if budget is not None else {}),
    )
    assert result == ({"action": "stop"} if accept else {})
    assert failures == ([] if accept else ["timeout"])


async def _ask(events, *, allow_fallback=False):
    policies = []

    async def stream(config, **kwargs):
        policies.append(kwargs["allow_fallback"])
        for event in events:
            yield event

    result = await request_behavior(
        SimpleNamespace(stream=stream), EffectiveConfig(revision=1), prompt="只选一步", observation={},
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
        SimpleNamespace(stream=stream), EffectiveConfig(revision=1), prompt="只选一步", observation={}, require_stop=True,
    ) == {}


@pytest.mark.parametrize("suffix", ["", "\n", "  \n  "])
async def test_complete_json_is_not_rejected_due_to_its_character_count(suffix):
    body = "一" * 8200
    chunks = [ModelChunk(delta='{"draft":"' + body[:4300]), ModelChunk(delta=body[4300:] + '"}' + suffix)]
    answer = await _ask([(chunk, StreamOutcome()) for chunk in [*chunks, STOP]])
    assert answer == {"draft": body}
    assert not await _ask([(chunk, StreamOutcome()) for chunk in [*chunks, ModelChunk(done=True, finish_reason="length")]])
