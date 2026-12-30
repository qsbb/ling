from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from ling import worker
from ling.application.action_tests import life
from ling.capabilities.voice_reply import VoiceReplyService
from ling.infra.db import session_scope
from ling.infra.models import Message, Operation, SpeechSynthesisJob
from ling.models.router import StreamOutcome
from ling.ports.config import RequestPolicy
from ling.ports.model import ModelChunk
from ling.ports.speech import AudioSpec, SpeechUsage, TtsChunk, TtsEnd, TtsStart
from tests.integration.test_activity_boundaries import _at, _choose_simulation, _seed_day, _tick
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.integration.test_voice_reply_acceptance import _create_and_login, _wav_bytes

pytestmark = pytest.mark.w0_web
URL = "/v1/action-tests"


async def run(env, feature, n=1, **params):
    response = await env.client.post(
        URL, json={"feature": feature, "request_id": f"{n:032x}", "confirmed": True, **params}
    )
    assert response.status_code == 200, response.text[:300]
    return response.json()


async def test_owner_only_and_confirmation(logged_in):
    env = logged_in
    response = await env.client.get(URL)
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert len(items) == 14 and "稍后回复" not in str(items)
    assert next(i for i in items if i["id"] == "image")["blocked"]
    assert (
        await env.client.post(
            URL, json={"request_id": "a" * 32, "feature": "tts", "confirmed": False}
        )
    ).status_code == 422
    assert (await run(env, "contact", target="not-a-real-window"))["status"] == "blocked"
    async with session_scope() as db:
        assert not await db.scalar(select(Operation.id).where(Operation.kind == "action_test"))
    await _create_and_login(env, role="admin")
    assert (await env.client.get(URL)).status_code == 403
    assert (await env.client.get(URL + "/failures")).status_code == 403
    assert (await env.client.get(URL + "/works")).status_code == 403
    assert (
        await env.client.post(
            URL, json={"feature": "tts", "request_id": "a" * 32, "confirmed": True}
        )
    ).status_code == 403


@pytest.mark.parametrize("path", ["action", "reply", "recovered"])
async def test_tts_provider_limit_is_enforced_without_publishing_partial_audio(logged_in, monkeypatch, path):
    from tests.integration.test_voice_reply_acceptance import (
        VOICE_PROVIDER,
        _completed_message,
        _event_text,
        _install_voice_runtime,
        _publish_voice_settings,
        _start_web_turn,
        _VoiceModelEndpoint,
        _VoiceTtsEndpoint,
    )

    monkeypatch.setitem(VOICE_PROVIDER, "timeout_seconds", 1)
    tts = _VoiceTtsEndpoint()
    model = _VoiceModelEndpoint("<<动作 {code} 语音>>\n合成尚未结束。")
    _install_voice_runtime(logged_in, monkeypatch, model, tts)
    await _publish_voice_settings(logged_in)

    async def slow(_body):
        if path == "recovered":
            from datetime import timedelta

            from ling.capabilities.voice_reply import recover_synthesis_jobs
            from ling.infra.models import utcnow

            async with session_scope() as db:
                assert await recover_synthesis_jobs(db, cutoff=utcnow() + timedelta(minutes=1)) == 1
        else:
            await asyncio.sleep(1.5)

    tts.on_request = slow
    if path != "reply":
        result = await run(logged_in, "tts")
        assert result["status"] == "unknown" and "audio" not in result
        assert (await run(logged_in, "tts"))["status"] == "unknown"
    else:
        _, events = await _start_web_turn(logged_in)
        message = _completed_message(events)
        assert message["speech_state"] == "failed" and not message["audio_asset_id"]
        assert "合成尚未结束" not in _event_text(events)
    assert len(tts.calls) == 1
    async with session_scope() as db:
        assert (await db.scalars(select(SpeechSynthesisJob.state))).one() == "uncertain"


