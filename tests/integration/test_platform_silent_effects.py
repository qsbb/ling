"""Platform decisions that finish before the coordinator still have a committed input."""

import pytest
from sqlalchemy import select

from ling.domains.persona.living_state import LIVING_STATE_FILENAME, LivingStateStore
from ling.domains.world.open_loops import OPEN_LOOPS_FILENAME, OpenLoopStore
from ling.infra.db import independent_session_scope
from ling.infra.models import Message, OutboxEvent
from ling.kernel.autonomy import TurnChoice
from ling.kernel.bridge import InboundBridge
from ling.kernel.living_effects import TOPIC
from tests.integration import test_onebot_loop as im
from tests.integration.test_group_entry import _group, _setup
from tests.integration.test_outbound_delivery_hardening import _post
from tests.integration.test_turn_living_effects import INPUT, _counts, _symbols
from tests.integration.test_unsent_draft_outcomes import _draft

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("mode", ["private", "group", "closed", "unread"])
async def test_platform_silence_retains_only_the_read_original_once(logged_in, monkeypatch, mode):
    env = logged_in
    group = mode in {"group", "closed"}
    if group:
        fake = await _setup(env, required=False, debug=True)
        payload = _group("[CQ:at,qq=10001]" + INPUT)
        if mode == "closed":
            cfg = await env.client.put("/v1/settings/draft", json={"dialogue": {
                "group_reply_delivery_enabled": False, "direct_inbound_debug": True,
                "group_mention_requires_reply": False, "rest_may_skip": False,
            }})
            assert cfg.status_code == 200
            publish = await env.client.post("/v1/settings/publish", json={"revision": cfg.json()["revision"]})
            assert publish.status_code == 200
    else:
        fake = im.FakeOneBot()
        im._install(env, fake)
        await im._bind(env)
        payload = im._event_body(message=INPUT)
    choices = im._ChoiceRouter(env.app.state.router, respond=mode == "closed", reason="只是听着")
    monkeypatch.setattr(env.app.state, "router", choices)
    if mode == "unread":
        async def skip(*args, **kwargs):
            return TurnChoice(respond=False, reason="未打开")

        monkeypatch.setattr(InboundBridge, "_decide", skip)
    symbols = _symbols(env)
    draft = _draft(env).path
    content = draft.read_bytes()
    result = await _post(env, payload)
    assert result["decision"] == ("reply" if mode == "closed" else "silence") and not fake.sent
    assert bool(choices.choice_calls) == (mode != "unread")
    async with independent_session_scope() as db:
        original, = (await db.scalars(select(Message))).all()
        assert original.turn_id is None and original.handled_as == "ignored"
        assert original.attention_state == ("missed" if mode == "unread" else "seen")
        jobs = list(await db.scalars(select(OutboxEvent).filter_by(topic=TOPIC)))
        assert [j.payload["incoming_id"] for j in jobs] == ([] if mode == "unread" else [original.id])
    assert _counts(symbols, env) == {"小雨伞": int(mode == "private"), "蓝莓汽水": 0}
    data = env.settings.data_dir
    state = LivingStateStore(data / LIVING_STATE_FILENAME).get(env.settings.actor_id)
    loops = OpenLoopStore(data / OPEN_LOOPS_FILENAME).list_loops()
    if mode == "unread":
        assert not state and not loops
    else:
        assert state and state.social_battery == pytest.approx(0.85)
        assert any(
            item.visibility == ("group_scope" if group else "subject_private") and
            item.source_event_ids == [f"message:{original.id}"] for item in loops
        )
    before = {path: path.read_bytes() for path in (
        symbols.path, data / LIVING_STATE_FILENAME, data / OPEN_LOOPS_FILENAME,
    ) if path.exists()}
    await _post(env, payload)
    assert len(choices.choice_calls) == int(mode != "unread") and not fake.sent
    assert {path: path.read_bytes() for path in before} == before
    assert draft.read_bytes() == content
