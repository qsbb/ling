"""用最终请求检查日程材料与所选模型的容量。"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ling.domains.agenda import timeline
from ling.domains.agenda.observation import Observation, ObservedFact, OfferedFact
from ling.models.router import StreamOutcome
from ling.ports.config import (
    EffectiveConfig,
    ProfileBinding,
    ProviderConfig,
    ProviderModel,
    RequestPolicy,
)
from ling.ports.model import ModelChunk


@pytest.mark.parametrize("code", ["", "model_total_timeout", "model_first_response_timeout"])
def test_provider_failure_and_router_deadline_are_distinguishable(code):
    from ling.domains.dream import service
    from ling.ports.model import ModelError, ModelErrorKind

    error = ModelError(ModelErrorKind.timeout, "fixture", diagnostic_code=code)
    expected = "model_timeout" if code else "model_provider_timeout"
    assert timeline._model_error_code(error) == service._model_error_code(error) == expected
    assert expected in timeline.RETRYABLE_REASON_CODES


@pytest.mark.parametrize(("window", "required_omitted", "contact"), [
    (128000, False, True),
    (None, False, True),
    (256, False, False),
    (128000, True, False),
])
async def test_refine_uses_selected_capacity_and_respects_missing_required_facts(
    window, required_omitted, contact, monkeypatch,
):
    now = datetime(2026, 1, 1, 12, tzinfo=UTC)
    end = now + timedelta(hours=1)
    parent = timeline.CoarseSegment("p", "hour", "leisure", "整理绘本", now, end)
    target = timeline.RefineTarget("d", now.date(), 1, parent, now, end, "minute", actor_id="a", timezone="UTC")
    facts = tuple(ObservedFact(f"F{i}", "receipt", OfferedFact(
        str(i), "a", "执行记录", "1", text=f"第{i}项委托的结果待核实，不能重复提交。", required=True,
    )) for i in range(24))
    planning = timeline.PlanningContext(observation=Observation(facts, "v", required_omitted=required_omitted))
    provider = ProviderConfig(
        "p", "fake", models=(ProviderModel("day", context_window_tokens=window),),
        request_mode="custom", timeout_seconds=210,
    )
    config = EffectiveConfig(
        revision=3, test_mode=True, providers={"p": provider}, request_policy=RequestPolicy(timeout_seconds=90),
        profiles={"life.plan": ProfileBinding("life.plan", "p", "day")},
    )
    monkeypatch.setattr(timeline, "load_refine_target", AsyncMock(return_value=target))
    monkeypatch.setattr(timeline, "_refine_attempts_for_key", AsyncMock(return_value=0))
    reserve = AsyncMock(return_value=SimpleNamespace(call_id="decision"))
    monkeypatch.setattr(timeline, "_reserve_call", reserve)
    monkeypatch.setattr(timeline, "finish_behavior_call", AsyncMock())
    requests = []

    async def stream(cfg, *, profile, messages, **kwargs):
        requests.append((profile, messages))
        yield ModelChunk(delta='{"decision":"keep","items":[]}'), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome()

    result = await timeline.refine_work(
        None, actor_id="a", now=now, router=SimpleNamespace(stream=stream),
        config_reader=SimpleNamespace(effective=AsyncMock(return_value=config)),
        planning_reader=AsyncMock(return_value=planning),
    )
    if not contact:
        assert not requests and result.reason_code == "input_budget"
        return
    assert result.reason_code == "intentional_keep" and len(requests) == 1
    profile, messages = requests[0]
    assert profile == "life.plan" and "第23项委托" in messages[-1].content
    assert reserve.await_args.kwargs["lease_seconds"] > 210
