import pytest
from connectors.sdk.universal import Client

from ling.infra.db import session_scope
from ling.infra.models import Message, Turn
from ling.universal import dialogue
from tests.integration.test_universal_links import grant, register
from tests.integration.test_voice_reply_acceptance import _seed_message, _wav_bytes

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("end", ["revoke", "complete", "recall", "reconnect"])
async def test_generated_audio_is_bound_to_one_mirror_only(logged_in, end):
    env = logged_in
    fixture = await _seed_message(env, active=True)
    async with session_scope() as db:
        (await db.get(Turn, fixture.turn_id)).state = "completed"
        (await db.get(Message, fixture.message_id)).state = "completed"
    peer = Client("speaker", "speaker", "test")
    peer.register({"kind": "speech", "id": "play", "supports": ["audio"]})
    key = await register(env, peer, "poll")
    route = f"/v1/universal/{key}/frames"

    async def post(frame):
        r = await env.client.post(
            route, json=frame, headers={**peer.headers(), "X-Ling-Link": peer.lease}
        )
        assert r.status_code == 200, r.text
        return r.json()

    peer.lease = (await post(peer.hello()))["lease"]
    await post(peer.catalog(await post({"type": "claim"})))
    await grant(env, key, fixture.window_id, "play", mode="mirror")
    async with session_scope() as db:
        opts = await dialogue.options(db, env.settings, fixture.window_id)
        await dialogue.mirror(db, env.settings, opts, fixture.turn_id, 1, fixture.text)
    frame = await post({"type": "claim"})
    oid = frame["operation_id"]
    assert frame["audio_ref"] == oid
    assert fixture.audio_asset_id not in str(frame)
    url = f"/v1/universal/{key}/audio/{oid}"
    headers = {**peer.headers(), "X-Ling-Link": peer.lease}
    assert (await env.client.get(url, headers=peer.headers())).status_code == 403
    response = await env.client.get(url, headers=headers)
    assert response.status_code == 200 and response.content == _wav_bytes()
    assert "no-store" in response.headers["cache-control"]
    if end == "revoke":
        await grant(env, key, fixture.window_id, "play", "off")
    elif end == "recall":
        from ling.infra.models import utcnow

        async with session_scope() as db:
            (await db.get(Message, fixture.message_id)).recalled_at = utcnow()
    elif end == "reconnect":
        await post(peer.hello())
    else:
        await post(
            dict(
                type="receipt",
                generation=frame["generation"],
                operation_id=oid,
                sequence=1,
                state="completed",
            )
        )
    assert (await env.client.get(url, headers=headers)).status_code == 403
