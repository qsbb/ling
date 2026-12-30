"""The adapter, QQ viewport, poll claim and delivery wait must agree about the speech endpoint."""

from datetime import timedelta

import pytest

from ling import worker
from ling.domains.attention.service import GroupAttentionScheduler
from ling.infra.models import utcnow
from ling.kernel import initiative, platform_turn
from tests.integration.test_action_tests import run
from tests.integration.test_group_participation_acceptance import MENTION, PASS
from tests.integration.test_group_participation_acceptance import room as room
from tests.integration.test_initiative_delivery import prepare
from tests.integration.test_qq_group_backlog import _backlog
from tests.integration.test_speech_routes import read, save
from tests.integration.test_tools_turn_wiring import endpoint as endpoint

pytestmark = pytest.mark.w0_web


async def _route(env, monkeypatch, *, default_tools=True, qq_tools=True):
    monkeypatch.setenv("LING_ONEBOT_SELF_ID", "10001")
    shared = {"provider_id": "fixture", "model_id": "fixture-chat"}
    default = shared if default_tools else {"provider_id": "fake", "model_id": "text-only"}
    selected = {"provider_id": "separate", "model_id": "qq-model"}
    await save(
        env.client, await read(env.client),
        providers=[{
            "provider_id": "separate", "kind": "openai_compatible" if qq_tools else "fake",
            "base_url": "https://model.example.test/v1" if qq_tools else None,
            "request_mode": "custom", "timeout_seconds": 330,
            "models": [{"model_id": "qq-model", "context_window_tokens": 32768}],
        }],
        model_routing={
            "default_model": default,
            "groups": [{"endpoints": ["message:onebot:default"], **selected}],
        },
        profiles=[
            {"profile": "dialogue.fast", "mode": "default"},
            {"profile": "life.action", "mode": "fixed", **shared},
        ],
    )


def _waits(monkeypatch, module):
    original = module.platform_events
    waits = []

    def capture(*args, **kwargs):
        waits.append(kwargs["timeout"])
        return original(*args, **kwargs)

    monkeypatch.setattr(module, "platform_events", capture)
    return waits


@pytest.mark.parametrize("default_tools,qq_tools", [(True, True), (False, True), (True, False)])
async def test_poll_uses_qq_model_before_choosing_whether_to_browse(room, monkeypatch, default_tools, qq_tools):
    await _backlog(room, 12)
    await _route(room.env, monkeypatch, default_tools=default_tools, qq_tools=qq_tools)
    waits = _waits(monkeypatch, platform_turn)
    poll = GroupAttentionScheduler.poll_window
    claims = []
    leases = []

    async def capture(self, *args, **kwargs):
        leases.append(kwargs["request_lease"])
        result = await poll(self, *args, **kwargs)
        claims.append(result.browse_claim)
        return result

    monkeypatch.setattr(GroupAttentionScheduler, "poll_window", capture)
    room.answer = PASS
    started = utcnow()
    await worker.handle_attention_tick({})
    if not qq_tools:
        # The separate group model still owns the choice, even if default speech can use tools.
        assert claims == [None] and len(leases) == 1
        assert 120 <= leases[0].total_seconds() < 330
        assert not room.payloads
        return
    assert [r["model"] for r in room.payloads] == ["qq-model"]
    assert "讨论第12条。" in room.choices[0] and not room.peer.attempts
    assert len(claims) == 1 and claims[0] and claims[0] >= started + timedelta(seconds=330)
    assert len(waits) == 1 and waits[0] > 330


async def test_direct_mention_can_open_qq_even_if_default_speech_lacks_tools(room, monkeypatch):
    await room.configure(debug=False)
    await _route(room.env, monkeypatch, default_tools=False)
    await room.choose(83111, MENTION + "看看这层说的事。", PASS)
    assert [r["model"] for r in room.payloads] == ["qq-model"]
    assert not room.peer.attempts


async def test_private_initiative_waits_for_the_qq_speech_model(logged_in, monkeypatch, endpoint):
    peer, _, target = await prepare(logged_in, monkeypatch, endpoint)
    await _route(logged_in, monkeypatch)
    waits = _waits(monkeypatch, initiative)
    endpoint.script = [({"content": "刚才看见一只山雀。"}, "stop")]
    result = await run(logged_in, "contact", target=target)
    assert result["status"] == "ok", result
    assert [r["model"] for r in endpoint.requests] == ["qq-model"]
    assert "刚才看见一只山雀。" in str(peer.sent)
    assert len(waits) == 1 and waits[0] > 330
