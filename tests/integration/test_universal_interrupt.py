import pytest
from connectors.sdk.universal import Client

from ling.infra.models import Turn, Window
from tests.integration.test_universal_dispatch import (
    CAT,
    Catalog,
    issue,
    provision,
    report,
    s,
    session_scope,
    take,
)
from tests.integration.test_universal_links import grant, register

pytestmark = pytest.mark.w0_web


async def test_selected_then_scope_paused(logged_in):
    env = logged_in
    key, win = await provision(env)
    await issue(env, key, "before")
    assert (await take(env, key))["type"] == "invoke"
    await issue(env, key, "after")
    async with session_scope() as db:
        (await db.get(Window, win)).external_tools_paused = True
    assert await take(env, key) is None


async def test_duplicate_interrupt_does_not_stop_later_speech(logged_in):
    env = logged_in
    key, win = await provision(env)
    peer = Client("mic", "listener", "example")
    peer.register({"kind": "input", "id": "mic"})
    src = await register(env, peer, "poll")
    url = f"/v1/universal/{src}/frames"
    lease = (await env.client.post(url, json=peer.hello(), headers=peer.headers())).json()["lease"]

    async def send(body):
        r = await env.client.post(url, json=body, headers={"x-ling-link": lease, **peer.headers()})
        assert r.status_code == 200, r.text
        return r.json()

    await send(peer.catalog({"request_id": "1"}))
    await grant(env, src, win, "mic")
    frame = {"type": "interrupt", "event_id": "interrupt-1", "capability": "mic"}
    async with session_scope() as db:
        db.add(Turn(id="generating", window_id=win, client_turn_id="test", state="streaming"))
    first = await issue(env, key, "old-turn", name="speech")
    assert (await send(frame))["type"] == "interrupt.accepted"
    assert await take(env, key) is None
    with pytest.raises(s.Rejected):
        await issue(env, key, "generating", name="speech")
    second = await issue(env, key, "new-turn", name="speech")
    await send(frame)
    async with session_scope() as db:
        assert (await db.get(s.Call, first)).state == "cancelled"
        assert (await db.get(s.Call, second)).state == "queued"
    assert (await take(env, key))["operation_id"] == second


async def test_accepted_tool_or_action_not_completed_after_disconnect(logged_in):
    env = logged_in
    key, win = await provision(env)
    oid = await issue(env, key, "a")
    assert (await take(env, key))["operation_id"] == oid
    await report(env, key, oid, "accepted")
    async with session_scope() as db:
        ep = await s.endpoint(db, env.settings.actor_id, key)
        await s.handshake(db, ep, ep.device)
        await s.publish(db, ep, Catalog(**CAT))
    assert (await take(env, key))["type"] == "status"
    with pytest.raises(s.Rejected):
        await report(env, key, oid, "completed", seq=2, gen=2, original=99)
    assert await take(env, key) is None
