from types import SimpleNamespace

import pytest

from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, IntentRow, utcnow
from ling.kernel.independent_activity import step
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk, ToolCall
from ling.universal import activity
from tests.integration.test_tools_turn_wiring import _bind_model
from tests.integration.test_universal_dispatch import provision, report, take
from tests.integration.test_universal_links import grant

pytestmark = pytest.mark.w0_web


async def test_background_requires_separate_permission_and_original_result(logged_in):
    env = logged_in
    await _bind_model(env, enabled=True)
    key, source = await provision(env)
    settings = env.settings
    assert not (await activity.offers(settings, source, "a", 2))[0]
    await grant(env, key, source, "motion", "allow_activity")
    async with session_scope() as db:
        db.add(
            IntentRow(
                id="i",
                actor_id=settings.actor_id,
                window_id=source,
                subject_id=env.subject_id,
                kind="act",
                source_kind="event",
                goal="现场互动",
                dedupe_key="i",
                state="handed_off",
            )
        )
        db.add(
            ActivityRow(
                id="a",
                actor_id=settings.actor_id,
                intent_id="i",
                kind="act",
                state="running",
                origin="tool_receipt",
                visibility="subject_private",
                checkpoint={"step": 2, "goal": "现场互动"},
            )
        )

    async def stream(*args, **kwargs):
        [name] = [t.name for t in kwargs["tools"] if t.name.startswith("uc_")]
        yield (
            ModelChunk(tool_call=ToolCall("one", name, '{"name":"点头"}'), tool_call_complete=True),
            StreamOutcome(),
        )
        yield ModelChunk(done=True, finish_reason="tool_calls"), StreamOutcome()

    await step(settings, SimpleNamespace(stream=stream), activity_id="a", revision=2, clock=utcnow)
    frame = await take(env, key)
    assert frame["args"] == {"name": "点头"}
    assert not await take(env, key)
    await report(env, key, frame["operation_id"])
    async with session_scope() as db:
        row = await db.get(ActivityRow, "a")
        assert not await activity.wait_for_result(db, settings, row, utcnow())
        assert row.checkpoint["observation"]["status"] == "completed"
        assert await activity.witnessed(db, settings, row, row.checkpoint["observation"])
    await grant(env, key, source, "motion", "off")
    async with session_scope() as db:
        row = await db.get(ActivityRow, "a")
        assert not await activity.witnessed(db, settings, row, row.checkpoint["observation"])
