import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import ConfigRevision
from ling.infra.voice_calls import CallVoiceVersion
from ling.models.bailian_call import BailianAudio
from tests.integration.conftest import TestEnv
from tests.integration.voice_call_support import (
    BASE,
    PROVIDER,
    SYSTEM_VOICE,
    VOICES,
    add_voice,
    configure,
    draft,
    errors,
    mark_previewed,
    publish,
)

pytestmark = pytest.mark.w0_web


async def test_voice_version_is_private_and_must_be_auditioned(logged_in: TestEnv, monkeypatch):
    env = logged_in
    client = env.client
    await configure(env)
    hidden = "sample-custom-voice-id"

    async def verify(self):
        assert self.provider_id == "live"
        return "rev1"

    monkeypatch.setattr(BailianAudio, "verify", verify)
    ref = await add_voice(env, voice_id=hidden, source_kind="clone")
    response = await client.get(VOICES)
    assert response.headers["cache-control"] == "no-store"
    assert hidden not in response.text
    assert response.json()["voices"][0]["previewed"] is False
    async with session_scope() as db:
        row = await db.get(CallVoiceVersion, ref)
        assert row and row.sealed_voice_id and hidden not in row.sealed_voice_id
        assert env.app.state.secret_box.decrypt(row.sealed_voice_id) == hidden
    persona = env.settings.persona_id
    choice = {"call_voices": {persona: ref}}
    assert errors(await draft(env, dialogue=choice))
    await mark_previewed(ref)
    assert errors(await draft(env, dialogue={"call_voices": {"nonexistent": ref}}))
    first = await publish(env, dialogue=choice)
    await publish(env, dialogue={"voice_preference": "想发语音就发吧"})
    res = await client.get("/v1/settings/config")
    assert hidden not in res.text
    data = res.json()
    assert data["dialogue"]["call_voices"] == {persona: ref}
    provider = next(p for p in data["providers"] if p["provider_id"] == "live")
    assert provider["capabilities"] == ["voice_call"]
    assert data["dialogue"]["voice"]["voice_id"] in ("", None)
    async with session_scope() as db:
        assert all(hidden not in str(p) for p in await db.scalars(select(ConfigRevision.payload)))
    await publish(env, dialogue={"call_voices": {}})
    assert (await client.get("/v1/settings/config")).json()["dialogue"]["call_voices"] == {}
    assert errors(
        await draft(
            env, dialogue=choice, providers=[dict(PROVIDER, base_url=BASE.replace("test", "alt"))]
        )
    )
    for _ in range(2):
        response = await client.delete(f"{VOICES}/{ref}")
        assert response.status_code == 200 and response.json()["revoked"]
    async with session_scope() as db:
        assert not (await db.get(CallVoiceVersion, ref)).sealed_voice_id
    assert errors(await draft(env, dialogue=choice))
    response = await client.post("/v1/settings/rollback", json={"to_revision": first})
    assert response.status_code >= 400
    assert (await client.get("/v1/settings/config")).json()["dialogue"]["call_voices"] == {}


async def test_import_is_owner_only_requires_consent_and_refuses_bad_connections(
    logged_in: TestEnv,
):
    env = logged_in
    client = env.client
    assert errors(await draft(env, providers=[dict(PROVIDER, base_url="https://example.invalid")]))
    await publish(env, providers=[PROVIDER])
    assert (await client.post(VOICES, json=SYSTEM_VOICE)).status_code == 422
    assert (
        await client.post(VOICES, json=SYSTEM_VOICE, headers={"Origin": "https://other.example"})
    ).status_code == 403
    await configure(env)
    for override in (
        dict(authorized=False),
        dict(authorized=1),
        dict(voice_id="test secret"),
        dict(voice_id="test-secret"),
        dict(actor_id="elsewhere"),
        dict(provider_id="fake"),
    ):
        response = await client.post(VOICES, json={**SYSTEM_VOICE, **override})
        assert response.status_code == 422
        assert "test secret" not in response.text and "test-secret" not in response.text
    assert (await client.get(VOICES)).json()["voices"] == []
    probe = (await client.post("/v1/settings/providers/live/probe")).json()
    assert probe["status"] == "inconclusive"
    client.cookies.clear()
    assert (await client.get(VOICES)).status_code == 401
    assert (await client.post(VOICES, json=SYSTEM_VOICE)).status_code == 401
