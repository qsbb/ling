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


async def configure(env: TestEnv):
    async with session_scope() as db:
        if not await db.get(Persona, env.settings.persona_id):
            db.add(Persona(id=env.settings.persona_id, display_name="小禾", system_prompt="说话自在，记得听对方说完。"))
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
