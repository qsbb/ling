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
from ling.infra.models import MediaEvidenceRow, MessageAttachment, PromptSnapshot
from ling.kernel.autonomy import GROUP_CHOICE_PROMPT
from ling.models import openai_compatible
from tests.integration.model_actions import reply_for_menu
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
VIDEO = b"\x00\x00\x00\x18ftypisom" + b"synthetic-onebot-video"


async def prepare(env, monkeypatch, *, native=False, vision=True, vision_disabled=False):
    fake = FakeOneBot()
    connector = _install(env, fake)
    await _bind(env)
    await _grant_inbound(env)
    await _bind_model(env, native_tools=native, enabled=False)
    if not native:
        # Exercise the actual legacy text-only adapter contract, not the obsolete
        # provider metadata flag (which no longer withholds native tools).
        monkeypatch.setattr("ling.models.router.provider_native_tools_support", lambda _provider: False)

    profiles = [{"profile": profile, "provider_id": "fixture", "model_id": "fixture-chat"}
                for profile in ("dialogue.fast", "dialogue.group", "memory.extract")]
    if vision or vision_disabled:
        profiles.append({"profile": "perception.vision", "provider_id": "fixture", "model_id": "fixture-chat",
                         "enabled": not vision_disabled})
    await _publish(env, await _draft(env, {"test_mode": False, "profiles": profiles,
        "dialogue": {"inbound_merge_enabled": False, "private_may_stay_silent": False, "group_attention_deferred": False}}))
    calls, state = [], {"choice": True, "native": native, "group_respond": False, "sent": fake.sent}

    def handle(req):
        body = json.loads(req.content)
        if not native:
            assert not body.get("tools")
        messages = body["messages"]
        content = messages[-1]["content"]
        payloads = [(m, p) for m in messages if isinstance(m["content"], list)
                    for p in m["content"] if p.get("type") in ("image_url", "video_url")]
        if payloads:
            for msg, part in payloads:
                kind = part["type"]
                expected = VIDEO if kind == "video_url" else PNG
                assert msg["role"] == "user" and part[kind]["url"].endswith(base64.b64encode(expected).decode())
                calls.append(("vision" if len(messages) == 1 else "direct", kind))
            # 视觉专用请求只返回描述。群聊主对话要按本轮菜单输出，否则会触发补选。
            return _model_response({"content": reply_for_menu(DESC, messages)}, "stop")
        if messages[0]["role"] == "system" and messages[0]["content"].startswith(GROUP_CHOICE_PROMPT):
            # The decision to participate is independent of opening a picture.
            calls.append(("group_choice", content))
            speak = state["group_respond"]
            return _model_response({"content": json.dumps({
                "respond": speak, "action": "speak" if speak else "listen",
            })}, "stop")
        if "群通知" in messages[0]["content"]:
            calls.append(("notification", content))
            return _model_response({"content": '{"action":"look","index":1}'}, "stop")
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
        return (VIDEO, "application/octet-stream") if ref.endswith(".mp4") else (PNG, "image/png")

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
    other = await post(logged_in, 31777, pic("other-room.png"), message_type="group", sub_type="normal", group_id=int(GROUP))
    assert other["decision"] == "silence" and not other["delivered"]
    assert sum(k == "group_choice" for k, _ in calls) == 1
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


@pytest.mark.usefixtures("enabled_group_replies")
@pytest.mark.parametrize("kind,native,group", [
    ("image", False, False), ("video", False, False), ("image", True, False),
    ("video", True, True), ("image", False, True),
])
async def test_current_original_in_actual_dialogue_without_selector_or_specialist(
    logged_in, monkeypatch, endpoint, kind, native, group,
):
    calls, state = await prepare(logged_in, monkeypatch, native=native, vision=False)
    state["group_respond"] = group
    segment = pic() if kind == "image" else {"type": "video", "data": {"file": "clip.mp4"}}
    prefix = [{"type": "at", "data": {"qq": "10001"}}] if group else []
    group_args = {"message_type": "group", "group_id": int(GROUP), "sub_type": "normal"} if group else {}
    result = await post(logged_in, 31101, *prefix, segment, words("看看这个"), **group_args)
    assert sum(k == "group_choice" for k, _ in calls) == int(group and not native)
    assert [c for c in calls if c[0] == "direct"] == [("direct", kind + "_url")], (result, calls)
    assert not any(k in {"choose", "vision"} for k, _ in calls), calls
    assert len([c for c in calls if c[0] == "fetch"]) == 1
    async with session_scope() as db:
        snapshot = await db.scalar(select(PromptSnapshot).where(PromptSnapshot.turn_id == result["turn_id"]))
        assert snapshot and "base64," not in json.dumps(snapshot.payload)