async def test_voice_budget_replay_and_failed_count(logged_in, monkeypatch):
    calls = []

    class TTS:
        async def synthesize(self, request, *, call):
            calls.append(request.text)
            spec = AudioSpec("audio/wav", "wav", "pcm_s16le", 16000, 1)
            yield TtsStart(spec)
            yield TtsChunk(0, _wav_bytes() if len(calls) == 1 else b"broken")
            yield TtsEnd(spec, None, SpeechUsage())

    prepared = SimpleNamespace(
        provider=TTS(),
        request_policy=RequestPolicy(),
        voice=object(),
        model_id="voice",
        provider_id="speaker",
        daily_characters=2 * len("雨停了，我们出去走走吧。"),
        intent=SimpleNamespace(config_revision=1, voice_config_hash="hash"),
    )
    monkeypatch.setattr(VoiceReplyService, "prepare", AsyncMock(return_value=prepared))
    result = await run(logged_in, "tts")
    assert result["status"] == "ok", result
    assert base64.b64decode(result["audio"].split(",")[1]).startswith(b"RIFF")
    replay = await run(logged_in, "tts")
    assert replay["status"] == "ok" and "audio" not in replay
    assert (await run(logged_in, "tts", 2))["status"] == "failed"
    assert (await run(logged_in, "tts", 3))["status"] == "blocked"
    assert calls == ["雨停了，我们出去走走吧。"] * 2
    async with session_scope() as db:
        assert not await db.scalar(select(Message.id))
        assert sorted(await db.scalars(select(SpeechSynthesisJob.state))) == ["failed", "ready"]
    failures = (await logged_in.client.get(URL + "/failures")).json()
    assert len(failures["tts"]) == 1 and failures["tts"][0]["source"] == "功能测试"


@pytest.mark.parametrize(
    "change", ["missing", "replacement", "other_actor", "other_kind", "other_scope", "receipt"]
)
async def test_settlement_requires_original_reservation(logged_in, monkeypatch, change):
    from tests.integration.test_voice_reply_acceptance import (
        _install_voice_runtime,
        _publish_voice_settings,
        _VoiceModelEndpoint,
        _VoiceTtsEndpoint,
    )

    env = logged_in
    tts = _VoiceTtsEndpoint()
    _install_voice_runtime(env, monkeypatch, _VoiceModelEndpoint(""), tts)
    await _publish_voice_settings(env)

    async def during_synthesis(_body):
        async with session_scope() as db:
            rows = await db.scalars(select(Operation).where(Operation.kind == "action_test"))
            record = rows.one()
            if change in {"missing", "replacement"}:
                await db.delete(record)
                if change == "replacement":
                    await db.flush()
                    db.add(
                        Operation(
                            id=record.id,
                            actor_id=record.actor_id,
                            kind=record.kind,
                            payload=record.payload,
                            state="running",
                        )
                    )
            elif change == "other_scope":
                record.payload = {**record.payload, "scope": "changed"}
            elif change == "receipt":
                record.state, record.detail = "failed", "已核对失败"
            else:
                if change == "other_actor":
                    record.actor_id = "other"
                else:
                    record.kind = "other"
                record.state, record.detail = "ok", "另一项操作的回执"

    tts.on_request = during_synthesis
    result = await run(env, "tts")
    expected = "failed" if change == "receipt" else "unknown"
    assert result["status"] == expected and "audio" not in result
    readback = (await env.client.get(URL + f"/results/{1:032x}")).json()
    assert readback["status"] == expected
    assert "另一项操作的回执" not in str([result, readback])
    if change == "receipt":
        assert readback["summary"] == result["summary"] == "已核对失败"
    async with session_scope() as db:
        assert await db.scalar(select(SpeechSynthesisJob.state)) == "ready"
        if change in {"missing", "replacement", "other_scope"}:
            state = await db.scalar(select(Operation.state).where(Operation.kind == "action_test"))
            assert state == ("unknown" if change == "missing" else "running")
    assert (await run(env, "tts"))["status"] == expected
    assert len(tts.calls) == 1


async def prepare_slot(env, patch):
    await _seed_day()
    patch.setattr(worker, "get_settings", lambda: env.settings)
    await _tick(patch, 599)
    await _choose_simulation(env, _at(599))
    patch.setattr(life, "utcnow", lambda: _at(600))


