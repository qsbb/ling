"""Private, isolated integration fixtures for the role call path."""

from ling.infra.db import session_scope
from ling.infra.models import Persona, utcnow
from ling.infra.voice_calls import CallVoiceVersion
from tests.integration.conftest import TestEnv

VOICES = "/v1/settings/speech/call-voices"
BASE = "https://ws-test.cn-beijing.maas.aliyuncs.com"
PROVIDER = {"provider_id": "live", "kind": "dashscope_call", "base_url": BASE}
SYSTEM_VOICE = {
    "provider_id": "live",
    "alias": "晴天",
    "voice_id": "longanhuan_v3.1",
    "source_kind": "system",
    "authorized": True,
}


async def draft(env: TestEnv, **patch):
    result = await env.client.put("/v1/settings/draft", json=patch)
    assert result.status_code == 200, result.text
    return result.json()


def errors(data):
    return [error for error in data["validation_errors"] if error["severity"] == "error"]


async def publish(env: TestEnv, **patch):
    data = await draft(env, **patch)
    assert not errors(data), data
    result = await env.client.post("/v1/settings/publish", json={"revision": data["revision"]})
    assert result.status_code == 200, result.text
    return data["revision"]


async def create_call_persona(env: TestEnv):
    async with session_scope() as db:
        if not await db.get(Persona, env.settings.persona_id):
            db.add(
                Persona(
                    id=env.settings.persona_id,
                    display_name="小禾",
                    system_prompt="说话自在，记得听对方说完。",
                )
            )


async def configure(env: TestEnv):
    await create_call_persona(env)
    await publish(env, providers=[PROVIDER])
    result = await env.client.put(
        "/v1/settings/providers/live/secret", json={"secret": "sample-credentials"}
    )
    assert result.status_code == 200, result.text


async def add_voice(env: TestEnv, **overrides) -> str:
    response = await env.client.post(VOICES, json={**SYSTEM_VOICE, **overrides})
    assert response.status_code == 200, response.text
    assert "voice_id" not in response.text and "credentials" not in response.text
    return response.json()["id"]


async def mark_previewed(voice_id: str) -> None:
    async with session_scope() as db:
        row = await db.get(CallVoiceVersion, voice_id)
        assert row is not None
        row.previewed_at = utcnow()


async def configured(env: TestEnv):
    await configure(env)
    ref = await add_voice(env)
    await mark_previewed(ref)
    await publish(env, dialogue={"call_voices": {env.settings.persona_id: ref}})
    return ref


async def call_peer(env, *, name="phone", resource="avatar", capabilities=None):
    from connectors.sdk.universal import Client

    from tests.integration.test_universal_links import register

    peer = Client(name, resource, "test-token")
    for capability in (
        capabilities if capabilities is not None else [{"kind": "input", "id": "mic"}]
    ):
        peer.register(capability)
    key = await register(env, peer, "poll")

    async def post(frame):
        r = await env.client.post(
            f"/v1/universal/{key}/frames",
            json=frame,
            headers={**peer.headers(), "X-Ling-Link": peer.lease},
        )
        assert r.status_code == 200, r.text
        return r.json()

    peer.lease = (await post(peer.hello()))["lease"]
    await post(peer.catalog(await post({"type": "claim"})))
    return peer, key, post


async def propose_calls(env, peer, key, source, *, captions=False):
    url = f"/v1/universal/instances/{key}/call-grant"
    res = await env.client.get(url, params={"source": source})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["profile"]["available"], data
    body = dict(
        enabled=True,
        source=source,
        resource=peer.resource,
        revision=data["revision"],
        snapshot=data["snapshot"],
        captions=captions,
    )
    return url, body


async def allow_calls(env, peer, key, source, *, captions=False):
    url, body = await propose_calls(env, peer, key, source, captions=captions)
    response = await env.client.put(url, json=body)
    assert response.status_code == 200, response.text
    return url, body


def call_args(profile, *, request="first", mic=False, captions=False):
    return dict(
        protocol="ling.call.v1",
        profile_ref=profile["profile_ref"],
        request_id=request,
        input="pcm" if mic else "text",
        captions=captions,
    )


def phone_headers(peer):
    return {**peer.headers(), "X-Ling-Link": peer.lease}


def owner_headers(env):
    key = env.settings.cookie_name
    return {"Cookie": f"{key}={env.client.cookies[key]}"}


def media_socket(env, host, invitation, *, headers=None, origin=None):
    from websockets.asyncio.client import connect

    if headers is None:
        headers = owner_headers(env)
        origin = origin or f"http://{host}"
    return connect(
        "ws://" + host + invitation["media_path"],
        origin=origin,
        additional_headers=headers,
        proxy=None,
        close_timeout=1,
    )


async def send(ws, kind, **fields):
    import json

    await ws.send(json.dumps({"type": kind, **fields}, ensure_ascii=False))


async def receive(ws, kind=None):
    import asyncio
    import json

    raw = await asyncio.wait_for(ws.recv(), 8)
    if isinstance(raw, bytes):
        assert not kind, kind
        return raw
    data = json.loads(raw)
    if kind:
        assert data["type"] == kind, data
    return data


async def handshake(ws, invitation, *, mic=False, resources=None):
    await send(ws, "bind", call_id=invitation["call_id"], ticket=invitation["ticket"])
    bound = await receive(ws, "bound")
    assert bound["purpose"] == invitation["purpose"] and bound["capture"] == mic
    assert (
        bound["protocol"] == "ling.call.v1"
        and bound["down_hz"] == 24000
        and bound["up_hz"] == 16000
    )
    await send(ws, "ready", capture=mic, playback=True, resources=resources or [])
    return await receive(ws, "connected")
