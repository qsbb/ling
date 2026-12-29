"""Exercise per-target limits at the HTTP boundary. No model service or network."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from ling.models.call_evidence import collect_calls
from ling.models.quota import estimate_tokens_for
from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter
from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig, ProviderModel
from ling.ports.model import (
    ChatMessageIn,
    ImagePart,
    ModelError,
    ModelTarget,
    ProviderKind,
    ProviderToolReplay,
    ToolCall,
    ToolDefinition,
    VideoPart,
)

ROLE = "dialogue.fast"
CURRENT = ChatMessageIn("user", "当前问题")
SYSTEM = ChatMessageIn("system", "角色设定与当前受众边界")


@pytest.fixture
def sent(monkeypatch):
    bodies = []

    async def handle(request: httpx.Request):
        body = json.loads(request.content)
        bodies.append(body)
        if body["model"] == "stream-size" and len(bodies) <= ModelRouter.BREAKER_THRESHOLD:
            error = {"code": "context_length_exceeded", "message": "synthetic echoed text"}
            event = {"type": "error", "error": error}
            if request.url.path.endswith("/responses"):
                event = {"type": "response.failed", "response": {"error": error}}
            if request.url.path.endswith("/messages"):
                event = {"type": "error", "error": {"type": "request_too_large", "message": error["message"]}}
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, text=f"data: {json.dumps(event)}\n\n",
            )
        if body["model"] in {"context", "payload", "other"} and len(bodies) <= ModelRouter.BREAKER_THRESHOLD:
            return httpx.Response(
                413 if body["model"] == "payload" else 400,
                json={"error": {"code": "context_length_exceeded" if body["model"] == "context" else "invalid"}},
            )
        if body["model"] == "fail":
            return httpx.Response(503)
        rejected = {"retry": "tool_choice", "retry-parallel": "parallel_tool_calls"}.get(body["model"])
        if rejected and rejected in body:
            return httpx.Response(400, json={
                "error": {"param": rejected, "code": "unsupported_parameter"},
            })
        if request.url.path.endswith("/responses"):
            events = [
                {"type": "response.output_text.delta", "delta": "ok"},
                {"type": "response.completed", "response": {}},
            ]
        elif request.url.path.endswith("/messages"):
            events = [
                {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "ok"}},
                {"type": "message_stop"},
            ]
        else:
            events = [{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"},
            content="".join(f"data: {json.dumps(e)}\n\n" for e in events).encode(),
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(handle), **kwargs),
    )
    return bodies


def _config(*models, kind="openai_compatible", cap=None, selected=None, backup=None):
    provider = ProviderConfig(
        "p", kind, base_url="https://mock.example.com/v1",
        models=models, max_output_tokens=cap,
    )
    return EffectiveConfig(
        revision=7, providers={"p": provider},
        profiles={ROLE: ProfileBinding(
            ROLE, "p", selected or models[0].model_id, "p" if backup else None, backup,
        )},
    )


def _router(quota=None):
    return ModelRouter(ProviderRegistry(lambda _: "synthetic"), quota=quota)


async def _run(router, config, messages=None, **kwargs):
    stream = router.stream(
        config, profile=ROLE, messages=messages or [SYSTEM, CURRENT], **kwargs,
    )
    assert "".join([chunk.delta async for chunk, _ in stream]) == "ok"


@pytest.mark.parametrize(("kind", "key", "default"), [
    ("openai_compatible", "max_tokens", None),
    ("chat_responses", "max_output_tokens", None),
    ("anthropic", "max_tokens", 4096),
])
async def test_protocol_caps_inheritance_and_unlisted_model(sent, kind, key, default):
    router = _router()
    models = (
        ProviderModel("fixed", max_output_tokens=128), ProviderModel("inherited"),
        ProviderModel("larger", max_output_tokens=768),
    )
    for cap in (128, 512, -1):
        for selected in ("fixed", "inherited", "larger", "unlisted"):
            await _run(router, _config(*models, selected=selected, kind=kind, cap=cap))
    assert [body.get(key) for body in sent] == [
        128, 128, 128, 128,
        128, 512, 512, 512,
        128, default, 768, default,
    ]
    if default is None:
        assert key not in sent[-1]
    else:
        # A configured large context must not increase the adapter's default output.
        await _run(router, _config(ProviderModel("wide", context_window_tokens=64000), kind=kind))
        assert sent[-1][key] == default


async def test_same_model_id_on_another_provider_uses_its_own_limits(sent):
    config = _config(ProviderModel("same", max_output_tokens=15))
    second = replace(
        config.providers["p"], provider_id="second",
        models=(ProviderModel("same", max_output_tokens=88),),
    )
    config = replace(config, providers={"p": config.providers["p"], "second": second})
    router = _router()
    await _run(router, config)
    await _run(router, replace(config, profiles={ROLE: ProfileBinding(ROLE, "second", "same")}))
    assert [b["max_tokens"] for b in sent] == [15, 88]


@pytest.mark.parametrize("smaller_first", [False, True])
async def test_each_candidate_packs_original_history_and_uses_its_own_cap(sent, smaller_first):
    windows = (128, 4096) if smaller_first else (4096, 128)
    cfg = _config(
        ProviderModel("fail", context_window_tokens=windows[0], max_output_tokens=24),
        ProviderModel("backup", context_window_tokens=windows[1], max_output_tokens=47),
        backup="backup",
    )
    old = [ChatMessageIn("user", "久" * 240), ChatMessageIn("assistant", "旧答")]
    recent = [ChatMessageIn("user", "近"), ChatMessageIn("assistant", "近答")]
    messages = [SYSTEM, *old, *recent, CURRENT]
    refreshed = replace(SYSTEM, content="已复核的受众边界")

    async def before_fallback():
        messages[0] = refreshed

    quota = AsyncMock()
    with collect_calls("dialogue") as calls:
        await _run(_router(quota), cfg, messages, before_fallback=before_fallback)
    assert [b["max_tokens"] for b in sent] == [24, 47]
    assert messages == [refreshed, *old, *recent, CURRENT]
    attempts = calls.rows[0][1]["attempts"]
    for i, (body, window) in enumerate(zip(sent, windows, strict=True)):
        kept = [SYSTEM if not i else refreshed, *(old if window == 4096 else []), *recent, CURRENT]
        assert body["messages"] == [{"role": m.role, "content": m.content} for m in kept]
        assert attempts[i]["estimated_input_tokens"] + body["max_tokens"] <= window
        assert attempts[i]["dropped_history_messages"] == (2 if window == 128 else 0)
    # Only the successful request counts. Without usage, cache hits remain unknown.
    quota.record.assert_awaited_once_with(
        "p", estimate_tokens_for(kept, "ok"), estimated=True, profile=ROLE,
        prompt_tokens=0, cached_tokens=None,
    )


async def test_reserve_before_adding_history_then_reduce_output_for_necessary_input(sent):
    cfg = _config(ProviderModel("a", context_window_tokens=128, max_output_tokens=64))
    old = [ChatMessageIn("user", "旧" * 70), ChatMessageIn("assistant", "答")]
    # History fits on its own but not with the requested output reservation.
    await _run(_router(), cfg, [*old, CURRENT])
    assert sent[-1]["messages"] == [{"role": "user", "content": CURRENT.content}]
    assert sent[-1]["max_tokens"] == 64
    current = ChatMessageIn("user", "必" * 96)
    await _run(_router(), cfg, [current])
    assert sent[-1]["messages"][0]["content"] == current.content
    assert 0 < sent[-1]["max_tokens"] <= 128 - 96
    # An inherited provider ceiling larger than the whole window is not a request
    # to remove every previous turn.
    automatic = _config(ProviderModel("a", context_window_tokens=128), cap=200000)
    await _run(_router(), automatic, [*old, CURRENT])
    assert len(sent[-1]["messages"]) == 3
    assert 0 < sent[-1]["max_tokens"] <= 128 - 70


async def test_local_overflow_does_not_call_provider_or_trip_breaker(sent):
    cfg = _config(
        ProviderModel("small", context_window_tokens=32), ProviderModel("wide"), backup="wide",
    )
    messages = [replace(SYSTEM, content="私密标记" * 32), CURRENT]
    router = _router()
    with collect_calls("dialogue") as calls, pytest.raises(ModelError, match="上下文窗口不足") as error:
        await _run(router, cfg, messages, allow_fallback=False)
    assert not error.value.retriable
    assert not sent and not calls.rows[0][1]["attempts"][0]["called"]
    assert "私密标记" not in str(calls.rows) + str(error.value)
    assert router.health_snapshot()["p/small"]["consecutive_failures"] == 0
    await _run(router, cfg, messages)
    assert [b["model"] for b in sent] == ["wide"]
    assert sent[0]["messages"][0]["content"] == messages[0].content


async def test_follow_up_cannot_replace_the_question_with_its_instruction(sent):
    from ling.kernel.turn import TurnCoordinator

    question = ChatMessageIn("user", "请回答这个问题" + "题" * 100)
    instruction = "请现在直接回答前一条消息，只输出要发给对方的回复。"
    coordinator = SimpleNamespace(_unified_actions=False, _router=_router())

    async def follow_up(window):
        return await TurnCoordinator._stream_follow_up(
            coordinator, messages=[SYSTEM, question], instruction=instruction,
            config=_config(ProviderModel("a", context_window_tokens=window, max_output_tokens=30)),
            profile=ROLE, turn_id="follow-up", token=SimpleNamespace(stopped=False),
            queue=asyncio.Queue(), held_by_me=False,
        )

    assert await follow_up(900) == "ok"
    assert [m["content"] for m in sent[0]["messages"]] == [
        SYSTEM.content, question.content, instruction,
    ]
    assert await follow_up(128) == ""
    assert len(sent) == 1


async def test_quote_question_and_old_multi_message_turns_are_indivisible(sent):
    cfg = _config(ProviderModel("a", context_window_tokens=128, max_output_tokens=32))
    old = [
        ChatMessageIn("user", "旧" * 160), ChatMessageIn("user", "追问"),
        ChatMessageIn("assistant", "答"),
    ]
    quote = ChatMessageIn("user", "当前消息引用了对方之前的发言")
    await _run(_router(), cfg, [SYSTEM, *old, quote, CURRENT])
    assert [m["content"] for m in sent[0]["messages"]] == [
        SYSTEM.content, quote.content, CURRENT.content,
    ]
    oversized_quote = replace(quote, content="引" * 160)
    with pytest.raises(ModelError, match="上下文窗口不足"):
        await _run(_router(), cfg, [SYSTEM, *old, oversized_quote, CURRENT])
    assert len(sent) == 1


async def test_consecutive_unanswered_history_cannot_displace_current_question(sent):
    from ling.kernel.context import CompiledMessage

    def history(text):
        return CompiledMessage(role="user", content=text, key="history", lane="history").as_model_input()

    old = [history("旧" * 160), history("后来改过时间")]
    quote = ChatMessageIn("user", "引用原计划")
    cfg = _config(ProviderModel("a", context_window_tokens=128, max_output_tokens=32))
    await _run(_router(), cfg, [SYSTEM, *old, quote, CURRENT])
    assert [m["content"] for m in sent[0]["messages"]] == [
        SYSTEM.content, old[-1].content, quote.content, CURRENT.content,
    ]
    assert not any("history_turn" in m for m in sent[0]["messages"])
    same = [replace(m, history_turn="earlier") for m in old]
    await _run(_router(), cfg, [SYSTEM, *same, quote, CURRENT])
    assert [m["content"] for m in sent[1]["messages"]] == [SYSTEM.content, quote.content, CURRENT.content]


def _contribution(lane, text):
    from ling.contracts.v1 import ContextContribution, Origin, Visibility

    return ContextContribution(
        lane=lane, text=text, origin=Origin.user_statement,
        visibility=Visibility.subject_private, token_budget=512,
    )


@pytest.mark.parametrize("mixed", [True, False])
async def test_coalesced_optional_sections_are_trimmed_per_target_only(sent, mixed):
    from ling.kernel.context import coalesce_system_contributions

    required = [_contribution("constraints", "仅允许当前用户阅读")]
    if mixed:
        required += [
            _contribution("short_memory", "不可丢\n## 记忆线索\n这里仍是受保护的正文"),
            _contribution("capabilities", "仅允许读取，禁止转发"),
        ]
    optional = _contribution("evidence", "可选线索。" * 72)
    full, _ = coalesce_system_contributions([*required, optional])
    necessary, _ = coalesce_system_contributions(required)
    messages = [m.as_model_input() for m in full] + [CURRENT]
    cfg = _config(
        ProviderModel("fail", context_window_tokens=240, max_output_tokens=39),
        ProviderModel("wide", context_window_tokens=900, max_output_tokens=57), backup="wide",
    )
    with collect_calls("dialogue") as calls:
        await _run(_router(), cfg, messages)
    assert [b["max_tokens"] for b in sent] == [39, 57]
    for body, expected in zip(sent, (necessary, full), strict=True):
        assert body["messages"] == [
            {"role": m.role, "content": m.content} for m in [*expected, CURRENT]
        ]
    steps = calls.rows[0][1]["attempts"]
    assert [s["dropped_system_sections"] for s in steps] == [1, 0]
    assert [s["evidence_included"] for s in steps] == [False, True]
    assert [bool(s.get("response_received")) for s in steps] == [False, True]
    assert steps[0]["dropped_lanes"] == ["evidence"]
    assert [s["dropped_history_messages"] for s in steps] == [0, 0]
    assert optional.text not in str(calls.rows)

    # Same rendered bytes alone are no authority to discard a section. Nor is
    # an old layout valid after e.g. a redaction that preserves string length.
    for changed in (ChatMessageIn("system", messages[1].content),
                    replace(messages[1], content="界" * len(messages[1].content))):
        with pytest.raises(ModelError, match="上下文窗口不足"):
            await _run(_router(), cfg, [messages[0], changed, CURRENT], allow_fallback=False)
    assert len(sent) == 2


async def test_compiler_priority_is_independent_of_section_order(sent):
    from ling.kernel.context import coalesce_system_contributions

    # Evidence is rendered before knowledge, but has higher retention priority.
    required = _contribution("short_memory", "当前话题")
    evidence = _contribution("evidence", "线索" * 60)
    knowledge = _contribution("knowledge", "资料" * 60)
    full, _ = coalesce_system_contributions([required, evidence, knowledge])
    messages = [full[0].as_model_input(), CURRENT]
    for window, retained in ((240, [required, evidence]), (96, [required])):
        cfg = _config(ProviderModel("a", context_window_tokens=window, max_output_tokens=32))
        await _run(_router(), cfg, messages)
        expected, _ = coalesce_system_contributions(retained)
        assert sent[-1]["messages"][0] == {"role": "system", "content": expected[0].content}
        assert sent[-1]["max_tokens"] == 32


async def test_pinned_tool_continuation_preserves_batch_and_original_user_with_media(sent):
    cfg = _config(
        ProviderModel("wide"), ProviderModel("pinned", context_window_tokens=2048, max_output_tokens=39),
        backup="pinned",
    )
    target = ModelTarget("p", "pinned", ROLE, cfg.revision, fallback_used=True)
    call = ChatMessageIn("assistant", "", tool_calls=(
        ToolCall("one", "lookup", "{}"), ToolCall("two", "lookup", "{}"),
    ))
    output = [
        ChatMessageIn("tool", "结果乙", provider_call_id="two"),
        ChatMessageIn("tool", "结果甲", provider_call_id="one"),
    ]
    media = ChatMessageIn("user", "附件", images=(ImagePart.from_bytes(b"image"),))
    old = [ChatMessageIn("user", "旧" * 4000), ChatMessageIn("assistant", "过期")]
    tools = (ToolDefinition("lookup", parameters={"properties": {}}),)
    messages = [SYSTEM, *old, CURRENT, call, *output, media]
    await _run(_router(), cfg, messages, tools=tools, pinned_target=target)
    body, = sent
    assert (body["model"], body["max_tokens"]) == ("pinned", 39)
    sent_messages = body["messages"]
    assert [m["role"] for m in sent_messages] == ["system", "user", "assistant", "tool", "tool", "user"]
    assert sent_messages[1]["content"] == CURRENT.content
    assert [m["id"] for m in sent_messages[2]["tool_calls"]] == ["one", "two"]
    assert [m["tool_call_id"] for m in sent_messages[3:5]] == ["two", "one"]
    assert sent_messages[5]["content"][1]["type"] == "image_url"
    for protected in (CURRENT, *output):
        oversized = list(messages)
        oversized[messages.index(protected)] = replace(protected, content="必" * 4096)
        with pytest.raises(ModelError, match="上下文窗口不足"):
            await _run(_router(), cfg, oversized, tools=tools, pinned_target=target)
    assert len(sent) == 1


@pytest.mark.parametrize("withdraw", [False, True])
async def test_single_action_retry_only_drops_unsupported_parallel_hint(sent, withdraw):
    from ling.models.router import RequestWithdrawn

    cfg = _config(ProviderModel("retry-parallel"))
    recheck = AsyncMock(side_effect=RequestWithdrawn if withdraw else None)
    call = _run(
        _router(), cfg, recheck_authorization=recheck,
        tools=[ToolDefinition("lookup")], tool_choice="auto", parallel_tool_calls=False,
    )
    if withdraw:
        with pytest.raises(RequestWithdrawn):
            await call
        assert len(sent) == 1
    else:
        await call
        first, retry = sent
        assert "parallel_tool_calls" not in retry
        assert first == {**retry, "parallel_tool_calls": False}
        assert retry["tool_choice"] == "auto" and retry["tools"]
    recheck.assert_awaited_once()


async def test_tool_option_retry_keeps_budget_and_trailing_original_attachment(sent):
    cfg = _config(ProviderModel("retry", context_window_tokens=1536, max_output_tokens=128))
    attachment = ChatMessageIn("user", "附件", images=(ImagePart.from_bytes(b"image"),))
    options = {"tools": (ToolDefinition("lookup"),), "tool_choice": "auto"}
    old = [ChatMessageIn("user", "前" * 2000), ChatMessageIn("assistant", "答")]
    await _run(_router(), cfg, [*old, CURRENT, attachment], **options)
    first, retry = sent
    assert first == {**retry, "tool_choice": "auto"} and "tool_choice" not in retry
    assert retry["max_tokens"] == 128
    assert [m["content"] for m in retry["messages"][:1]] == [CURRENT.content]
    assert retry["messages"][1]["content"][1]["type"] == "image_url"
    with pytest.raises(ModelError, match="上下文窗口不足"):
        await _run(_router(), cfg, [replace(CURRENT, content="必" * 2000), attachment], **options)
    assert len(sent) == 2


@pytest.mark.parametrize("kind", ["openai_compatible", "chat_responses", "anthropic"])
@pytest.mark.parametrize("model", ["context", "payload", "stream-size", "other"])
async def test_size_errors_are_local_to_one_request(sent, kind, model):
    router = _router()
    cfg = _config(ProviderModel(model), kind=kind)
    for _ in range(router.BREAKER_THRESHOLD):
        with pytest.raises(ModelError) as exc:
            await _run(router, cfg, [ChatMessageIn("user", "长请求" * 100)])
        if model != "other":
            assert exc.value.diagnostic_code == "context_window_exceeded"
            assert "synthetic echoed text" not in str(exc.value)
    if model == "other":
        with pytest.raises(ModelError):
            await _run(router, cfg)
        assert len(sent) == router.BREAKER_THRESHOLD
    else:
        await _run(router, cfg)
        assert len(sent) == router.BREAKER_THRESHOLD + 1


@pytest.mark.parametrize("kind", ["openai_compatible", "chat_responses", "anthropic"])
async def test_large_attachment_retains_media_diagnosis_and_text_still_works(sent, kind):
    router = _router()
    cfg = _config(ProviderModel("payload"), kind=kind)
    image = ChatMessageIn("user", "看一下", images=(ImagePart.from_bytes(b"synthetic media"),))
    for _ in range(router.BREAKER_THRESHOLD):
        with pytest.raises(ModelError, match="媒体.*大小") as exc:
            await _run(router, cfg, [image])
        assert exc.value.http_status == 413 and not exc.value.retriable
    await _run(router, cfg)
    assert len(sent) == router.BREAKER_THRESHOLD + 1


@pytest.mark.parametrize("kind", [ProviderKind.chat_responses, ProviderKind.anthropic])
def test_replay_estimate_counts_accepted_arguments_once(kind):
    from ling.models.request_limits import _message_tokens

    def cost(placeholder, accepted, reasoning):
        item = (
            {"type": "function_call", "call_id": "one", "arguments": placeholder}
            if kind == ProviderKind.chat_responses else {"type": "tool_use", "id": "one", "input": placeholder}
        )
        replay = ProviderToolReplay(kind, "p", "chat", ({"type": "reasoning", "id": reasoning}, item))
        call = ToolCall("one", "lookup", json.dumps({"value": accepted}), provider_replay=replay)
        return _message_tokens(ChatMessageIn("assistant", "", tool_calls=(call,)))

    long = "same" * 100
    assert cost("", long, "") == cost(long, long, "") > cost("", "", "")
    assert cost("", long, long) > cost("", long, "")


async def test_responses_opaque_tool_replay_counts_but_does_not_enter_evidence(sent):
    cfg = _config(ProviderModel("tiny", context_window_tokens=256), kind="chat_responses")
    replay = ProviderToolReplay(
        ProviderKind.chat_responses, "p", "tiny",
        ({"type": "reasoning", "encrypted_content": "private-replay" * 128},),
    )
    call = ToolCall("one", "lookup", "{}", provider_replay=replay)
    messages = [CURRENT, ChatMessageIn("assistant", "", tool_calls=(call,)),
                ChatMessageIn("tool", "ok", provider_call_id="one")]
    with collect_calls("dialogue") as calls, pytest.raises(ModelError, match="上下文窗口不足"):
        await _run(_router(), cfg, messages)
    assert not sent and "private-replay" not in str(calls.rows)
    messages[1] = replace(messages[1], tool_calls=(replace(call, provider_replay=None),))
    await _run(_router(), cfg, messages)
    assert [item.get("call_id") for item in sent[0]["input"]] == [None, "one", "one"]


@pytest.mark.parametrize("extra", ["image", "video", "tools", "arguments"])
async def test_nontext_input_is_charged_even_when_the_message_text_fits(sent, extra):
    cfg = _config(ProviderModel("tiny", context_window_tokens=256))
    messages = [SYSTEM, CURRENT]
    tools = ()
    if extra == "image":
        messages.append(ChatMessageIn("user", "", images=(ImagePart.from_bytes(b"img"),)))
    elif extra == "video":
        messages.append(ChatMessageIn("user", "", videos=(VideoPart.from_bytes(b"vid"),)))
    elif extra == "tools":
        tools = (ToolDefinition("lookup", parameters={"description": "例" * 512}),)
    else:
        messages += [
            ChatMessageIn("assistant", "", tool_calls=(ToolCall("id", "lookup", "例" * 512),)),
            ChatMessageIn("tool", "ok", provider_call_id="id"),
        ]
    await _run(_router(), cfg)
    assert len(sent) == 1
    with pytest.raises(ModelError, match="上下文窗口不足"):
        await _run(_router(), cfg, messages, tools=tools)
    assert len(sent) == 1


async def test_probe_uses_smallest_applicable_limit_and_reports_local_failure(sent):
    cfg = _config(
        ProviderModel("capped", max_output_tokens=31),
        ProviderModel("large", max_output_tokens=800),
        ProviderModel("small", context_window_tokens=80),
        ProviderModel("impossible", context_window_tokens=2),
    )
    router = _router()
    for model in ("capped", "large", "small"):
        assert (await router.probe_model(cfg, "p", model)).ok
    result = await router.probe_model(cfg, "p", "impossible")
    assert not result.ok and result.inconclusive and "上下文窗口不足" in result.detail
    assert len(sent) == 3
    assert [b["max_tokens"] for b in sent[:2]] == [31, router.MODEL_PROBE_MAX_TOKENS]
    assert 0 < sent[2]["max_tokens"] < 80


async def test_context_rejection_is_diagnosed_locally_for_generation_and_probe(sent, caplog):
    caplog.set_level("INFO", logger="ling.diagnostics")
    cfg = _config(ProviderModel("short", context_window_tokens=2))
    router = _router()
    with pytest.raises(ModelError, match="上下文窗口不足"):
        await _run(router, cfg)
    assert (await router.probe_model(cfg, "p", "short")).inconclusive
    assert not sent
    rows = [r.diagnostic for r in caplog.records if getattr(r, "event_name", "") == "diagnostic"]
    assert [r["action"] for r in rows] == ["candidate", "probe"]
    for row in rows:
        assert row["called"] is False and row["stage"] == "context"
        assert row["code"] == "context_window_exceeded"
        assert "供应商管理" in row["advice"]
    assert CURRENT.content not in caplog.text
    assert "上下文窗口不足 · 未发起请求" in caplog.text


@pytest.mark.parametrize("boundary", ["quota", "fallback", "retry"])
@pytest.mark.parametrize("withdraw", [False, True])
async def test_authorization_after_wait_or_retry(sent, boundary, withdraw):
    from ling.models.router import RequestWithdrawn

    first = {"quota": "first", "fallback": "fail", "retry": "retry"}[boundary]
    cfg = _config(ProviderModel(first), ProviderModel("backup"), backup="backup")
    quota = SimpleNamespace(used=AsyncMock(return_value=1), record=AsyncMock())
    if boundary == "quota":
        cfg = replace(cfg, providers={"p": replace(cfg.providers["p"], daily_token_limit=1000)})
    observations = []

    async def check():
        observations.append((len(sent), quota.used.await_count))
        if withdraw:
            raise RequestWithdrawn

    call = _run(
        _router(quota), cfg, recheck_authorization=check,
        tools=[ToolDefinition("lookup")], tool_choice="auto",
    )
    if withdraw:
        with pytest.raises(RequestWithdrawn):
            await call
        quota.record.assert_not_awaited()
    else:
        await call
        quota.record.assert_awaited_once()
    expected = [] if boundary == "quota" else [first]
    assert observations == [(len(expected), int(boundary == "quota"))]
    if not withdraw:
        expected.append("backup" if boundary == "fallback" else first)
    assert [body["model"] for body in sent] == expected
