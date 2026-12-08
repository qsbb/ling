"""Exercise actual Web uploads, window scoping and the last hop before generation."""
import base64
from pathlib import Path

from ling.api.routes import chat
from ling.domains.media import routing
from ling.infra.db import session_scope
from ling.infra.models import Turn
from tests.integration.test_web_media_upload import _grant, _session, _tiny_png, _upload


async def test_web_turn_forwards_only_its_authorized_originals(logged_in, monkeypatch):
    # Routing policy is tested independently. Capture exactly what the HTTP path hands the runner.
    enabled = {"image", "video"}
    monkeypatch.setattr(routing, "use_dialogue_original", lambda cfg, kind: kind in enabled)
    original_run = chat.TurnCoordinator.run_turn
    captured = []
    loaders = []

    async def intercept(coordinator, **kwargs):
        loader = kwargs.pop("dialogue_media", None)
        loaders.append(loader)
        captured.append(await loader() if loader else [])
        return await original_run(coordinator, **kwargs)

    monkeypatch.setattr(chat.TurnCoordinator, "run_turn", intercept)
    await _grant(logged_in)
    here = await _session(logged_in, "本窗口")
    there = await _session(logged_in, "其他窗口")
    image = _tiny_png()
    video = (Path(__file__).resolve().parents[1] / "fixtures" / "web-agent-1-frame.mp4").read_bytes()
    img = await _upload(logged_in, here, image, "image/png")
    clip = await _upload(logged_in, here, video, "video/mp4")
    assert img.status_code == clip.status_code == 200
    assert clip.json()["kind"] == "video"
    assert (await _upload(logged_in, here, image, "video/mp4")).status_code == 422
    assert (await _upload(logged_in, here, video, "image/png")).status_code == 422

    async def send(window, client_id):
        return await logged_in.client.post(f"/v1/sessions/{window}/turns", json={
            "client_turn_id": client_id, "text": "请一起看看这两个附件",
            "attachment_evidence_ids": [img.json()["evidence_id"], clip.json()["evidence_id"]],
        })

    assert (await send(there, "cross")).status_code == 404
    response = await send(here, "both")
    assert response.status_code == 200, response.text
    assert captured and [part.images[0].mime_type if part.images else part.videos[0].mime_type
                         for part in captured[-1]] == ["image/png", "video/mp4"]
    assert base64.b64decode(captured[-1][0].images[0].url.split(",")[1]) == image
    assert base64.b64decode(captured[-1][1].videos[0].url.split(",")[1]) == video
    history = (await logged_in.client.get(f"/v1/sessions/{here}/messages")).json()["messages"]
    assert [a["kind"] for a in history[0]["attachments"]] == ["image", "video"]
    assert "base64," not in response.text and "base64," not in str(history)

    # A retry recreates the loader from the saved input, not the current screen or the last upload.
    turn_id = history[0]["turn_id"]
    async with session_scope() as db:
        turn = await db.get(Turn, turn_id)
        turn.state = "failed"
    retry = await logged_in.client.post(f"/v1/turns/{turn_id}/retry")
    assert retry.status_code == 200, retry.text
    assert [p.images or p.videos for p in captured[-1]] == [p.images or p.videos for p in captured[-2]]
    before_revocation = loaders[-1]
    enabled.clear()
    assert (await send(here, "specialists")).status_code == 200
    assert captured[-1] == []

    withdrawn = await logged_in.client.put("/v1/consents", json={"scope": "media.inbound", "granted": False})
    assert withdrawn.status_code == 200
    assert await before_revocation() == []
