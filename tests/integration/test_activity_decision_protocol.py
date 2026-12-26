"""Activity choices through the real router, HTTP adapter and persisted checkpoint."""

import asyncio
import json
from datetime import UTC, datetime
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, IntentRow
from ling.kernel import behavior, independent_activity
from ling.models.openai_compatible import OpenAICompatibleProvider
from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter
from tests.integration.test_activity_continuity import new_activity
from tests.integration.test_chain_fallback_boundaries import _router, _routes


@pytest.mark.parametrize("native", [False, True], ids=["text", "with_tools"])
async def test_ordinary_decision_allows_the_full_default_minute(logged_in, monkeypatch, native):
    _routes(monkeypatch, "life.action", tools=native)
    limits = []

    def observe(seconds):
        limits.append(seconds)
        return asyncio.timeout(seconds)

    for module in (behavior, independent_activity):
        monkeypatch.setattr(module, "asyncio", SimpleNamespace(timeout=observe))
    requests = []
    await independent_activity._decision(
        logged_in.settings, _router(requests, {"action": "stop"}), "选一步",
        {"工具": ["search"], "上一步真实结果": None}, profile="life.action",
    )
    assert requests and bool(requests[0].tools) is native
    assert limits == [requests[0].timeout_seconds] == [60]


def _stream(case: str) -> httpx.Response:
    text = {
        "invalid": '{"action":',
        "duplicate": '{"action":"finish","action":"stop"}',
        "extra": '{"action":"stop"}{}',
        "nonfinite": '{"action":"stop","value":NaN}',
    }.get(case, '{"action":"stop"}')
    frames = [{"choices": [{"delta": {"content": part}}]} for part in (text[:4], text[4:])]
    terminal = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
    if case == "error":
        frames.append({"error": {"message": "interrupted"}})
    elif case in {"length", "backup_length", "end_turn"}:
        reason = "end_turn" if case == "end_turn" else "length"
        frames.append({"choices": [{"delta": {}, "finish_reason": reason}]})
    elif case != "no_end":
        frames.append(terminal)
        if case == "twice":
            frames.append(terminal)
        if case == "late":
            frames.append({"choices": [{"delta": {"content": " "}}]})
    body = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
    if case == "malformed":
        body = body.replace("\n\n", "\n\ndata: {damaged\n\n", 1)
    if case == "after_end":
        body += "data: {damaged\n\n"
    return httpx.Response(200, text=body + "data: [DONE]\n\n")


@pytest.mark.parametrize("native", [False, True], ids=["text", "with_tools"])
@pytest.mark.parametrize("case", [
    "stop", "end_turn", "length", "no_end", "invalid", "duplicate", "extra",
    "nonfinite", "malformed", "after_end", "twice", "late", "error", "backup", "backup_length",
])
async def test_activity_choice_requires_confirmed_stop(logged_in, monkeypatch, native, case):
    activity_id = await new_activity(logged_in)
    _routes(monkeypatch, "life.action", tools=native)
    requests = []
    backup = case in {"backup", "backup_length"}

    def reply(request: httpx.Request):
        body = json.loads(request.content)
        requests.append((str(request.url), body["model"], bool(body.get("tools"))))
        if backup and body["model"] == "first":
            return httpx.Response(503)
        return _stream(case)

    class Registry(ProviderRegistry):
        def get(self, cfg):
            return OpenAICompatibleProvider(
                provider_id="p", api_key="fixture", base_url="https://fixture.invalid",
            )

    with monkeypatch.context() as patch:
        client = partial(httpx.AsyncClient, transport=httpx.MockTransport(reply))
        patch.setattr(httpx, "AsyncClient", client)
        await independent_activity.step(
            logged_in.settings, ModelRouter(Registry(lambda _: None)),
            activity_id=activity_id, revision=0, clock=lambda: datetime.now(UTC),
        )

    models = ["first", "second"] if backup else ["first"]
    assert requests == [("https://fixture.invalid/chat/completions", model, native) for model in models]
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, activity_id)
        assert not row.completion_evidence
        if case in {"stop", "end_turn", "backup"}:
            assert (row.state, row.checkpoint["outcome"]) == ("cancelled", "stopped")
        else:
            assert (row.state, row.checkpoint["outcome"]) == ("paused", "decision_unavailable")
            assert row.checkpoint["goal"] == "明天继续查资料"


@pytest.mark.parametrize("native", [False, True], ids=["text", "with_tools"])
@pytest.mark.parametrize("material", [
    {"自己的作品": ["私人手稿.md"]},
    {"工具": ["search", "write"]},
    {"工具": ["search", "reach_out"]},
    {"工具": ["search", "public_search"]},
    {"工具": ["search", "start_live"]},
    {"本次可回想": ["当天的日记"]},
    {"自己的模拟身体": {"mode": "awake"}},
    {"最近仍在意、可以改口的几件事（不是事实）": ["没说出口的心愿"]},
    {"手上未完": [{"恢复点": "私人原稿"}]},
    {"眼前": {"上次实际操作": "刚刚写入的内容"}},
])
async def test_private_material_never_reaches_the_backup(logged_in, monkeypatch, native, material):
    _routes(monkeypatch, "life.action", tools=native)
    requests = []
    result = await independent_activity._decision(
        logged_in.settings, _router(requests, {"action": "stop"}), "选一步",
        {"工具": ["search"], "上一步真实结果": None, **material}, profile="life.action",
    )
    assert [r.model_id for r in requests] == ["first"]
    assert bool(requests[0].tools) == native
    assert material.items() <= json.loads(requests[0].messages[-1].content).items()
    assert result == {}


@pytest.mark.parametrize("native", [False, True], ids=["text", "with_tools"])
async def test_restricted_choice_rechecks_before_request_and_does_not_retry(
    logged_in, monkeypatch, native,
):
    _routes(monkeypatch, "life.action", tools=native)
    requests = []
    check = AsyncMock()
    result = await independent_activity._decision(
        logged_in.settings, _router(requests, {"action": "stop"}), "选一步",
        {"工具": ["search"], "上一步真实结果": None}, profile="life.action",
        recheck_authorization=check,
    )
    check.assert_awaited()
    assert [r.model_id for r in requests] == ["first"]
    assert result == {}


@pytest.mark.parametrize("native", [False, True], ids=["text", "with_tools"])
async def test_a_subject_bound_first_goal_cannot_be_replayed_even_without_a_window(
    logged_in, monkeypatch, native,
):
    activity_id = await new_activity(logged_in)
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, activity_id)
        intent = await db.get_one(IntentRow, row.intent_id)
        intent.subject_id = logged_in.subject_id
        assert not intent.window_id
    _routes(monkeypatch, "life.action", tools=native)
    requests = []
    await independent_activity.step(
        logged_in.settings, _router(requests, {"action": "stop"}),
        activity_id=activity_id, revision=0, clock=lambda: datetime.now(UTC),
    )
    assert [r.model_id for r in requests] == ["first"]
    assert bool(requests[0].tools) == native
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, activity_id)
        assert (row.state, row.checkpoint["outcome"]) == ("paused", "decision_unavailable")
