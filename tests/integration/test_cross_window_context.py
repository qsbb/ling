"""The prompt can use a permitted value while keeping the source for revocation only."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from ling.infra.db import independent_session_scope
from ling.infra.models import Message
from ling.kernel import context
from ling.ports.model import ModelChunk
from tests.integration import test_cross_window_current_fact as facts
from tests.integration.conftest import read_sse
from tests.regression.chat_fixture import ScriptedProvider, install_provider, new_window

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("keep", [True, False])
async def test_projected_value_has_only_internal_dependencies(logged_in, monkeypatch, keep):
    env = logged_in
    await facts.qq._consent(env, "memory.cross_device")
    source, dest = await new_window(env), await new_window(env)
    value = "翠竹路"
    fid, mid = await facts._store(env, source, value)
    original = context._apply_total_budget
    observed = []

    def apply_budget(items, *args, **kwargs):
        retained = original(items, *args, **kwargs)
        observed.extend(item.text for item in retained if item.lane == "evidence")
        return retained if keep else [item for item in retained if item.lane != "evidence"]

    monkeypatch.setattr(context, "_apply_total_budget", apply_budget)
    async with independent_session_scope() as db:
        # As in TurnCoordinator, free the caller's connection before independent retrieval.
        view = await context.ContextCompiler(db, data_dir=env.settings.data_dir, before_recall=db.commit).compile(
            subject_id=env.subject_id, window_id=dest, user_text=facts.QUESTION,
        )
    assert not view.meta.get("recall_error") and not view.meta.get("recall_budget_tripped")
    assert any(value in text for text in observed)
    prompt = "\n".join(m.content for m in view.messages)
    assert (value in prompt) is keep
    assert view.meta["experience_recall"] == ("injected" if keep else "not_injected")
    assert view.meta["experience_source_ids"] == []
    assert (f"message:{mid}" in view.context_sources) is keep
    assert any(ref.startswith("current_fact:") for ref in view.context_sources) is keep
    for private in ("晚钟", "私聊票号", mid, source, fid, "current_fact:"):
        assert private not in prompt + str(view.contributions)
    provider = ScriptedProvider(facts._reply)
    install_provider(env, provider)
    reply, actual = await facts._ask(env, provider)
    assert (value in actual) is keep
    recorded = reply.context_sources or ()
    assert (f"message:{mid}" in recorded) is keep
    assert any(ref.startswith("current_fact:") for ref in recorded) is keep
    for private in ("晚钟", "私聊票号", mid, source, fid, "current_fact:"):
        assert private not in actual


@pytest.mark.parametrize("withdraw", [False, True])
async def test_recheck_cross_window_fact_before_sending_the_generated_answer(logged_in, withdraw):
    env = logged_in
    await facts.qq._consent(env, "memory.cross_device")
    source, dest = await new_window(env), await new_window(env)
    value = "西桐路"
    await facts._store(env, source, value)
    answers = []
    body = f"我记得是{value}。"

    async def respond(request):
        if any(value in m.content for m in request.messages):
            answers.append(body)
            if withdraw:
                await facts.qq._consent(env, "memory.cross_device", granted=False)
            yield ModelChunk(delta=body)
        else:
            yield ModelChunk(delta="知道了。")
        yield ModelChunk(done=True, finish_reason="stop")

    install_provider(env, ScriptedProvider(respond))
    response = await env.client.post(
        f"/v1/sessions/{dest}/turns", json={"client_turn_id": "late", "text": facts.QUESTION},
    )
    assert response.status_code == 200
    events = await read_sse(response)
    assert answers == [body]
    assert (value in str(events)) is not withdraw
    async with independent_session_scope() as db:
        rows = list(await db.scalars(select(Message).filter_by(window_id=dest, role="actor")))
        assert [row.text for row in rows] == ([] if withdraw else [body])