async def test_writing_real_step_and_readback(logged_in, monkeypatch):
    env = logged_in
    await prepare_slot(env, monkeypatch)
    root = env.settings.data_dir / "actor-workspaces" / env.settings.actor_id
    root.mkdir(parents=True, exist_ok=True)
    text = "云" * 2450 + "尾声"
    calls = []
    choice = {"action": "save_work", "format": "md", "text": text}

    async def stream(config, *, messages, **kwargs):
        calls.append(json.loads(messages[-1].content))
        raw = json.dumps(choice, ensure_ascii=False)
        yield ModelChunk(delta=raw), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=raw)

    monkeypatch.setattr(env.app.state.router, "stream", stream)
    result = await run(env, "save_work")
    assert result["status"] == "ok", (result, calls)
    assert "写一篇短文" in calls[0]["此刻已有的意愿"]
    assert result["work"]["text"] == text
    assert (await env.client.get(URL + "/works")).json() == [result["work"]]
    assert (root / result["work"]["title"]).read_text() == text
    choice.update(text="不该写入")
    assert (await run(env, "creative_draft", 2))["status"] == "missed"
    assert len(list(root.iterdir())) == 1
    choice.clear()
    choice.update(action="open_work", file=result["work"]["title"])
    reread = await run(env, "open_work", 4)
    assert reread["work"]["text"] == text and "尾声" not in str(reread["output"])

    choice.clear()
    choice.update(
        action="creative_draft", kind="creative_sketch", caption="风", image_prompt="窗边的纸飞机"
    )
    draft = await run(env, "creative_draft", 3)
    assert draft["work"]["text"] == "风\n\n窗边的纸飞机"
    assert (await env.client.get("/v1/world/creative")).json()["drafts"][0]["caption"] == "风"


async def test_contact_test_explains_an_incomplete_generation_without_delivery(logged_in, monkeypatch, endpoint):
    from tests.integration.test_independent_activity import _base
    from tests.integration.test_proactive_dispatch_policy import _publish_dialogue
    from tests.integration.test_tools_turn_wiring import _bind_model

    transport, wid = await _base(logged_in, monkeypatch)
    await _bind_model(logged_in, enabled=False)
    await _publish_dialogue(logged_in, {"quiet_start_minute": 0, "quiet_end_minute": 0})
    before = len(transport.sent)
    endpoint.requests.clear()
    endpoint.script = [({"content": "我刚刚在想"}, "length")]
    items = (await logged_in.client.get(URL)).json()["items"]
    target = next(t for t in items[0]["choices"] if t["platform"] == "QQ" and wid[-8:] in t["label"])
    for _ in range(2):
        response = await run(logged_in, "contact", target=target["id"])
        assert response["status"] == "failed" and "未说完" in response["summary"], response
    assert len(endpoint.requests) == 1 and len(transport.sent) == before


async def test_contact_turn_delivery(logged_in, monkeypatch):
    from tests.integration.test_independent_activity import _base
    from tests.integration.test_independent_onebot import _consent
    from tests.integration.test_proactive_dispatch_policy import _publish_dialogue

    env = logged_in
    transport, window_id = await _base(env, monkeypatch)
    await _publish_dialogue(
        env, {"quiet_start_minute": 0, "quiet_end_minute": 0, "proactive_daily_limit": 5}
    )
    before = len(transport.sent)
    messages_seen = []

    async def stream(config, *, messages, **kwargs):
        messages_seen.extend(messages)
        yield ModelChunk(delta="想问问你今天怎么样？"), StreamOutcome()
        yield (
            ModelChunk(done=True, finish_reason="stop"),
            StreamOutcome(text="想问问你今天怎么样？"),
        )

    monkeypatch.setattr(env.app.state.router, "stream", stream)
    items = (await env.client.get(URL)).json()["items"]
    target = next(
        t for t in items[0]["choices"] if t["platform"] == "QQ" and window_id[-8:] in t["label"]
    )
    response = await run(env, "contact", target=target["id"])
    assert response["status"] == "ok", response
    assert len(transport.sent) == before + 1
    assert [m.role for m in messages_seen if "自己想现在立刻联系一下 ta" in m.content] == ["system"]
    replay = await run(env, "contact", target=target["id"])
    assert replay["status"] == "ok" and replay["summary"] == response["summary"]
    assert len(transport.sent) == before + 1
    assert (await env.client.get(URL + f"/results/{1:032x}")).json()["status"] == "ok"
    await _consent(env, "proactive_contact", granted=False)
    assert (await run(env, "contact", 2, target=target["id"]))["status"] == "blocked"
    assert len(transport.sent) == before + 1
    async with session_scope() as db:
        rows = list(await db.scalars(select(Message).where(Message.window_id == window_id)))
        assert [m.role for m in rows if m.text == "想问问你今天怎么样？"] == ["actor"]
        assert not any("立刻联系一下" in m.text for m in rows)


