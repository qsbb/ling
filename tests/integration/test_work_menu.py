"""An unavailable work list cannot silently suppress a private conversation."""

import pytest
from sqlalchemy import text

from ling.infra.db import session_scope
from ling.infra.models import WorkPolicy
from ling.kernel.work import chat
from tests.integration import test_tools_turn_wiring as wiring
from tests.integration.test_tools_turn_wiring import endpoint as endpoint


@pytest.mark.parametrize("condition", ["enabled", "disabled", "unreadable", "invalid"])
async def test_turn_can_continue_without_exposing_an_unreadable_work_list(
    logged_in, endpoint, monkeypatch, condition
):
    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    if condition in {"disabled", "invalid"}:
        options = {"enabled": False} if condition == "disabled" else {"budget": 0}
        async with session_scope() as db:
            db.add(WorkPolicy(actor_id=e.settings.actor_id, revision=1, options=options))
    visited = []
    original = chat.menu

    async def menu(db, *args):
        visited.append(True)
        if condition == "unreadable":
            # The failed statement must not leave the conversation transaction in error.
            await db.execute(text("select 1 / 0"))
        return await original(db, *args)

    monkeypatch.setattr(chat, "menu", menu)
    endpoint.script = [({"content": wiring.PLAIN_REPLY}, "stop")]
    reply = await wiring._web_reply(e, text="今天想随便聊聊")
    assert visited == [True]
    assert reply == wiring.PLAIN_REPLY
    names = {v["function"]["name"] for v in endpoint.requests[0]["tools"]}
    assert "clock_now" in names
    assert ("work_manage" in names) == (condition == "enabled")


async def test_registration_does_not_pin_a_second_foreground_connection(
    logged_in, endpoint, monkeypatch
):
    """Observe the session for each actual step, not just the imported context manager."""
    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    endpoint.tool_name = "work_manage"
    endpoint.arguments = {"action": "start"}
    async with session_scope() as foreground:
        foreground_engine = foreground.bind
    engines = {}

    def observe(name):
        original = getattr(chat, name)

        async def call(db, *args, **kwargs):
            engines[name] = db.bind
            return await original(db, *args, **kwargs)

        monkeypatch.setattr(chat, name, call)

    observe("menu")
    observe("witnessed")
    await wiring._web_turn(e, text="请把游记写完")
    works = (await e.client.get("/v1/work")).json()
    assert [item["objective"] for item in works] == ["请把游记写完"]
    assert set(engines) == {"menu", "witnessed"}
    assert all(engine and engine is not foreground_engine for engine in engines.values())
