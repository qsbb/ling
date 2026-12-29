"""首帧、总时长和切换保护通过路由和三种真实 HTTP 解码器验证。"""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from ling.models import router
from ling.models.call_evidence import collect_calls
from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter
from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig, RequestPolicy
from ling.ports.model import ChatMessageIn, ModelChunk, ModelError, ModelErrorKind, ToolDefinition

MESSAGES = [ChatMessageIn("user", "看一下")]
STOP = ModelChunk(done=True, finish_reason="stop")


def config(kind="openai_compatible", *, first=60, total=120, second=None):
    backup = "backup"
    providers = {
        "p": ProviderConfig("p", kind, base_url="https://example.invalid/v1"),
        "b": second or ProviderConfig("b", kind, base_url="https://backup.invalid/v1"),
    }
    return EffectiveConfig(
        revision=1, providers=providers,
        profiles={"dialogue.fast": ProfileBinding("dialogue.fast", "p", "first", "b", backup)},
        request_policy=RequestPolicy(first_response_seconds=first, timeout_seconds=total),
    )


def test_delivery_wait_covers_the_selected_model_without_changing_recipients():
    from ling.kernel.bridge import TurnResult, describe_timeout, turn_wait_seconds

    assert turn_wait_seconds(config()) == 180
    seconds = turn_wait_seconds(config(total=330))
    assert seconds > 330
    assert str(int(seconds)) in describe_timeout(TurnResult(timed_out=True, wait_seconds=seconds))


@pytest.fixture
def clock(monkeypatch):
    state = SimpleNamespace(now=0.0, calls=[], closed=[])
    monkeypatch.setattr(router, "time", SimpleNamespace(monotonic=lambda: state.now))
    return state


def timed(clock, *plans):
    class Provider:
        kind = "openai_compatible"

        async def stream(self, request):
            steps = plans[len(clock.calls)]
            clock.calls.append(request)
            try:
                for elapsed, event in steps:
                    clock.now += elapsed
                    if isinstance(event, Exception):
                        raise event
                    yield event
            finally:
                clock.closed.append(request.model_id)

    return ModelRouter(SimpleNamespace(provider_for=lambda *_: Provider()))


async def collect(engine, cfg, **options):
    return [pair async for pair in engine.stream(cfg, profile="dialogue.fast", messages=MESSAGES, **options)]


@pytest.mark.parametrize("noise", [ModelChunk(), ModelChunk(delta="  \n")])
async def test_primary_first_deadline_keeps_only_remaining_time_and_reauthorizes(clock, noise):
    engine = timed(clock, [(30, noise), (31, ModelChunk(delta="太晚"))], [(35, ModelChunk(delta="好")), (23, STOP)])
    rechecked = []

    async def recheck():
        rechecked.append(clock.now)

    with collect_calls("test") as evidence:
        chunks = await collect(engine, config(), recheck_authorization=recheck)
    assert rechecked == [61]
    assert "".join(c.delta for c, _ in chunks) == "好"
    assert chunks[-1][1].fallback_used
    assert clock.closed == ["first", "backup"]
    first, second = evidence.rows[0][1]["attempts"]
    assert first["timeout_phase"] == "first_response" and first["result"] == "provider_timeout"
    assert second["result"] == "returned" and second["first_response_ms"] == 35000
    assert second["remaining_ms"] == 59000 and clock.now == 119


@pytest.mark.parametrize(("primary", "backup"), [
    ([(61, ModelChunk(delta="晚"))], [(30, ModelChunk(delta="进入备用")), (30, STOP)]),
    ([(5, ModelChunk(delta="原文")), (115, STOP)], None),
    ([(5, ModelChunk(provider_call_id="call")), (115, STOP)], None),
    ([(123, ModelChunk(delta="晚"))], None),
])
async def test_total_deadline_does_not_restart_or_replay_partial_results(clock, primary, backup):
    engine = timed(clock, primary, backup)
    with collect_calls("test") as evidence, pytest.raises(ModelError) as error:
        await collect(engine, config())
    assert error.value.kind == ModelErrorKind.timeout
    assert error.value.diagnostic_code == "model_total_timeout"
    assert [r.model_id for r in clock.calls] == (["first", "backup"] if backup else ["first"])
    assert evidence.rows[0][1]["attempts"][-1]["timeout_phase"] == "total"