async def test_real_web_search_return_to_model_and_conversation(logged_in, monkeypatch, endpoint):
    from ling.capabilities import web_search
    from tests.integration.test_independent_onebot import _consent
    from tests.integration.test_proactive_dispatch_policy import _publish_dialogue
    from tests.integration.test_tool_activity import _turn, _window
    from tests.integration.test_tools_turn_wiring import _bind_model

    env = logged_in
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    await _bind_model(env, search_sources=("browser",))
    await _publish_dialogue(
        env, {"quiet_start_minute": 0, "quiet_end_minute": 0, "proactive_daily_limit": 5}
    )
    await _consent(env, "proactive_contact")
    wid = await _window(env)
    await _turn(env, wid)
    endpoint.requests.clear()
    endpoint.tool_name = "web_search"
    endpoint.arguments = {"source": "browser", "query": "显示器"}
    search = AsyncMock(
        return_value=[{"title": "刷新率", "url": "https://example.org/", "snippet": "实测页面短语"}]
    )
    monkeypatch.setattr(web_search, "search_browser", search)
    item = next(i for i in (await env.client.get(URL)).json()["items"] if i["id"] == "web")
    result = await run(env, "web", target=item["choices"][0]["id"])
    assert result["status"] == "ok", (result, len(endpoint.requests))
    search.assert_awaited_once_with("显示器")
    assert {"label": "查询词", "text": "显示器"} in result["output"]
    assert any(
        "实测页面短语" in o["text"]
        for o in result["output"]
        if o["label"] == "回传给模型的工具结果"
    )
    assert "实测页面短语" in str(result["output"])
    assert any(
        m["role"] == "tool" and "实测页面短语" in m["content"]
        for r in endpoint.requests
        for m in r["messages"]
    )
    async with session_scope() as db:
        assert await db.scalar(
            select(Message.id).where(
                Message.window_id == wid,
                Message.role == "actor",
                Message.text.contains("实测页面短语"),
            )
        )


async def test_life_search(logged_in, monkeypatch):
    from ling.capabilities import web_search
    from tests.integration.test_independent_public_search import PUBLIC, TOPIC

    env = logged_in
    await prepare_slot(env, monkeypatch)

    async def stream(config, *, messages, **kwargs):
        prompt = json.loads(messages[-1].content)
        response = {"query": TOPIC} if "日期" in prompt else PUBLIC
        yield (
            ModelChunk(delta=json.dumps(response), done=True, finish_reason="stop"),
            StreamOutcome(),
        )

    search = AsyncMock(return_value=[])
    monkeypatch.setattr(web_search, "search_browser", search)
    monkeypatch.setattr(env.app.state.router, "stream", stream)
    result = await run(env, "public_search")
    assert result["status"] == "ok", result
    search.assert_awaited_once_with(TOPIC)


async def test_writing_conditions_and_browse_distinguish_unconfigured_empty_and_unreadable(logged_in):
    env = logged_in
    directory = env.settings.data_dir / "actor-workspaces" / env.settings.actor_id
    async def blockers():
        return {item["id"]: item.get("blocked", "") for item in (await env.client.get(URL)).json()["items"]}

    blocked = await blockers()
    assert "尚未配置专属作品区" in blocked["save_work"] and "独处时段" in blocked["save_work"]
    assert "独处时段" in blocked["creative_draft"] and "作品区" not in blocked["creative_draft"]
    assert (await run(env, "save_work"))["summary"] == blocked["save_work"]
    assert "尚未配置专属作品区" in (await env.client.get(URL + "/works")).text
    assert not directory.exists()
    directory.mkdir(parents=True)
    assert (await env.client.get(URL + "/works")).json() == []
    assert "还没有旧作" in (await blockers())["open_work"]
    directory.rmdir()
    directory.write_text("not a directory")
    assert "无法读取" in (await env.client.get(URL + "/works")).text
    assert "无法读取" in (await blockers())["save_work"]


