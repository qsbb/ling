"""Exercise the three consumers at the boundary where they hand inputs to a model."""

import json
from dataclasses import replace

import pytest

from ling.infra.db import session_scope
from ling.infra.models import PresenceState, utcnow
from ling.kernel.context import ContextCompiler
from ling.kernel.materials import MaterialReader
from ling.kernel.self_view import SelfViewBuilder
from ling.models.fake import FakeProvider
from ling.ports.model import ModelChunk
from tests.integration.test_audience_snapshot import _window
from tests.integration.test_scheduled_contact import _plan, _prepare
from tests.integration.test_work import Model, advance, post

pytestmark = pytest.mark.w0_web


async def chat_input(env, monkeypatch, window, key="probe"):
    inputs = []

    async def reply(self, request):
        if request.profile == "dialogue.fast":
            inputs.append("\n".join(m.content for m in request.messages))
        yield ModelChunk(delta="在呢。")
        yield ModelChunk(done=True, finish_reason="stop")

    monkeypatch.setattr(FakeProvider, "stream", reply)
    response = await env.client.post(
        f"/v1/sessions/{window}/turns", json={"client_turn_id": key, "text": "刚才在忙什么？"},
    )
    assert response.status_code == 200 and "event: turn.completed" in response.text
    (prompt,) = inputs
    return prompt


async def test_preview_does_not_initialize_but_authorized_turn_does(logged_in, monkeypatch):
    env = logged_in
    actor = env.settings.actor_id
    window = await _window(env)
    async with session_scope() as db:
        assert await db.get(PresenceState, actor) is None
        await SelfViewBuilder(db, actor_id=actor, subject_id=env.subject_id, window_id=window).build()
        assert await db.get(PresenceState, actor) is None
        await ContextCompiler(db, data_dir=env.settings.data_dir).compile(
            subject_id=env.subject_id, window_id=window, user_text="稍后再说",
        )
        assert await db.get(PresenceState, actor) is None
    assert "刚才在忙什么" in await chat_input(env, monkeypatch, window)
    async with session_scope() as db:
        assert await db.get(PresenceState, actor) is not None


@pytest.mark.parametrize("purpose", ["agenda", "chat", "work"])
@pytest.mark.parametrize("alternate", [False, True])
async def test_presence_in_real_requests(logged_in, monkeypatch, purpose, alternate):
    # A consumer that queries the domain independently, or calls the reader but
    # ignores its answer, must fail the alternate case at the actual model boundary.
    if alternate:
        observe = MaterialReader.presence

        async def substitute(reader):
            reading = await observe(reader)
            assert reading is not None
            status = replace(reading.status, social_load=94, availability="resting")
            return replace(reading, status=status)

        monkeypatch.setattr(MaterialReader, "presence", substitute)
    env = logged_in
    actor = env.settings.actor_id
    if purpose == "agenda":
        router = await _prepare(env, monkeypatch)
        await _plan()
        (prompt,) = router.plans
        data = json.loads(prompt.split("输入快照（JSON）：\n")[-1])
        facts = data["life"]["facts"]
        assert [f["value"] for f in facts if f.get("label") == "社交负担"] == [94 if alternate else 35]
        assert "期待旅行" in prompt and "只对甲的心情" not in prompt
        return

    async with session_scope() as db:
        db.add(PresenceState(
            actor_id=actor, energy=58, social_load=86, settled_at=utcnow(),
            body={"profile": {"food": False}, "water": 27, "note": "体感内部备注"},
        ))
    if purpose == "chat":
        prompt = await chat_input(env, monkeypatch, await _window(env))
        assert ("当前模拟精力较低" if alternate else "当前可用于交流的精力有限") in prompt
        assert ("当前可用于交流的精力有限" if alternate else "当前模拟精力较低") not in prompt
        assert "更短" not in prompt and "回复可以短" not in prompt
        assert "social_load" not in prompt and "体感内部备注" not in prompt
    else:
        await post(env, {"objective": "给春天写两句"})
        model = Model({"action": "write", "text": "花枝微动"})
        assert await advance(env.settings, model)
        (observation,) = model.inputs
        life = observation["生活"]
        assert life["social_load"] == (94 if alternate else 86)
        assert life["availability"] == ("resting" if alternate else "low")
        assert life["water"] == 27 and "satiety" not in life
        assert "实际休息" in life and "作息" in life
        assert "体感内部备注" not in str(observation)