async def test_fallback_has_its_own_shorter_first_limit_and_the_same_outer_deadline(clock):
    second = ProviderConfig("b", "openai_compatible", timeout_seconds=70, first_response_seconds=9)
    engine = timed(
        clock, [(13, ModelError(ModelErrorKind.unavailable, "离线"))], [(10, ModelChunk(delta="太晚")), (1, STOP)],
    )
    with pytest.raises(ModelError) as error:
        await collect(engine, config(second=second))
    assert error.value.diagnostic_code == "model_first_response_timeout"
    assert [(r.first_response_seconds, r.timeout_seconds) for r in clock.calls] == [(60, 120), (9, 70)]


async def test_slow_permission_check_cannot_dispatch_expired_backup(clock):
    engine = timed(clock, [(58, ModelError(ModelErrorKind.unavailable, "离线"))], [(1, STOP)])

    async def recheck():
        clock.now += 64

    with pytest.raises(ModelError) as error:
        await collect(engine, config(), recheck_authorization=recheck)
    assert error.value.diagnostic_code == "model_total_timeout"
    assert len(clock.calls) == 1


async def test_each_new_model_step_has_a_fresh_deadline(clock):
    steps = [(55, ModelChunk(delta="好")), (40, STOP)]
    engine = timed(clock, steps, steps)
    for _ in range(2):
        assert (await collect(engine, config()))[-1][1].text == "好"
        clock.now += 500  # 工具耗时或下一轮间隔
    assert clock.closed == ["first", "first"]


async def test_hung_stream_is_cancelled_closed_and_caller_stays_alive():
    closed = asyncio.Event()

    class Provider:
        kind = "openai_compatible"

        async def stream(self, request):
            try:
                await asyncio.sleep(0.4)
                yield STOP
            finally:
                closed.set()

    engine = ModelRouter(SimpleNamespace(provider_for=lambda *_: Provider()))
    with pytest.raises(ModelError) as error:
        await collect(engine, config(first=.035, total=.3), allow_fallback=False)
    assert closed.is_set() and error.value.diagnostic_code == "model_first_response_timeout"
    await asyncio.sleep(.01)


async def test_explicit_cancellation_does_not_start_a_backup():
    started, closed = asyncio.Event(), asyncio.Event()
    calls = []

    class Provider:
        kind = "openai_compatible"

        async def stream(self, request):
            calls.append(request.model_id)
            started.set()
            try:
                await asyncio.sleep(1)
                yield STOP
            finally:
                closed.set()

    engine = ModelRouter(SimpleNamespace(provider_for=lambda *_: Provider()))
    task = asyncio.create_task(collect(engine, config()))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == ["first"] and closed.is_set()


def wire(monkeypatch, clock, events):
    original = httpx.AsyncClient

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for elapsed, data in events:
                clock.now += elapsed
                yield ("data: " + json.dumps(data) + "\n\n").encode()

    def send(request):
        clock.calls.append(request)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Stream())

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: original(*a, **kw, transport=httpx.MockTransport(send)))
    return ModelRouter(ProviderRegistry(lambda _: "test"))