async def test_media_use_only_bundled_inputs_no_history_or_fallback(logged_in, endpoint, monkeypatch):
    from importlib.resources import files

    from ling.application.action_tests import media
    from ling.infra.models import MediaEvidenceRow
    from ling.settings.user_preferences import save_video_mode
    from tests.integration.test_tools_turn_wiring import _draft, _publish

    env = logged_in
    models = ["primary", "spare"]

    def advance(seconds):
        return asyncio.timeout(0 if seconds < 320 else seconds)

    monkeypatch.setattr(media, "asyncio", SimpleNamespace(**(vars(asyncio) | {"timeout": advance})))
    revision = await _draft(env, {
        "request_policy": {"timeout_seconds": 320},
        "providers": [{"provider_id": "fixture", "kind": "openai_compatible", "enabled": True,
                       "base_url": "https://model.example.test/v1", "models": [{"model_id": m} for m in models]}],
        "profiles": [{"profile": name, "provider_id": "fixture", "model_id": "primary",
                      "fallback_provider_id": "fixture", "fallback_model_id": "spare"}
                     for name in ("perception.vision", "perception.video")],
    })
    await _publish(env, revision)
    items = (await env.client.get(URL)).json()["items"]
    assert {i["id"] for i in items if i["id"] in {"vision", "video", "asr"} and "choices" not in i} == {
        "vision", "video", "asr"
    }
    assert (await run(env, "vision", target="private-upload"))["status"] == "blocked"
    assert not endpoint.requests
    samples = files("ling.application.action_tests").joinpath("samples")
    for index in (1, 2):
        result = await run(env, "vision", index)
        assert result["status"] == "ok" and not result["output"], result
        assert (await run(env, "vision", index))["status"] == "ok"
        assert (await env.client.get(URL + f"/results/{index:032x}")).json()["status"] == "ok"
        assert len(endpoint.requests) == index
        payload = endpoint.requests[-1]["messages"][-1]["content"]
        assert base64.b64decode(payload[-1]["image_url"]["url"].split(",")[1]) == samples.joinpath("box.png").read_bytes()
    frames = await run(env, "video", 3)
    assert frames["status"] == "ok", frames
    assert any(p["type"] == "image_url" and p["image_url"]["url"].startswith("data:image/jpeg;")
               for p in endpoint.requests[-1]["messages"][-1]["content"])
    async with session_scope() as db:
        await save_video_mode(db, subject_id=env.subject_id, raw="native")
    native = await run(env, "video", 4)
    assert native["status"] == "ok", native
    payload = endpoint.requests[-1]["messages"][-1]["content"]
    assert base64.b64decode(payload[-1]["video_url"]["url"].split(",")[1]) == samples.joinpath("box.mp4").read_bytes()
    endpoint.fail_request = 5
    failed = await run(env, "vision", 5)
    assert failed["status"] == "failed", failed
    assert [body["model"] for body in endpoint.requests] == ["primary"] * 5
    async with session_scope() as db:
        assert not await db.scalar(select(Message.id))
        assert not await db.scalar(select(MediaEvidenceRow.id))


@pytest.mark.parametrize("stage", ["before", "after"])
async def test_video_check_requires_current_slot(logged_in, endpoint, monkeypatch, stage):
    from ling.domains.media import slot
    from ling.domains.media.describe import VisualReader
    from tests.integration.test_tools_turn_wiring import _draft, _publish

    revision = await _draft(logged_in, {
        "providers": [{"provider_id": "fixture", "kind": "openai_compatible", "enabled": True,
                       "timeout_seconds": 510, "base_url": "https://model.example.test/v1",
                       "models": [{"model_id": "video"}]}],
        "profiles": [{"profile": "perception.video", "provider_id": "fixture", "model_id": "video"}],
    })
    await _publish(logged_in, revision)
    acquire = slot.acquire
    read = VisualReader.read_video
    handles = []

    async def observe(*args, **kwargs):
        outcome = await acquire(*args, **kwargs)
        assert kwargs.get("lease_seconds", 0) > 510
        handles.append(outcome.handle)
        return outcome

    async def interfere(*args, **kwargs):
        async def release():
            async with session_scope() as db:
                assert await slot.release(db, handles[0])

        if stage == "before":
            await release()
        result = await read(*args, **kwargs)
        if stage == "after":
            await release()
        return result

    monkeypatch.setattr(slot, "acquire", observe)
    monkeypatch.setattr(VisualReader, "read_video", interfere)
    result = await run(logged_in, "video")
    assert result["status"] == "unknown" and "占用" in result["summary"]
    assert len(endpoint.requests) == (0 if stage == "before" else 1)


