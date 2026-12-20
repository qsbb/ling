"""A malformed model proposal cannot become a search, a receipt or a retry."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial

import httpx
import pytest

from ling.domains.knowledge.service import KnowledgeService
from ling.infra.db import independent_session_scope
from ling.infra.models import ActivityRow
from ling.kernel import independent_activity
from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter
from tests.integration.test_activity_continuity import new_activity
from tests.integration.test_chain_fallback_boundaries import _routes


class _Registry(ProviderRegistry):
    def get(self, cfg):
        return super().get(replace(cfg, base_url="https://fixture.invalid"))


def _frame(delta, finish=None, *, choice_index=0):
    choice = {"index": choice_index, "delta": delta, "finish_reason": finish}
    return "data: " + json.dumps({"choices": [choice]}, ensure_ascii=False) + "\r\n\r\n"


def _tool(fragment, finish=None):
    return _frame({"tool_calls": [{"index": 0, **fragment}]}, finish)


_START = _tool({"id": "op-one", "function": {"name": "activity_search", "arguments": '{"query":"星芒'}})
_TAIL = {"function": {"arguments": '潮汐"}'}}
_END = _tool({"id": "op-one", **_TAIL}, "tool_calls")
_USAGE = 'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":4,"total_tokens":7}}\n\n'


@pytest.mark.parametrize(("primary", "search"), [
    pytest.param(_START + _END, True, id="repeated-id"),
    pytest.param(
        _START + _frame({}) + _tool({"function": {"arguments": ""}}) + _tool(_TAIL, "tool_calls"),
        True, id="omitted-id-and-empty-deltas",
    ),
    pytest.param(None, True, id="unavailable-before-output"),
    pytest.param(_START + _tool({"id": "op-two", **_TAIL}, "tool_calls"), False, id="changed-id"),
    pytest.param(_START + _tool({"function": False}) + _END, False, id="bad-function"),
    pytest.param(_START + _tool({"function": {"arguments": 17}}) + _END, False, id="bad-arguments"),
    pytest.param(_START + _tool({"function": {"name": False}}) + _END, False, id="bad-name"),
    pytest.param(_START + _tool({"index": False, **_TAIL}, "tool_calls"), False, id="boolean-index"),
    pytest.param(_frame({"tool_calls": [False]}), False, id="malformed-first-frame"),
    pytest.param(
        _START + 'data: {"tool_calls":[{"index":0,"id":"op-two"}]}\n\n' + _END,
        False, id="misplaced-tool-calls",
    ),
    pytest.param(
        'data: {"usage":17,"choices":[{"delta":{"tool_calls":[{"index":0,"function":false}]}}]}\n\n',
        False, id="usage-beside-bad-call",
    ),
    pytest.param(
        _START + _frame({"tool_calls": [{"index": 0, **_TAIL}]}, "tool_calls", choice_index=1),
        False, id="different-choice",
    ),
])
async def test_only_a_consistent_call_can_run_local_search(logged_in, monkeypatch, primary, search):
    activity_id = await new_activity(logged_in)
    _routes(monkeypatch, "life.action", tools=True)
    requests, queries = [], []
    original = KnowledgeService.search

    async def trace(self, query, *args, **kwargs):
        queries.append((query, kwargs["subject_id"]))
        return await original(self, query, *args, **kwargs)

    def reply(request):
        payload = json.loads(request.content)
        model = payload["model"]
        menu = [item["function"]["name"] for item in payload["tools"]]
        requests.append((str(request.url), model, menu))
        body = primary if model == "first" else _START + _END
        if body is None:
            return httpx.Response(503)
        return httpx.Response(200, text=body + _USAGE + "data: [DONE]\n\n")

    monkeypatch.setattr(KnowledgeService, "search", trace)
    monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(reply)))
    await independent_activity.step(
        logged_in.settings, ModelRouter(_Registry(lambda _: "fixture")),
        activity_id=activity_id, revision=0, clock=lambda: datetime.now(UTC),
    )

    models = ["first", "second"] if primary is None else ["first"]
    assert [model for _, model, _ in requests] == models
    assert all(url == "https://fixture.invalid/chat/completions" and "activity_search" in menu
               for url, _, menu in requests)
    async with independent_session_scope() as reader:
        row = await reader.get_one(ActivityRow, activity_id)
        receipt = (row.attention or {}).get("receipt_ref")
        observation = row.checkpoint.get("observation")
        assert not row.completion_evidence
        assert row.checkpoint["goal"] == "明天继续查资料"
        if search:
            assert queries == [("星芒潮汐", None)]
            assert row.state == "running"
            assert (observation["tool"], observation["query"]) == ("search", "星芒潮汐")
            assert receipt == f"search:{activity_id}:0"
        else:
            assert queries == []
            assert (row.state, row.checkpoint["outcome"]) == ("paused", "decision_unavailable")
            assert observation is None and receipt is None