async def test_explicit_disabled_vision_does_not_send_original(logged_in, monkeypatch, endpoint):
    calls, _ = await prepare(logged_in, monkeypatch, vision=False, vision_disabled=True)
    await post(logged_in, 31101, pic(), words("这是什么？"))
    assert not any(k in ("vision", "fetch", "direct") for k, _ in calls)
    assert any(k == "dialogue" and "vision_unavailable" in s for k, s in calls)


@pytest.mark.parametrize("native", [False, True])
async def test_only_selected_prior_original_reaches_same_dialogue(logged_in, monkeypatch, endpoint, native):
    calls, state = await prepare(logged_in, monkeypatch, native=native, vision=False)
    await post(logged_in, 31101, pic())
    calls.clear()
    state["choice"] = True
    await post(logged_in, 31103, {"type": "reply", "data": {"id": "31101"}}, words("这张呢？"))
    assert ("direct", "image_url") in calls and ("fetch", "photo.png") in calls, calls
    assert not any(k == "vision" for k, _ in calls)


async def _deferred_group(logged_in, monkeypatch, *, native):
    from ling import worker

    calls, state = await prepare(logged_in, monkeypatch, native=native, vision=False)
    await _publish(logged_in, await _draft(logged_in, {"dialogue": {"group_attention_deferred": True}}))
    connector = logged_in.app.state.onebot_connector

    async def window_connector(w):
        return connector

    async def receiver():
        return "10001"

    monkeypatch.setattr(worker, "_connector_for_window", window_connector)
    monkeypatch.setattr(connector, "verified_recovery_receiver", receiver)
    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)
    return calls, state


@pytest.mark.parametrize("position", ["visible", "next", "displaced"])
async def test_preselected_group_attachments_stay_on_the_decision_page(logged_in, monkeypatch, endpoint, position):
    from ling import worker
    from ling.capabilities.web_read import PublicWebPage
    from ling.domains.attention import DECISION_TEXT_LIMIT
    from ling.infra.models import Message

    calls, state = await _deferred_group(logged_in, monkeypatch, native=False)
    state["group_respond"] = True
    url = "https://events.example.test/meeting"
    fetched = []

    async def read_page(location):
        fetched.append(location)
        return PublicWebPage("活动", location, "测试页面正文", False)

    monkeypatch.setattr("ling.capabilities.web_read.read_public_page", read_page)
    send = partial(post, logged_in, message_type="group", sub_type="normal", group_id=int(GROUP))
    body = "看看这个链接 " + (url if position == "visible" else "甲" * DECISION_TEXT_LIMIT)
    assert (await send(31101, words(body), pic()))["decision"] == "deferred_attention"
    if position != "visible":
        if position == "displaced":
            # More bubbles than the QQ reader's default page size.
            for i in range(8):
                await send(31200 + i, words("稍后再说"))
        await send(31300, words("另一页 " + url), pic("later.png"))
    assert not calls
    await worker.handle_attention_tick({})
    assert [kind for kind, _ in calls].count("group_choice") == 1, calls
    assert [ref for kind, ref in calls if kind == "fetch"] == ["photo.png"], calls
    assert fetched == ([url] if position == "visible" else [])
    assert ("direct", "image_url") in calls
    assert any(item["action"] == "send_group_msg" for item in state["sent"])
    async with session_scope() as db:
        inputs = (await db.scalars(select(Message).where(Message.role == "user").order_by(Message.sequence))).all()
        assert len(inputs) == {"visible": 1, "next": 2, "displaced": 10}[position]
        assert inputs[0].attention_state == "seen"
        assert all(m.attention_state == "unseen" for m in inputs[1:])


async def test_deferred_group_turn_projects_admitted_image_not_a_stale_window_image(logged_in, monkeypatch, endpoint):
    from ling import worker

    calls, state = await _deferred_group(logged_in, monkeypatch, native=True)
    reply = await post(logged_in, 31101, pic(), message_type="group", sub_type="normal", group_id=int(GROUP))
    assert reply["decision"] == "deferred_attention" and not calls
    await worker.handle_attention_tick({})
    assert calls[0][0] == "notification" and "photo.png" not in calls[0][1]
    assert [c for c in calls if c[0] in {"direct", "vision"}] == [("direct", "image_url")], calls
    assert [c for c in calls if c[0] == "fetch"] == [("fetch", "photo.png")]
    sent = [item for item in state["sent"] if item["action"] in {"send_group_msg", "send_private_msg"}]
    assert [item["action"] for item in sent] == ["send_group_msg"]
    assert str(sent[0]["body"]["group_id"]) == str(GROUP)
    assert sent[0]["body"]["message"] == [{"type": "text", "data": {"text": DESC}}]