async def test_unbound_vision_uses_web_speech_endpoint_only_when_empty(logged_in, endpoint, monkeypatch):
    from dataclasses import replace

    from ling.ports.config import ProfileBinding
    from ling.ports.model_routing import ModelRouting, SpeechChoice, SpeechGroup
    from ling.settings.service import ConfigService
    from tests.integration.test_tools_turn_wiring import _bind_model

    env = logged_in
    await _bind_model(env)
    original = ConfigService.effective
    overrides = {}
    routing = ModelRouting(
        scenes={"message": SpeechChoice(provider_id="fixture", model_id="scene")},
        groups=(SpeechGroup(endpoints=("message:web",), provider_id="fixture", model_id="web-only"),
                SpeechGroup(endpoints=("message:onebot:default",), provider_id="fixture", model_id="qq-only")),
    )

    async def configured(service):
        base = await original(service)
        return replace(base, test_mode=False, model_routing=routing, profiles={**base.profiles, **overrides})

    monkeypatch.setattr(ConfigService, "effective", configured)
    for index, feature in enumerate(("vision", "video"), 1):
        result = await run(env, feature, index)
        assert result["status"] == "ok", result
        assert endpoint.requests[-1]["model"] == "web-only"
        parts = endpoint.requests[-1]["messages"][-1]["content"]
        assert parts[-1]["type"] == ("video_url" if feature == "video" else "image_url")
    overrides["perception.vision"] = ProfileBinding("perception.vision", "", "", enabled=False)
    assert "停用" in (await run(env, "vision", 3))["summary"]
    overrides["perception.vision"] = ProfileBinding("perception.vision", "missing", "gone")
    assert (await run(env, "vision", 4))["status"] == "blocked"
    assert len(endpoint.requests) == 2


async def test_final_failures_window_and_source(logged_in):
    from datetime import timedelta

    from ling.infra.models import utcnow

    env = logged_in
    now = utcnow()
    async with session_scope() as db:
        for index, (kind, state, age) in enumerate(
            [
                ("activity_failure", "failed", 1),
                ("action_test", "failed", 4),
                ("action_test", "unknown", 1),
                ("action_test", "blocked", 1),
                ("action_test", "ok", 0),
                ("action_test", "failed", 25),
                ("action_test", "failed", 2),
            ]
        ):
            db.add(
                Operation(
                    id=f"fixture_{index}",
                    actor_id=env.settings.actor_id if index != 6 else "other",
                    kind=kind,
                    state=state,
                    updated_at=now - timedelta(hours=age),
                    payload={"feature": "save_work"},
                )
            )
    failures = (await env.client.get(URL + "/failures")).json()
    assert [x["source"] for x in failures["save_work"]] == ["日常", "功能测试"]


async def test_contact_without_a_window_stops_before_recipient_lookup(monkeypatch):
    from datetime import UTC, datetime

    from ling.kernel import continuity_sharing

    lookup = AsyncMock()
    monkeypatch.setattr(continuity_sharing, "original_expression_recipient", lookup)
    target = SimpleNamespace(reason_code="action_test", target_window_id=None, actor_id="actor", subject_id="subject")
    result = await continuity_sharing.share_decision(AsyncMock(), target, now=datetime.now(UTC))
    assert result and result.terminal and "原会话" in result.reason
    lookup.assert_not_awaited()


