"""Authority follows the current login/link, current private audience and voice version."""

import asyncio
from datetime import timedelta

import pytest
from fastapi import WebSocket
from sqlalchemy import select

from ling.api.errors import LingError
from ling.contracts.voice_calls import Bind
from ling.infra.db import session_scope
from ling.infra.models import Window, utcnow
from ling.infra.voice_calls import VoiceCall
from ling.universal.service import Rejected
from ling.voice_calls.tickets import bind, renew
from tests.integration.conftest import TestEnv
from tests.integration.test_universal_links import grant
from tests.integration.voice_call_support import (
    VOICES,
    add_voice,
    allow_calls,
    call_args,
    call_peer,
    configure,
    configured,
    mark_previewed,
    phone_headers,
    propose_calls,
    publish,
)
from tests.regression.chat_fixture import new_window

pytestmark = pytest.mark.w0_web


def socket(env, *, headers=None, origin="http://testserver"):
    if headers is None:
        key = env.settings.cookie_name
        headers = {"origin": origin, "cookie": f"{key}={env.client.cookies[key]}"}
    return WebSocket(
        {
            "type": "websocket",
            "path": "/v1/voice-calls/media",
            "scheme": "ws",
            "query_string": b"",
            "server": ("testserver", 80),
            "app": env.app,
            "client": ("127.0.0.1", 1234),
            "headers": [
                (k.lower().encode(), v.encode())
                for k, v in {"host": "testserver", **headers}.items()
            ],
        },
        None,
        None,
    )


def ticket(invitation):
    return Bind(type="bind", call_id=invitation["call_id"], ticket=invitation["ticket"])


async def test_only_one_receiver_same_request_rotates_ticket_without_replaying(logged_in: TestEnv):
    env = logged_in
    c = env.client
    wid = await new_window(env)
    path = f"/v1/sessions/{wid}/voice-calls"
    assert not (await c.get(path)).json()["available"]
    version = await configured(env)
    profile = (await c.get(path)).json()
    assert profile["available"] and profile["voice_alias"] == "晴天", profile
    args = call_args(profile, mic=True, captions=True)
    for extra in ({"actor_id": "foreign"}, {"voice_id": "other"}, {"window_id": "foreign"}):
        assert (await c.post(path, json={**args, **extra})).status_code == 422
    assert (await c.post(path, json={**args, "profile_ref": "old"})).status_code == 409
    first = await c.post(path, json=args)
    assert first.status_code == 200 and first.headers["cache-control"] == "no-store", first.text
    again = (await c.post(path, json=args)).json()
    assert first.json()["call_id"] == again["call_id"]
    assert first.json()["ticket"] != again["ticket"]
    assert (await c.post(path, json=dict(args, captions=False))).status_code == 409
    assert (await c.post(path, json=dict(args, request_id="second"))).status_code == 409
    async with session_scope() as db:
        row = (await db.scalars(select(VoiceCall))).one()
        assert row.ticket_digest and again["ticket"] not in row.ticket_digest
    with pytest.raises(LingError):
        await bind(socket(env), ticket(first.json()))
    with pytest.raises(LingError):
        await bind(socket(env, origin="http://other"), ticket(again))
    with pytest.raises(LingError):
        await bind(socket(env, headers={}), ticket(again))
    ws = socket(env)
    results = await asyncio.gather(
        *[bind(ws, ticket(again)) for _ in range(2)], return_exceptions=True
    )
    assert sum(isinstance(r, LingError) for r in results) == 1, results
    assert (await c.post(path, json=args)).status_code == 409
    cid = again["call_id"]
    await renew(ws, cid, connecting=True)
    alternative = await add_voice(env, alias="晚霞")
    await mark_previewed(alternative)
    await publish(env, dialogue={"call_voices": {env.settings.persona_id: alternative}})
    assert (await renew(ws, cid)).access.version.id == version
    assert (await c.get(path)).json()["voice_alias"] == "晚霞"
    await c.delete(f"{VOICES}/{version}")
    from ling.ports.speech import SpeechError

    with pytest.raises(SpeechError):
        await renew(ws, cid)


