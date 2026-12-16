"""Separate private portrait storage and explicit image-provider handoff."""
import base64
import io
import json
from datetime import timedelta

import httpx
import pytest
from PIL import Image, PngImagePlugin
from sqlalchemy import select

from ling.api.routes import persona_appearance
from ling.infra.db import session_scope
from ling.infra.models import PersonaAppearanceRow, User, utcnow

pytestmark = pytest.mark.w0_web
BASE = "/v1/personas/"
CLOTHES = "/v1/world/wardrobe"
CREATIVE = "/v1/world/creative"


def _image(colour):
    data = io.BytesIO()
    meta = PngImagePlugin.PngInfo()
    meta.add_text("comment", "private-metadata")
    Image.new("RGB", (4, 5), colour).save(data, format="PNG", pnginfo=meta)
    return "data:image/png;base64," + base64.b64encode(data.getvalue()).decode()


async def _person(client, name, colour):
    response = await client.post("/v1/personas", json={"display_name": name, "system_prompt": "测试"})
    pid = response.json()["persona_id"]
    url = BASE + pid + "/appearance"
    body = {"revision": 0, "character_prompt": name + "-portrait", "reference_image": _image(colour)}
    saved = await client.put(url, json=body)
    assert saved.status_code == 200, saved.text
    assert (await client.get(url)).json() == saved.json()
    assert (await client.put(url, json=body)).status_code == 409
    assert "portrait" not in (await client.get(BASE + pid)).text
    assert (await client.put(CLOTHES + "/one", params={"persona_id": pid}, json={
        "name": name, "description_zh": "外套", "prompt_tags_en": name + "-coat",
    })).status_code == 200
    wardrobe = (await client.get(CLOTHES, params={"persona_id": pid})).json()
    assert not wardrobe["today"] and [item["name"] for item in wardrobe["items"]] == [name]
    body = {"date": wardrobe["date"], "outfit_id": "one"}
    assert (await client.put(BASE + pid + "/today-outfit", json=body)).json()["today"]["name"] == name
    return pid


async def _provider(env):
    client = env.client
    configured = await client.put("/v1/settings/draft", json={
        "test_mode": False,
        "providers": [{"provider_id": "art", "kind": "openai_compatible",
                       "base_url": "https://example.test/v1", "models": [{"model_id": "paint"}]}],
        "profiles": [{"profile": profile, "provider_id": "art", "model_id": "paint"}
                     for profile in ("dialogue.fast", "dialogue.group", "memory.extract")],
    })
    assert configured.status_code == 200, configured.text
    published = await client.post("/v1/settings/publish", json={"revision": configured.json()["revision"]})
    assert published.status_code == 200
    sent = []

    def transport(request):
        sent.append(request)
        return httpx.Response(200, json={"data": [{"url": "https://example.test/output.png"}]})

    env.app.state.creative_image_transport = httpx.MockTransport(transport)
    return sent


async def _draft(client):
    response = await client.post(CREATIVE, json={
        "kind": "creative_sketch", "image_prompt": "a landscape", "caption": "水彩",
    })
    return CREATIVE + "/" + response.json()["draft"]["draft_id"] + "/generate"