@pytest.mark.parametrize(("kind", "progress", "answer", "end"), [
    ("openai_compatible", {"choices": [{"delta": {"reasoning_content": "内部测试材料"}}]},
     {"choices": [{"delta": {"content": "好"}}]}, {"choices": [{"delta": {}, "finish_reason": "stop"}]}),
    ("chat_responses", {"type": "response.reasoning_summary_text.delta", "delta": "内部测试材料"},
     {"type": "response.output_text.delta", "delta": "好"}, {"type": "response.completed", "response": {}}),
    ("anthropic", {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "内部测试材料"}},
     {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "好"}}, {"type": "message_stop"}),
])
async def test_progress_stops_first_timer_without_exposing_private_text(monkeypatch, clock, kind, progress, answer, end):
    engine = wire(monkeypatch, clock, [(38, progress), (38, answer), (1, end)])
    with collect_calls("test") as evidence:
        pairs = await collect(engine, config(kind), allow_fallback=False)
    assert "".join(c.delta for c, _ in pairs) == "好"
    assert "内部测试材料" not in repr((pairs, evidence.rows))
    attempt, = evidence.rows[0][1]["attempts"]
    assert attempt["first_response_ms"] == 38000
    assert pairs[-1][1].ttft_ms == 76000


@pytest.mark.parametrize("noise", [
    {"choices": [{"delta": {"role": "assistant"}}]},
    {"choices": [{"delta": {"reasoning_content": " "}}]},
    {"usage": {"prompt_tokens": 2}},
    {"choices": []},
])
async def test_http_heartbeats_do_not_buy_more_time(monkeypatch, clock, noise):
    answer = {"choices": [{"delta": {"content": "太晚"}}]}
    engine = wire(monkeypatch, clock, [(31, noise), (31, answer)])
    with pytest.raises(ModelError) as error:
        await collect(engine, config(), allow_fallback=False)
    assert error.value.diagnostic_code == "model_first_response_timeout"


@pytest.mark.parametrize(("kind", "proposal"), [
    ("chat_responses", {"type": "response.output_item.added", "output_index": 0,
                        "item": {"type": "function_call", "call_id": "c", "name": "read"}}),
    ("anthropic", {"type": "content_block_start", "index": 0,
                   "content_block": {"type": "tool_use", "name": "read", "id": "c", "input": {}}}),
])
async def test_partial_tool_before_completion_prevents_replay(monkeypatch, clock, kind, proposal):
    failure = {"type": "error", "error": {"type": "server_error", "message": "无法继续"}}
    engine = wire(monkeypatch, clock, [(44, proposal), (47, failure)])
    with collect_calls("test") as evidence, pytest.raises(ModelError):
        await collect(engine, config(kind), tools=(ToolDefinition("read"),))
    assert len(clock.calls) == 1
    assert evidence.rows[0][1]["policy"] == "tool_proposed"
    assert evidence.rows[0][1]["attempts"][0]["first_response_ms"] == 44000


async def test_same_provider_compatibility_retry_does_not_reset_first_wait(clock):
    from ling.models.tool_wire import ToolOptionRejected

    engine = timed(
        clock, [(35, ToolOptionRejected("tool_choice", 400))],
        [(26, ModelChunk(delta="晚")), (1, STOP)],
    )
    with pytest.raises(ModelError) as error:
        await collect(engine, config(), tool_choice="auto", allow_fallback=False)
    assert error.value.diagnostic_code == "model_first_response_timeout"
    assert [r.tool_choice for r in clock.calls] == ["auto", None]


async def test_terminal_frame_is_not_replayed_if_caller_finishes_an_action_later(clock):
    engine = timed(clock, [(1, ModelChunk(delta="答复")), (1, STOP)])
    chunks = []
    async for chunk, _ in engine.stream(config(), profile="dialogue.fast", messages=MESSAGES):
        chunks.append(chunk)
        if chunk.done:
            clock.now += 300
    assert [c.delta for c in chunks] == ["答复", ""]
    assert clock.closed == ["first"]


async def test_stopped_after_a_partial_reply_is_charged_once(clock):
    from unittest.mock import AsyncMock

    engine = timed(clock, [(42, ModelChunk(delta="已交付")), (81, STOP)])
    engine._quota = SimpleNamespace(record=AsyncMock())
    with pytest.raises(ModelError) as error:
        await collect(engine, config())
    assert error.value.diagnostic_code == "model_total_timeout"
    call = engine._quota.record.call_args
    assert engine._quota.record.await_count == 1 and call.args[1] > 0 and call.kwargs["estimated"]