async def test_device_has_a_separate_link_grant_and_cannot_pick_captions_or_owner(logged_in):
    env = logged_in
    c = env.client
    await configured(env)
    wid = await new_window(env)
    peer, key, post = await call_peer(env)
    path = f"/v1/universal/{key}/voice-calls"
    headers = phone_headers(peer)
    assert (await c.get(path)).status_code == 403
    assert (await c.get(path, headers=peer.headers())).status_code == 403
    assert not (await c.get(path, headers=headers)).json()["available"]
    url, body = await allow_calls(env, peer, key, wid)
    assert (await c.put(url, json=body)).status_code == 403
    assert (await c.get(url)).json()["valid"]
    profile = (await c.get(path, headers=headers)).json()
    assert profile["available"] and not profile["captions_allowed"]
    assert "longanhuan" not in str(profile) and wid not in str(profile)
    args = call_args(profile, mic=True)
    assert (await c.post(path, headers=headers, json=dict(args, captions=True))).status_code == 403
    assert (await c.post(path, headers=headers, json=dict(args, source=wid))).status_code == 422
    resp = await c.post(path, headers=headers, json=args)
    assert resp.status_code == 200, resp.text
    invite = ticket(resp.json())
    web = f"/v1/sessions/{wid}/voice-calls"
    web_args = call_args((await c.get(web)).json())
    assert (await c.post(web, json=web_args)).status_code == 409
    with pytest.raises(Rejected):
        await bind(socket(env), invite)
    ws = socket(env, headers=headers)
    row, target = await bind(ws, invite)
    assert target.window_id == wid and target.endpoint.id == key and target.grant_revision == 1
    await renew(ws, row.id, connecting=True)
    peer.lease = (await post(peer.hello()))["lease"]
    await post(peer.catalog(await post({"type": "claim"})))
    with pytest.raises(Rejected):
        await renew(ws, row.id)
    assert (await c.get(path, headers=phone_headers(peer))).json()["available"]
    assert (await c.put(url, json=dict(body, revision=1, enabled=False))).status_code == 200
    assert not (await c.get(path, headers=phone_headers(peer))).json()["available"]


async def test_issuer_checks_source_and_mutual_exclusion_in_both_directions(logged_in):
    env = logged_in
    c = env.client
    await configured(env)
    w1, w2 = await new_window(env), await new_window(env)
    a, k1, _ = await call_peer(env, name="one")
    b, k2, _ = await call_peer(env, name="two")
    url, body = await allow_calls(env, a, k1, w1)
    assert (await c.put(url, json=dict(body, source=w2, revision=1))).status_code == 403
    root = "/v1/universal/instances"
    endpoints = (await c.get(root)).json()["instances"]
    for key, source in [(k2, w1), (k1, w2)]:
        ep = next(item for item in endpoints if item["id"] == key)
        denied = await c.put(
            f"{root}/{key}/grant",
            json={
                "source": source,
                "capability": "mic",
                "policy": "allow",
                "mode": "exact",
                "revision": ep["catalog"]["revision"],
                "snapshot": ep["snapshot"],
            },
        )
        assert denied.status_code == 422 and "定稿来源" in denied.text, denied.text
    await grant(env, k1, w1, "mic")
    path, proposal = await propose_calls(env, b, k2, w1)
    denied = await c.put(path, json=proposal)
    assert denied.status_code == 403 and "定稿来源" in denied.text
    await grant(env, k1, w1, "mic", "off")
    await allow_calls(env, b, k2, w2)
    path = f"/v1/universal/{k1}/voice-calls"
    async with session_scope() as db:
        w = await db.get(Window, w1)
        w.external_tools_paused = True
        w.external_tools_revision += 1
    assert not (await c.get(path, headers=phone_headers(a))).json()["available"]


async def test_expired_or_rebound_calls_never_resume(logged_in):
    env = logged_in
    c = env.client
    await configured(env)
    wid = await new_window(env)
    path = f"/v1/sessions/{wid}/voice-calls"
    args = call_args((await c.get(path)).json())
    first, second = await asyncio.gather(
        c.post(path, json=args), c.post(path, json=dict(args, request_id="other"))
    )
    assert sorted([first.status_code, second.status_code]) == [200, 409]
    invitation = ticket((first if first.status_code == 200 else second).json())
    async with session_scope() as db:
        (await db.get(VoiceCall, invitation.call_id)).expires_at = utcnow() - timedelta(seconds=1)
    with pytest.raises(LingError):
        await bind(socket(env), invitation)
    next_invite = ticket((await c.post(path, json=dict(args, request_id="renewed"))).json())
    async with session_scope() as db:
        assert (await db.get(VoiceCall, invitation.call_id)).ended_at
        (await db.get(Window, wid)).archived = True
    with pytest.raises(LingError):
        await bind(socket(env), next_invite)
    assert (await c.get(path)).status_code == 403


async def test_preview_is_separate_from_private_turns(logged_in):
    env = logged_in
    await configure(env)
    ref = await add_voice(env)
    res = await env.client.post(
        f"{VOICES}/{ref}/preview", json={"request_id": "p1", "sample": "warm"}
    )
    assert res.status_code == 200, res.text
    row, target = await bind(socket(env), ticket(res.json()))
    assert not row.mic and not row.captions and row.purpose == "preview"
    assert not target.window_id and not target.persona_id
