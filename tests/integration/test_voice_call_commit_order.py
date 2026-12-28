"""Voice settings and media invitations must be usable when the HTTP client receives success."""

import httpx
import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.security import hash_token
from ling.infra.voice_calls import CallVoiceVersion, VoiceCall
from tests.integration.voice_call_support import (
    SYSTEM_VOICE,
    VOICES,
    allow_calls,
    call_args,
    call_peer,
    configure,
    configured,
    phone_headers,
)
from tests.regression.chat_fixture import new_window

pytestmark = pytest.mark.w0_web


async def post_and_observe(env, path, payload, statement, *, headers=None):
    # ASGITransport normally returns after request-scoped dependencies finish. A browser
    # can start its next request earlier. Read from a separate transaction at HTTP 200.
    observed = []

    async def app(scope, receive, send):
        async def inspect(message):
            if message["type"] == "http.response.start" and message["status"] == 200:
                async with session_scope() as reader:
                    observed.extend((await reader.execute(statement)).all())
            await send(message)

        await env.app(scope, receive, inspect)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=env.client.base_url,
        cookies=env.client.cookies,
        headers=env.client.headers,
    ) as client:
        response = await client.post(path, json=payload, headers=headers)
    assert response.status_code == 200
    return response.json(), observed


async def test_added_voice_is_visible_when_the_console_can_refresh(logged_in):
    await configure(logged_in)
    voice, observed = await post_and_observe(
        logged_in, VOICES, SYSTEM_VOICE, select(CallVoiceVersion.id, CallVoiceVersion.alias)
    )
    assert observed == [(voice["id"], SYSTEM_VOICE["alias"])]


@pytest.mark.parametrize("surface", ["preview", "web", "device"])
async def test_new_and_rotated_tickets_are_ready_at_success(logged_in, surface):
    env = logged_in
    ref = await configured(env)
    headers = None
    if surface == "preview":
        path = f"{VOICES}/{ref}/preview"
        payload = {"request_id": "first", "sample": "quiet"}
    else:
        wid = await new_window(env)
        path = f"/v1/sessions/{wid}/voice-calls"
        if surface == "device":
            peer, key, _ = await call_peer(env)
            await allow_calls(env, peer, key, wid)
            path = f"/v1/universal/{key}/voice-calls"
            headers = phone_headers(peer)
        profile = (await env.client.get(path, headers=headers)).json()
        assert profile["available"]
        payload = call_args(profile)

    statement = select(VoiceCall.id, VoiceCall.ticket_digest)
    first, created = await post_and_observe(env, path, payload, statement, headers=headers)
    again, rotated = await post_and_observe(env, path, payload, statement, headers=headers)
    assert again["call_id"] == first["call_id"]
    assert again["ticket"] != first["ticket"]
    assert created == [(first["call_id"], hash_token(first["ticket"]))]
    assert rotated == [(again["call_id"], hash_token(again["ticket"]))]
