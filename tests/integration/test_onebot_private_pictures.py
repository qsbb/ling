"""Real OneBot ingress and provider wire format; no network or personal chat data."""
from __future__ import annotations

import base64
import json
from functools import partial
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import MediaEvidenceRow, MessageAttachment
from ling.models import openai_compatible
from tests.integration.test_onebot_loop import (
    GROUP,
    FakeOneBot,
    _bind,
    _event_body,
    _grant_inbound,
    _install,
    _post,
)
from tests.integration.test_tools_turn_wiring import _bind_model, _draft, _model_response, _publish
from tests.integration.test_tools_turn_wiring import endpoint as endpoint  # noqa: F401

pytestmark = pytest.mark.w0_web
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+yh1sAAAAASUVORK5CYII=")
DESC = "测试图片里是一盏蓝色台灯"


async def prepare(env, monkeypatch, *, native=False, vision=True):
    fake = FakeOneBot()
    connector = _install(env, fake)
    await _bind(env)
    await _grant_inbound(env)
    await _bind_model(env, native_tools=native, enabled=False)
    profiles = [{"profile": profile, "provider_id": "fixture", "model_id": "fixture-chat"}
                for profile in ("dialogue.fast", "dialogue.group", "memory.extract")]
    if vision:
        profiles.append({"profile": "perception.vision", "provider_id": "fixture", "model_id": "fixture-chat"})
    await _publish(env, await _draft(env, {"test_mode": False, "profiles": profiles,
        "dialogue": {"inbound_merge_enabled": False, "private_may_stay_silent": False}}))
    calls, state = [], {"choice": True, "native": native}

    def handle(req):
        body = json.loads(req.content)
        messages = body["messages"]
        content = messages[-1]["content"]
        if isinstance(content, list) and any(p.get("type") == "image_url" for p in content):
            assert any(p.get("image_url", {}).get("url", "").endswith(base64.b64encode(PNG).decode()) for p in content)
            calls.append(("vision", "bytes"))
            return _model_response({"content": DESC}, "stop")
        if "独立决定要不要打开哪一张" in messages[0]["content"]:
            calls.append(("choose", content))
            return _model_response({"content": '{"open":1}' if state["choice"] else "{}"}, "stop")
        whole = json.dumps(messages, ensure_ascii=False)
        calls.append(("dialogue", whole))
        if state["native"] and "tools" in body and not any(m["role"] == "tool" for m in messages):
            return _model_response({"tool_calls": [{"index": 0, "id": "look", "type": "function", "function": {
                "name": "qq_open", "arguments": '{"message_id":"31101","item_number":1}',
            }}]}, "tool_calls")
        return _model_response({"content": "看见蓝色台灯了。" if DESC in whole else "收到了。"}, "stop")

    original = httpx.AsyncClient
    monkeypatch.setattr(openai_compatible, "httpx", SimpleNamespace(**(vars(httpx) | {
        "AsyncClient": partial(original, transport=httpx.MockTransport(handle)),
    })))

    async def fetch(ref):
        calls.append(("fetch", ref))
        return PNG, "image/png"

    monkeypatch.setattr(connector, "fetch_media", fetch)
    return calls, state


def pic(ref="photo.png"):
    return {"type": "image", "data": {"file": ref}}


def words(s):
    return {"type": "text", "data": {"text": s}}


async def post(env, mid, *parts, **kwargs):
    res = await _post(env, _event_body(message_id=mid, message=list(parts), raw_message="", **kwargs))
    assert res.json().get("accepted"), res.text
    return res.json()


@pytest.mark.parametrize("native", [False, True])
async def test_image_without_caption_can_be_opened_in_private_turn(logged_in, monkeypatch, endpoint, native):
    calls, _ = await prepare(logged_in, monkeypatch, native=native)
    result = await post(logged_in, 31101, pic())
    assert result.get("delivered"), (result, calls)
    assert [c for c in calls if c[0] == "fetch"] == [("fetch", "photo.png")], calls
    assert len([c for c in calls if c[0] == "vision"]) == 1
    assert any(k == "dialogue" and DESC in s for k, s in calls)


async def test_later_unquoted_or_quoted_question_reads_own_description_not_another_room(
    logged_in, monkeypatch, endpoint,
):
    calls, state = await prepare(logged_in, monkeypatch)
    state["choice"] = False
    await post(logged_in, 31101, pic())
    assert not any(k in ("vision", "fetch") for k, _ in calls)
    async with session_scope() as db:
        item = (await db.scalars(select(MessageAttachment))).one()
        original = await db.get_one(MediaEvidenceRow, item.evidence_id)
        original.description, original.description_origin = DESC, "model_inference"
    await post(logged_in, 31777, pic("other-room.png"), message_type="group", sub_type="normal", group_id=int(GROUP))
    state["choice"] = True
    calls.clear()
    await post(logged_in, 31102, words("刚才那张图画的什么？"))
    assert any(k == "dialogue" and DESC in s and "selected_message" in s for k, s in calls), calls
    assert not any("31777" in s for k, s in calls if k == "choose")
    assert not any(k in ("vision", "fetch") for k, _ in calls)
    calls.clear()
    await post(logged_in, 31103, {"type": "reply", "data": {"id": "31101"}}, words("这张呢？"))
    assert any(k == "dialogue" and DESC in s and "selected_message" in s for k, s in calls), calls
    assert not any(k in ("vision", "fetch") for k, _ in calls)


async def test_unconfigured_vision_receipt_is_not_a_successful_read(logged_in, monkeypatch, endpoint):
    calls, _ = await prepare(logged_in, monkeypatch, vision=False)
    await post(logged_in, 31101, pic(), words("这是什么？"))
    assert not any(k in ("vision", "fetch") for k, _ in calls)
    assert any(k == "dialogue" and "vision_unavailable" in s and DESC not in s for k, s in calls), calls