@pytest.mark.parametrize("interrupt", [False, True])
async def test_contact_voice_with_new_inbound(logged_in, monkeypatch, interrupt):
    from ling.domains.conversation.service import ConversationService
    from tests.integration.test_independent_onebot import _consent
    from tests.integration.test_proactive_dispatch_policy import _publish_dialogue
    from tests.integration.test_tool_activity import _window
    from tests.integration.test_voice_reply_acceptance import (
        _install_voice_runtime,
        _publish_voice_settings,
        _VoiceModelEndpoint,
        _VoiceTtsEndpoint,
    )

    env = logged_in
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    monkeypatch.setattr("ling.config.get_settings", lambda: env.settings)
    canonical = "雨停了，出去走一走吧。"
    model = _VoiceModelEndpoint(f"<<动作 {{code}} 语音>>\n{canonical}")
    tts = _VoiceTtsEndpoint()
    _install_voice_runtime(env, monkeypatch, model, tts)
    await _publish_voice_settings(env)
    await _publish_dialogue(
        env, {"quiet_start_minute": 0, "quiet_end_minute": 0, "proactive_daily_limit": 5}
    )
    await _consent(env, "proactive_contact")
    wid = await _window(env)

    async def inbound(body):
        async with session_scope() as db:
            await ConversationService(db).add_message(
                wid, role="user", text="我来了", sender_subject_id=env.subject_id
            )

    if interrupt:
        tts.on_request = inbound
    item = (await env.client.get(URL)).json()["items"][0]
    result = await run(env, "contact", target=item["choices"][0]["id"])
    assert len(tts.calls) == 1, result
    async with session_scope() as db:
        rows = list(
            await db.scalars(
                select(Message).where(Message.window_id == wid, Message.role == "actor")
            )
        )
        assert len(rows) == 1
        message = rows[0]
        if interrupt:
            assert result["status"] == "blocked", result
            assert not message.audio_asset_id and message.speech_delivery_state != "delivered"
        else:
            assert result["status"] == "ok", result
            assert (
                message.speech_delivery_state == "delivered"
                and message.audio_asset_id
                and message.text == canonical
            )


@pytest.mark.parametrize("expired", [False, True])
async def test_life_open_result(logged_in, monkeypatch, expired):
    from tests.integration.test_independent_reading import OPEN, PUBLIC, Loop

    env = logged_in
    await prepare_slot(env, monkeypatch)
    loop = Loop(env, None, monkeypatch)
    monkeypatch.setattr(env.app.state, "router", loop)
    loop.answer = PUBLIC
    search = await run(env, "public_search")
    assert search["status"] == "ok", search
    loop.answer = OPEN
    if expired:
        monkeypatch.setattr(life, "utcnow", lambda: _at(630))
    result = await run(env, "public_open", 2)
    if expired:
        assert result["status"] == "blocked" and not loop.materials
        assert [what for what, _ in loop.fetches] == ["search"]
        assert len(loop.decisions) == 1
        return
    assert result["status"] == "ok", result
    assert [what for what, _ in loop.fetches] == ["search", "page"]
    assert "吉他" in loop.materials[0]["外部正文"]
    assert "外部笔记" in str(result["output"])


async def test_knowledge_tool_audience_and_missed(logged_in, monkeypatch, endpoint):
    from ling.domains.conversation.service import ConversationService
    from tests.integration.test_independent_onebot import _consent
    from tests.integration.test_proactive_dispatch_policy import _publish_dialogue
    from tests.integration.test_tool_activity import _window
    from tests.integration.test_tools_turn_wiring import _add_knowledge, _bind_model

    env = logged_in
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    await _bind_model(env, enabled=True)
    await _publish_dialogue(
        env, {"quiet_start_minute": 0, "quiet_end_minute": 0, "proactive_daily_limit": 5}
    )
    await _consent(env, "proactive_contact")
    wid = await _window(env)
    await _add_knowledge("馆藏编号 K-197。", owner=env.subject_id)
    await _add_knowledge("别人的私有编号 K-198。", owner="other-subject")
    async with session_scope() as db:
        await ConversationService(db).add_message(
            wid, role="user", text="请帮我核对一下。", sender_subject_id=env.subject_id
        )
    item = next(i for i in (await env.client.get(URL)).json()["items"] if i["id"] == "knowledge")
    target = item["choices"][0]["id"]
    result = await run(env, "knowledge", target=target)
    assert result["status"] == "missed", result
    endpoint.requests.clear()
    endpoint.tool_name = "knowledge_search"
    endpoint.arguments = {"query": "orchidcatalog"}
    result = await run(env, "knowledge", 2, target=target)
    assert result["status"] == "ok", result
    assert "K-197" in str(result) and "K-198" not in str(result)
    async with session_scope() as db:
        rows = list(
            await db.scalars(
                select(Message).where(Message.window_id == wid, Message.role == "actor")
            )
        )
        assert len(rows) == 1 and "K-197" in rows[0].text