async def test_actual_provider_receives_only_requested_identity_and_outfit(logged_in):
    client = logged_in.client
    sent = await _provider(logged_in)
    one = await _person(client, "amber", "orange")
    two = await _person(client, "indigo", "blue")
    assert not sent
    assert (await client.post(BASE + one + "/activate")).status_code == 200
    active = (await client.get(CLOTHES)).json()
    assert active["today"]["name"] == "amber"
    version = (await client.get("/v1/settings/config")).json()["revision"]
    options = {"config_revision": version, "signature": active["signature"], "use_prompt": True, "use_reference": True, "use_outfit": True}
    body = {"targets": [{"provider_id": "art", "model_id": "paint"}], "appearance": options}
    url = await _draft(client)
    assert (await client.post(BASE + two + "/activate")).status_code == 200
    options["config_revision"] = (await client.get("/v1/settings/config")).json()["revision"]
    assert (await client.post(url, json=body)).status_code == 409
    assert not sent
    active = (await client.get(CLOTHES)).json()
    assert active["persona_id"] == two and active["today"]["name"] == "indigo"
    options["signature"] = active["signature"]
    current_revision = options.pop("config_revision")
    assert (await client.post(url, json=body)).status_code == 409
    options["config_revision"] = version
    assert (await client.post(url, json=body)).status_code == 409
    assert not sent
    options["config_revision"] = current_revision
    generated = await client.post(url, json=body)
    assert generated.status_code == 200, generated.text
    assert "indigo-portrait" not in generated.text
    assert (await client.post(url, json=body)).status_code == 409
    edit, = sent
    assert edit.url.path == "/v1/images/edits"
    png = base64.b64decode((await client.get(BASE + two + "/appearance")).json()["reference_image"].split(",")[1])
    assert png in edit.content and b"private-metadata" not in png
    assert Image.open(io.BytesIO(png)).getpixel((0, 0))[:3] == (0, 0, 255)
    assert b"indigo-portrait" in edit.content and b"indigo-coat" in edit.content and b"amber" not in edit.content
    options["use_reference"] = False
    options["use_outfit"] = False
    assert (await client.post(await _draft(client), json=body)).status_code == 200
    assert sent[-1].url.path == "/v1/images/generations"
    assert "indigo-portrait" in json.loads(sent[-1].content)["prompt"] and b"coat" not in sent[-1].content
    options.clear()
    assert (await client.post(await _draft(client), json=body)).status_code == 200
    assert json.loads(sent[-1].content)["prompt"] == "a landscape"
    legacy = await client.post(await _draft(client), json={"targets": body["targets"]})
    assert legacy.status_code == 200 and "indigo-coat" in json.loads(sent[-1].content)["prompt"]
    assert "indigo-coat" not in legacy.text
    async with session_scope() as db:
        (await db.scalar(select(User).where(User.subject_id == logged_in.subject_id))).role = "member"
    assert (await client.get(BASE + two + "/appearance")).status_code == 403
    assert (await client.get(CLOTHES)).status_code == 403
    assert len((await client.get(CREATIVE)).json()["drafts"]) == 1


async def test_reference_revocation_deleted_outfit_and_day_change_are_not_silent_fallbacks(logged_in, monkeypatch):
    client = logged_in.client
    sent = await _provider(logged_in)
    pid = await _person(client, "amber", "orange")
    assert (await client.post(BASE + pid + "/activate")).status_code == 200
    before = (await client.get(CLOTHES)).json()
    version = (await client.get("/v1/settings/config")).json()["revision"]
    url = await _draft(client)
    body = {"targets": [{"provider_id": "art", "model_id": "paint"}],
            "appearance": {"config_revision": version, "signature": before["signature"], "use_reference": True}}
    look = BASE + pid + "/appearance"
    update = {"revision": 1, "character_prompt": "portrait", "reference_image": "data:image/png;base64,AA=="}
    assert (await client.put(look, json=update)).status_code == 422
    update["reference_image"] = None
    assert (await client.put(look, json=update)).json()["reference_image"] is None
    assert (await client.post(url, json=body)).status_code == 409
    now = utcnow()
    with monkeypatch.context() as patch:
        patch.setattr(persona_appearance, "utcnow", lambda: now + timedelta(days=1))
        assert (await client.get(CLOTHES)).json()["today"] is None
        yesterday = {"date": before["date"], "outfit_id": "one"}
        assert (await client.put(BASE + pid + "/today-outfit", json=yesterday)).status_code == 409
    latest = (await client.get(CLOTHES)).json()
    assert latest["today"]["name"] == "amber"
    assert (await client.delete(CLOTHES + "/one", params={"persona_id": pid})).status_code == 200
    assert (await client.get(CLOTHES)).json()["today"] is None
    body["appearance"] = {"config_revision": version, "signature": latest["signature"], "use_outfit": True}
    assert (await client.post(url, json=body)).status_code == 409
    assert not sent
    other = await _person(client, "indigo", "blue")
    assert (await client.delete(BASE + other)).status_code in {200, 204}
    async with session_scope() as db:
        assert await db.get(PersonaAppearanceRow, other) is None
        assert await db.get(PersonaAppearanceRow, pid) is not None
