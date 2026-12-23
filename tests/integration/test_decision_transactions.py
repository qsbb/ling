"""Web decision inputs and permissions must survive a released read transaction."""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from ling.infra import db
from ling.infra.models import Message, Turn, User, Window
from tests.integration.conftest import read_sse
from tests.integration.test_window_dialogue_policy import PreferenceRouter
from tests.integration.turn_transactions import observe_wait
from tests.regression.chat_fixture import new_window

pytestmark = pytest.mark.w0_web


async def test_no_transaction_during_reply_decision(logged_in):
    env = logged_in
    window = await new_window(env)
    path = f"/v1/sessions/{window}/turns"
    body = {"client_turn_id": "choose", "text": "你好"}
    started, resume = asyncio.Event(), asyncio.Event()

    class Decision(PreferenceRouter):
        async def stream(self, config, **kwargs):
            await capture("decision-enter")
            started.set()
            await resume.wait()
            await capture("decision-return")
            async for item in super().stream(config, **kwargs):
                yield item

    router = Decision()
    env.app.state.router = router
    async with observe_wait(env) as capture:
        sending = asyncio.create_task(env.client.post(path, json=body))
        try:
            await asyncio.wait_for(started.wait(), 8)
            async with db.session_scope() as reader:
                assert await reader.scalar(select(Turn.id).where(Turn.window_id == window)) is None
                assert await reader.scalar(select(Message.id).where(Message.window_id == window)) is None
                current = await reader.get(Window, window)
                current.title = "当前窗口可以改名"
        finally:
            resume.set()
            result = await asyncio.wait_for(sending, 12)
        wire = await read_sse(result)
        assert wire[-1][0] == "turn.completed" and wire[-1][1]["decision"] == "silence"
        replay = await read_sse(await env.client.post(path, json=body))
        assert replay[-1][1]["replayed"] and len(router.calls) == 1
        async with db.session_scope() as reader:
            assert (await reader.get(Window, window)).title == "当前窗口可以改名"


@pytest.mark.parametrize("change", ["audience", "disabled"])
async def test_decision_cannot_adopt_input_after_permissions_change(logged_in, change):
    window = await new_window(logged_in)

    class Decision(PreferenceRouter):
        async def stream(self, config, **kwargs):
            async with db.session_scope() as writer:
                if change == "audience":
                    (await writer.get(Window, window)).visibility = "group_scope"
                else:
                    user = await writer.scalar(select(User).where(User.subject_id == logged_in.subject_id))
                    user.disabled = True
            async for item in super().stream(config, **kwargs):
                yield item

    router = Decision()
    logged_in.app.state.router = router
    response = await logged_in.client.post(
        f"/v1/sessions/{window}/turns", json={"client_turn_id": "scope", "text": "你好"},
    )
    assert len(router.calls) == 1
    assert response.status_code == 409
    async with db.session_scope() as reader:
        if change == "audience":
            assert (await reader.get(Window, window)).visibility == "group_scope"
        else:
            assert await reader.scalar(select(User.disabled).where(User.subject_id == logged_in.subject_id))
        assert await reader.scalar(select(Turn.id).where(Turn.window_id == window)) is None
        assert await reader.scalar(select(Message.id).where(Message.window_id == window)) is None