async def test_bundled_speech_real_file_protocol_and_billing(logged_in, monkeypatch):
    import httpx

    from ling.application.action_tests import media
    from ling.domains.speech.asr_providers import AsrBindingView
    from ling.infra.asr_jobs import AsrCallReservation, AsrJob
    from ling.models.siliconflow_asr import SiliconFlowAsr
    from tests.integration.test_tools_turn_wiring import _bind_model

    env = logged_in
    await _bind_model(env)
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={"text": "完全识别错了" if len(calls) == 1 else ""})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        provider = SiliconFlowAsr(provider_id="fixture", api_key="fixture", http=client)
        binding = AsrBindingView(provider=provider, ok=True, model_id="file-asr", provider_id="fixture",
                                 capabilities=provider.capabilities("file-asr"))
        monkeypatch.setattr(media, "build_asr_provider", AsyncMock(return_value=binding))
        result = await run(env, "asr")
        assert result["status"] == "ok" and "完全识别错了" not in str(result), result
        assert (await run(env, "asr", 2))["status"] == "failed"
    assert len(calls) == 2
    assert all(b"RIFF" in req.content and b"file-asr" in req.content for req in calls)
    async with session_scope() as db:
        jobs = list(await db.scalars(select(AsrJob)))
        assert len(jobs) == 2 and all(not job.text and job.submission == "suppressed" for job in jobs)
        assert len(list(await db.scalars(select(AsrCallReservation)))) == 2
        assert not await db.scalar(select(Message.id))


async def test_memory_visible_source(logged_in, monkeypatch, endpoint):
    from ling.capabilities.tools import MEMORY_SOURCE_TOOL_ID
    from ling.contracts.v1 import Origin, TurnState, Visibility
    from ling.domains.conversation.service import ConversationService
    from ling.domains.memory.service import MemoryService
    from tests.integration.test_independent_onebot import _consent
    from tests.integration.test_proactive_dispatch_policy import _publish_dialogue
    from tests.integration.test_tool_activity import _window
    from tests.integration.test_tools_turn_wiring import _bind_model

    env = logged_in
    monkeypatch.setenv("LING_RECALL_TIMEOUT_SECONDS", "30")
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    await _bind_model(env, enabled=True)
    await _publish_dialogue(
        env, {"quiet_start_minute": 0, "quiet_end_minute": 0, "proactive_daily_limit": 5}
    )
    await _consent(env, "proactive_contact")
    wid = await _window(env)
    async with session_scope() as db:
        c = ConversationService(db)
        turn = await c.create_turn(wid, client_turn_id="old-turn", config_revision=0)
        message = await c.add_message(
            wid, role="user", text="面试在岚桥公司，记得带本子。", turn_id=turn.id
        )
        await c.set_turn_state(turn.id, TurnState.completed)
        await c.save_summary(
            wid, summary="聊过周五的面试。", through_sequence=message.sequence, message_count=1
        )
        await MemoryService(db).record_episode(
            subject_id=env.subject_id,
            window_id=wid,
            summary="用户：周五有一场面试。",
            source_event_ids=[f"turn:{turn.id}"],
            turn_id=turn.id,
            visibility=Visibility.subject_private,
            origin=Origin.external_observation,
        )
        await c.add_message(
            wid, role="user", text="面试那家公司的名字是什么？", sender_subject_id=env.subject_id
        )
    endpoint.tool_name = MEMORY_SOURCE_TOOL_ID
    endpoint.arguments = {"ref": "m1"}
    item = next(i for i in (await env.client.get(URL)).json()["items"] if i["id"] == "memory")
    result = await run(env, "memory", target=item["choices"][0]["id"])
    assert result["status"] == "ok" and "岚桥" in str(result["output"]), result
