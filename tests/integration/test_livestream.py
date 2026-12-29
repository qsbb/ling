import io
import json
import wave
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, select

from ling import worker
from ling.capabilities.voice_reply import PreparedVoice, VoiceReplyService
from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.infra.models import (
    ActivityRow,
    ActorAccount,
    LiveSessionRow,
    MemoryRow,
    Operation,
    OutboxEvent,
    Window,
)
from ling.kernel.live.autonomy import consider_start
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from ling.ports.speech import (
    AudioSpec,
    ExpressionIntent,
    MiniMaxVoice,
    SpeechUsage,
    TtsChunk,
    TtsEnd,
    TtsStart,
)

TOKEN = "acceptance-stage-00000001"
SOURCE_TOKEN = "acceptance-source-000001"
ROOM_CONFIG = {"display_name": "直播验收", "room_id": "100200300", "stage_token": TOKEN}
CUSTOM = "/v1/settings/custom-connectors"
SOURCE = "/v1/custom/bili-live"
RUNS = "/v1/live/sessions"


def stage_body(run_id: str, **changes):
    return {"device_id": "device_acceptance", "session_id": run_id, "obs_active": False, **changes}


def comment(run_id: str, **changes):
    return {
        "session_id": run_id, "room_id": ROOM_CONFIG["room_id"],
        "event_id": "test-dm", "kind": "comment",
        "occurred_at": datetime.now(UTC).isoformat(),
        "sender": {"id": "first-id", "name": "同名观众"}, "text": "可以聊聊今天的配乐吗",
        **changes,
    }


def peer_client(env, *, headers=None):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=env.app, client=("127.0.0.1", 50999)),
        base_url="http://testserver", headers=headers,
    )


async def test_feature_enable_is_idempotent_and_ingress_is_bounded(logged_in):
    env = logged_in
    feature = "/v1/settings/live-features/bilibili/bili-live"
    for _ in range(2):
        response = await env.client.put(feature, json=ROOM_CONFIG)
        assert response.status_code == 200, response.text
        assert response.json()["account_prefix"] == "custom-http.bili-live"
    listed = await env.client.get(CUSTOM)
    assert len(listed.json()["connectors"]) == 1
    assert TOKEN not in listed.text
    opened = await env.client.post(RUNS, json={"connector_id": "bili-live", "mode": "preview"})
    assert opened.status_code == 201, opened.text
    run_id = opened.json()["id"]
    async with peer_client(env) as source:
        info = await source.get(f"{SOURCE}/session")
        assert info.json()["session_id"] == run_id
        first = await source.post(f"{SOURCE}/events", json=comment(run_id))
        assert first.json() == {"status": "accepted"}
        duplicate = await source.post(f"{SOURCE}/events", json=comment(run_id))
        assert duplicate.json() == {"status": "duplicate"}
        other_run = await source.post(f"{SOURCE}/events", json=comment("old_session"))
        assert other_run.json() == {"status": "other_session"}
        other_room = await source.post(f"{SOURCE}/events", json=comment(run_id, room_id="other"))
        assert other_room.status_code == 403
        expired = await source.post(f"{SOURCE}/events", json=comment(
            run_id, event_id="old", occurred_at=(datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
        ))
        assert expired.json() == {"status": "expired"}
        for ix in range(12):
            body = comment(run_id, event_id=f"spam-{ix}", text=f"直播测试 {ix}")
            assert (await source.post(f"{SOURCE}/events", json=body)).json()["status"] == "accepted"
        await source.post(f"{SOURCE}/events", json=comment(
            run_id, event_id="second", sender={"id": "second-id", "name": "同名观众"},
        ))
        await source.post(f"{SOURCE}/events", json=comment(run_id, event_id="join", kind="entrance"))
        current = (await env.client.get(f"{RUNS}/current")).json()["session"]
        assert current["pending_comments"] == 2
        assert current["counts"]["entrance"] == 1
        assert current["viewers"] == []
        async with session_scope() as db:
            assert await db.scalar(select(func.count()).select_from(ActorAccount)) == 0
        rejected = await source.post(f"{SOURCE}/events", json=comment(run_id), headers={"Via": "proxy"})
        assert rejected.status_code == 403
        configured = await env.client.put(feature, json={**ROOM_CONFIG, "enabled": False})
        assert configured.status_code == 200, configured.text
        disabled = await source.post(f"{SOURCE}/events", json=comment(run_id))
        assert disabled.status_code == 409


async def test_broadcast_waits_for_observed_platform_and_owned_obs(logged_in):
    env = logged_in
    configured = await env.client.put(
        f"{CUSTOM}/bili-live", json={**ROOM_CONFIG, "obs_control": True, "token": SOURCE_TOKEN},
    )
    assert configured.status_code == 200, configured.text
    opened = await env.client.post(RUNS, json={"connector_id": "bili-live", "mode": "broadcast"})
    assert opened.status_code == 201, opened.text
    run_id = opened.json()["id"]
    async with (
        peer_client(env, headers={"Authorization": f"Bearer {TOKEN}"}) as stage,
        peer_client(env, headers={"Authorization": f"Bearer {SOURCE_TOKEN}"}) as source,
    ):
        async def status(**changes):
            response = await stage.post(f"{SOURCE}/stage", json=stage_body(run_id, **changes))
            assert response.status_code == 200, response.text
            return response.json()["action"]

        async def public_state():
            return (await env.client.get(f"{RUNS}/current")).json()["session"]["state"]

        assert await status(obs_active=True) == "hold"
        assert await public_state() == "starting"
        assert await status() == "start"
        assert await status() == "hold"
        assert await status(obs_active=True, control="started") == "hold"
        assert await public_state() == "starting"
        async with session_scope() as db:
            assert await db.scalar(select(func.count()).select_from(ActivityRow)) == 0
        invalid_source = await stage.post(
            f"{SOURCE}/events", json=comment(run_id, kind="live_start"),
        )
        assert invalid_source.status_code == 403
        event = await source.post(
            f"{SOURCE}/events", json=comment(run_id, event_id="live-confirmed", kind="live_start"),
        )
        assert event.json() == {"status": "accepted"}
        assert await status(obs_active=False) == "hold"
        assert await public_state() == "starting"
        assert await status(obs_active=True) == "hold"
        assert await status(obs_active=True, control="started") == "ready"
        assert await public_state() == "live"
        event = await source.post(f"{SOURCE}/events", json=comment(run_id))
        assert event.json()["status"] == "accepted"
        assert await status(obs_active=True) == "ready"
        async with session_scope() as db:
            assert await db.scalar(select(func.count()).select_from(OutboxEvent).where(
                OutboxEvent.topic == "livestream.speech"
            )) == 1
        assert (await env.client.post(f"{RUNS}/{run_id}/stop")).status_code == 200
        disabled = await env.client.put(f"{CUSTOM}/bili-live", json={**ROOM_CONFIG, "enabled": False})
        assert disabled.status_code == 200, disabled.text
        assert (await source.get(f"{SOURCE}/session")).json()["session_id"] == run_id
        assert (await source.post(f"{SOURCE}/events", json=comment(run_id))).status_code == 409
        assert await status(obs_active=True) == "stop"
        assert await status(control="stopped") == "hold"
        assert await public_state() == "stopping"
        event = await source.post(
            f"{SOURCE}/events", json=comment(run_id, event_id="live-ended", kind="live_end"),
        )
        assert event.json() == {"status": "accepted"}
        assert await status() == "hold"
        assert await public_state() == "ended"


@pytest.mark.parametrize("choose_older", [False, True], ids=["current", "earlier_in_batch"])
async def test_only_played_viewers_belong_to_room_memory(logged_in, monkeypatch, choose_older):
    env = logged_in
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        stream.writeframes(b"\0\0" * 3200)
    wav = buffer.getvalue()
    spec = AudioSpec("audio/wav", "wav", "pcm_s16le", 16000, 1)
    prompts = []
    rules = []
    spoken = []

    class Provider:
        async def synthesize(self, request, *, call):
            spoken.append(request.text)
            yield TtsStart(spec)
            yield TtsChunk(0, wav)
            yield TtsEnd(spec, None, SpeechUsage(audio_seconds=0.2))

    async def prepare(_self, *_args, **_kwargs):
        return PreparedVoice(
            provider=Provider(), voice=MiniMaxVoice(voice_id="demo-voice"),
            intent=ExpressionIntent("voice", "model", 1),
            provider_id="demo", model_id="speech-demo",
        )

    class Router:
        async def stream(self, _effective, *, profile, messages):
            assert profile == "dialogue.fast"
            rules.append(messages[0].content)
            prompts.append(messages[-1].content)
            text = "谢谢你问起今天的配乐。"
            visible = json.loads(prompts[-1]).get("可看的弹幕", [])
            if choose_older and visible:
                # Two real account IDs post identical text, with the same displayed
                # name. Choosing position 2 must not save the newer participant.
                text = json.dumps({"reply_to": 2, "text": text}, ensure_ascii=False)
            yield ModelChunk(delta=text, done=True, finish_reason="stop"), StreamOutcome(text=text)

    async def no_router_refresh():
        pass

    monkeypatch.setattr(VoiceReplyService, "prepare", prepare)
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Router())
    monkeypatch.setattr(worker, "refresh_memory_router_if_stale", no_router_refresh)
    await activate_host(env.client)
    async with session_scope() as db:
        db.add(MemoryRow(
            id="private-sentinel", kind="episode", text="不得进直播模型的私聊哨兵",
            subject_id=env.subject_id, visibility="subject_private", origin="user_statement",
        ))
        await IdentityService(db).bind_account(
            subject_id=env.subject_id, connector_instance="onebot-demo",
            external_account_id="100200300", proof="admin",
        )

    configured = await env.client.put(f"{CUSTOM}/bili-live", json=ROOM_CONFIG)
    assert configured.status_code == 200

    async with (
        peer_client(env, headers={"Authorization": f"Bearer {TOKEN}"}) as stage,
        peer_client(env) as source,
    ):
        async def open_preview():
            out = await env.client.post(RUNS, json={"connector_id": "bili-live", "mode": "preview"})
            assert out.status_code == 201, out.text
            return out.json()["id"]

        async def tick(run_id: str, **changes):
            out = await stage.post(f"{SOURCE}/stage", json=stage_body(run_id, **changes))
            assert out.status_code == 200, out.text
            return out.json()

        async def reply(run_id: str, event: dict):
            received = await source.post(f"{SOURCE}/events", json=event)
            assert received.json()["status"] == "accepted"
            if choose_older and event["event_id"] == "test-dm":
                twin = {**event, "event_id": "later-twin", "sender": {"id": "other-id", "name": "同名观众"}}
                assert (await source.post(f"{SOURCE}/events", json=twin)).json()["status"] == "accepted"
            assert (await tick(run_id))["action"] == "ready"
            assert await worker.drain_outbox(only_topic="livestream.speech") == 1
            order = await tick(run_id)
            assert order["action"] == "speak", order
            assert order["text"] == spoken[-1]
            audio = await stage.get(f"{SOURCE}/stage/audio/{run_id}/{order['speech_id']}")
            assert audio.content == wav
            assert order["text"] == "谢谢你问起今天的配乐。"
            return order["speech_id"]

        run_id = await open_preview()
        for index in range(3):
            sample = await source.post(f"{SOURCE}/events", json=comment(
                run_id, event_id=f"digest-{index}", text="期待管弦乐主题",
                sender={"id": "digest-viewer", "name": "摘要测试观众"},
            ))
            assert sample.json()["status"] == "accepted"
        # Replace the viewer's pending slot while leaving their prior comments in the digest.
        await source.post(f"{SOURCE}/events", json=comment(
            run_id, event_id="digest-replacement", sender={"id": "digest-viewer"},
        ))
        speech_id = await reply(run_id, comment(run_id))
        public_prompt = json.loads(prompts[-1])
        assert "reply_to" in rules[-1] and "序号 1 的观众" in rules[-1]
        assert "只输出实际说的话" not in rules[-1] and rules[-1].count("跳过") == 1
        assert "期待管弦乐主题 ×3" in public_prompt["近期公开弹幕摘要"]
        assert public_prompt["我的名字"] == "雪松"
        assert "digest-viewer" not in prompts[-1]
        remember = f"{RUNS}/{run_id}/viewers"
        body = {"account_ref": "first-id", "note": "常问电影配乐", "merge_into": env.subject_id}
        assert (await env.client.put(remember, json=body)).status_code == 404
        await tick(run_id, playback={"speech_id": speech_id, "state": "completed"})
        saved = await env.client.put(remember, json=body)
        assert saved.status_code == 200, saved.text
        assert (await env.client.post(f"{RUNS}/{run_id}/stop")).status_code == 200
        await tick(run_id)
        second_run = await open_preview()
        assert second_run != run_id
        await reply(second_run, comment(second_run, event_id="back", sender={
            "id": "first-id", "name": "改名后的观众",
        }))
        assert "改名后的观众" in prompts[-1]
        assert "开口时直接输出说的话" in rules[-1] and "reply_to" not in rules[-1]
        assert rules[-1].count("跳过") == 1
        assert "近期公开弹幕摘要" not in json.loads(prompts[-1])
        assert "常问电影配乐" in prompts[-1]
        assert "喜欢分享电影配乐，语言简练" in prompts[-1]
        for private in ("不得进直播模型的私聊哨兵", "私密人设正文", "私密收藏", "私聊语气"):
            assert all(private not in prompt for prompt in prompts)
        async with session_scope() as db:
            account = await db.scalar(select(ActorAccount).where(
                ActorAccount.connector_instance == "custom-http.bili-live",
            ))
            assert account.external_account_id == "first-id"
            assert await IdentityService(db).canonical_subject(account.subject_id) == env.subject_id


async def activate_host(client):
    persona = await client.post("/v1/personas", json={
        "display_name": "雪松", "system_prompt": "私密人设正文", "traits": {"兴趣": "私密收藏"},
        "scenario_prompts": {"private": "私聊语气", "live": "喜欢分享电影配乐，语言简练"},
    })
    assert persona.is_success, persona.text
    pid = persona.json()["persona_id"]
    assert (await client.post(f"/v1/personas/{pid}/activate")).is_success
    return pid


async def test_autonomous_start_respects_decision_and_authorization(logged_in):
    env = logged_in
    pid = await activate_host(env.client)
    prompts = []
    now = datetime.now(UTC)

    def request_window(before, after):
        return {
            **ROOM_CONFIG, "obs_control": True, "public_topic": "今晚聊配乐",
            "autonomous_window": {"starts_at": before.isoformat(), "ends_at": after.isoformat()},
        }

    class Router:
        answer = "等待"

        async def stream(self, _effective, *, profile, messages, allow_fallback):
            assert profile == "life.action" and not allow_fallback
            prompts.append(json.loads(messages[-1].content))
            yield ModelChunk(delta=self.answer, done=True), SimpleNamespace(error=None)

    router = Router()
    async with peer_client(env, headers={"Authorization": f"Bearer {TOKEN}"}) as stage:
        async def status(**changes):
            response = await stage.post(f"{SOURCE}/stage", json=stage_body(None, **changes))
            assert response.status_code == 200, response.text
            return response.json()

        async def decide():
            async with session_scope() as db:
                row = await db.scalar(
                    select(OutboxEvent).where(OutboxEvent.topic == "livestream.decide")
                    .order_by(OutboxEvent.created_at.desc()).limit(1)
                )
                args = row.payload
            await consider_start(env.settings, router, **args)

        assert (await env.client.put(f"{CUSTOM}/bili-live", json=request_window(
            now + timedelta(minutes=2), now + timedelta(minutes=5),
        ))).status_code == 200
        assert (await status(broadcast_ready=True))["action"] == "hold"
        async with session_scope() as db:
            assert await db.scalar(select(func.count()).select_from(OutboxEvent).where(
                OutboxEvent.topic == "livestream.decide"
            )) == 0
        assert (await env.client.put(f"{CUSTOM}/bili-live", json=request_window(
            now - timedelta(minutes=1), now + timedelta(minutes=1),
        ))).status_code == 200
        assert (await status())["action"] == "prepare"
        assert (await status(broadcast_ready=True))["action"] == "hold"
        await decide()
        assert (await env.client.get(f"{RUNS}/current")).json()["session"] is None
        assert (await env.client.get(CUSTOM)).json()["connectors"][0]["autonomous_state"] == "wait"
        router.answer = "开播"
        assert (await status(broadcast_ready=True))["session_id"] is None
        assert (await env.client.put(f"{CUSTOM}/bili-live", json=request_window(
            now - timedelta(minutes=1), now + timedelta(minutes=2),
        ))).status_code == 200
        await status(broadcast_ready=True)
        await decide()
        state = (await env.client.get(f"{RUNS}/current")).json()["session"]
        assert state["state"] == "starting"
        assert prompts == [{
            "公开主题": "今晚聊配乐", "我的名字": "雪松", "公开表达": "喜欢分享电影配乐，语言简练",
        }] * 2
        async with session_scope() as db:
            run = await db.get(LiveSessionRow, state["id"])
            assert (await db.get(Window, run.window_id)).persona_id == pid
        assert datetime.fromisoformat(state["deadline_at"]) <= now + timedelta(minutes=2)
        assert (await status(session_id=state["id"], device_id="other_stage_device"))["action"] == "hold"
        assert (await status(session_id=state["id"]))["action"] == "start"


async def test_companion_joins_and_leaves_an_externally_owned_broadcast(logged_in):
    env = logged_in
    assert (await env.client.put(f"{CUSTOM}/bili-live", json=ROOM_CONFIG)).status_code == 200
    plan = {"role": "companion", "host_name": "小禾", "public_topic": "与小禾聊配乐"}
    response = await env.client.put("/v1/live/plans/bili-live", json=plan)
    assert response.status_code == 200, response.text
    current = (await env.client.get(f"{RUNS}/current")).json()
    assert current["navigation_visible"] and current["planned_connector_id"] == "bili-live"
    opened = await env.client.post(RUNS, json={"connector_id": "bili-live", "mode": "broadcast"})
    assert opened.status_code == 201, opened.text
    run_id = opened.json()["id"]
    assert opened.json()["role"] == "companion"
    async with (
        peer_client(env, headers={"Authorization": f"Bearer {TOKEN}"}) as stage,
        peer_client(env) as source,
    ):
        async def tick(**changes):
            status = stage_body(run_id, obs_active=True, attachment_id="external_output_1") | changes
            response = await stage.post(f"{SOURCE}/stage", json=status)
            assert response.status_code == 200, response.text
            return response.json()["action"]

        assert await tick() == "hold"
        live = await source.post(
            f"{SOURCE}/events", json=comment(run_id, event_id="platform-on", kind="live_start"),
        )
        assert live.json()["status"] == "accepted"
        assert await tick(attachment_id=None) == "hold"
        assert await tick() == "ready"
        assert (await source.post(f"{SOURCE}/events", json=comment(run_id))).json()["status"] == "accepted"
        assert await tick() == "ready"
        async with session_scope() as db:
            assert await db.scalar(select(func.count()).select_from(OutboxEvent)) == 0
        cue = f"{RUNS}/{run_id}/cue"
        assert (await source.post(cue, json={"text": "请接着聊配乐"})).status_code == 401
        assert (await env.client.post(cue, json={"text": "请接着聊配乐"})).status_code == 202
        assert (await env.client.post(cue, json={"text": "请接着聊配乐"})).status_code == 409
        assert await tick() == "ready"
        async with session_scope() as db:
            assert await db.scalar(select(func.count()).select_from(OutboxEvent).where(
                OutboxEvent.topic == "livestream.speech"
            )) == 1
        assert (await env.client.post(f"{RUNS}/{run_id}/stop")).status_code == 200
        assert await tick() == "detach"
        assert await tick(control="detached") == "hold"
        ended = (await env.client.get(f"{RUNS}/current")).json()["session"]
        assert ended["state"] == "ended" and ended["obs_active"] and ended["platform_live"]
        assert (await env.client.post(cue, json={"text": "请再聊一句"})).status_code == 409
        async with session_scope() as db:
            assert await db.scalar(select(func.count()).select_from(Operation)) == 0


async def test_plan_authorization_is_bound_to_the_observed_device_and_scene(logged_in):
    env = logged_in
    assert (await env.client.put(
        f"{CUSTOM}/bili-live", json={**ROOM_CONFIG, "obs_control": True},
    )).status_code == 200
    now = datetime.now(UTC)
    window = {
        "starts_at": (now - timedelta(minutes=1)).isoformat(),
        "ends_at": (now + timedelta(minutes=2)).isoformat(),
    }
    plan = "/v1/live/plans/bili-live"
    assert (await env.client.put(plan, json={"autonomous_window": window})).status_code == 409

    async with peer_client(env, headers={"Authorization": f"Bearer {TOKEN}"}) as stage:
        async def observe(scene, **changes):
            response = await stage.post(
                f"{SOURCE}/stage", json=stage_body(None, scene=scene, **changes),
            )
            assert response.status_code == 200, response.text
            return response.json()["action"]

        assert await observe("Studio 1") == "hold"
        configured = await env.client.put(plan, json={"autonomous_window": window})
        assert configured.status_code == 200, configured.text
        assert configured.json()["authorized_scene"] == "Studio 1"
        assert await observe("Studio 2", broadcast_ready=True) == "hold"
        assert await observe("Studio 1", device_id="not_the_stage", broadcast_ready=True) == "hold"
        async with session_scope() as db:
            assert await db.scalar(select(func.count()).select_from(OutboxEvent)) == 0
        assert await observe("Studio 1") == "prepare"
        assert await observe("Studio 1", broadcast_ready=True) == "hold"
        async with session_scope() as db:
            assert await db.scalar(select(func.count()).select_from(OutboxEvent).where(
                OutboxEvent.topic == "livestream.decide",
            )) == 1


@pytest.mark.parametrize("first", ["等待", "故障", "放弃", "取消", "换场", "到期", "持续失败", "急停", "换人"])
async def test_reconsider_start_only_in_current_authorization(logged_in, monkeypatch, first):
    from ling.kernel.live import autonomy
    from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry

    env = logged_in
    clock = datetime.now(UTC)
    monkeypatch.setattr(autonomy, "utcnow", lambda: clock)
    plan = "/v1/live/plans/bili-live"
    ends = clock + timedelta(minutes=10)
    window = {"starts_at": (clock - timedelta(minutes=1)).isoformat(), "ends_at": ends.isoformat()}
    assert (await env.client.put(
        f"{CUSTOM}/bili-live", json={**ROOM_CONFIG, "obs_control": True},
    )).status_code == 200

    async def offers():
        async with session_scope() as db:
            rows = await db.scalars(select(OutboxEvent).where(
                OutboxEvent.topic == "livestream.decide",
            ).order_by(OutboxEvent.created_at))
            return [r.payload for r in rows]

    calls = []
    stops = EmergencyStopRegistry(env.settings.data_dir / EMERGENCY_STOP_FILENAME)
    async with peer_client(env, headers={"Authorization": f"Bearer {TOKEN}"}) as stage:
        async def observe(scene="A"):
            response = await stage.post(f"{SOURCE}/stage", json=stage_body(None, scene=scene, broadcast_ready=True))
            assert response.status_code == 200
            return response.json()

        async def stream(*args, **kwargs):
            calls.append(1)
            if (first == "持续失败" and len(calls) <= 3) or (first == "故障" and len(calls) == 1):
                raise TimeoutError
            if first == "急停":
                stops.activate()
            if first == "换人" and len(calls) == 1:
                await activate_host(env.client)
            if first == "换场":
                await observe("B")
            if first == "取消":
                assert (await env.client.delete(plan)).is_success
            answer = first if len(calls) == 1 and first in {"等待", "放弃"} else "开播"
            yield ModelChunk(delta=answer, done=True, finish_reason="stop"), SimpleNamespace(error=None)

        async def decide(payload):
            await consider_start(env.settings, SimpleNamespace(stream=stream), **payload)

        await observe()
        assert (await env.client.put(plan, json={"autonomous_window": window})).is_success
        await observe()
        original, = await offers()
        if first == "到期":
            clock = ends
        try:
            await decide(original)
        finally:
            if first == "急停":
                stops.clear()
        assert (await env.client.get(f"{RUNS}/current")).json()["session"] is None
        if first == "到期":
            assert not calls
        elif first == "放弃":
            assert (await env.client.get(CUSTOM)).json()["connectors"][0]["autonomous_state"] == "declined"
        elif first in ("等待", "故障"):
            state = (await env.client.get(CUSTOM)).json()["connectors"][0]["autonomous_state"]
            assert state == ("wait" if first == "等待" else "unavailable")

        await observe()
        assert await offers() == [original]
        clock += autonomy.OFFER_TTL
        await observe("B")
        assert await offers() == [original]
        await observe()
        if first in ("放弃", "取消", "到期"):
            assert await offers() == [original]
            return
        _, second = await offers()
        await decide(original)
        assert len(calls) == 1
        if first == "持续失败":
            for count in (2, 3):
                await decide((await offers())[-1])
                await observe()
                assert len(calls) == len(await offers()) == count
                clock += autonomy.OFFER_TTL
                await observe()
            fourth = (await offers())[-1]
            await decide(fourth)
            await decide(fourth)
            assert len(calls) == len(await offers()) == 4
            assert (await env.client.get(f"{RUNS}/current")).json()["session"]["state"] == "starting"
            return
        if first in ("换场", "急停"):
            return
        await decide(second)
        await decide(second)
        assert len(calls) == 2
        opened = (await env.client.get(f"{RUNS}/current")).json()["session"]
        assert opened["state"] == "starting"


async def test_native_broadcast_requires_a_single_closed_tool():
    from ling.kernel.live.autonomy import _choose
    from ling.ports.model import ToolCall

    cfg = SimpleNamespace(dialogue=SimpleNamespace(tools_enabled=True))

    async def choice(*chunks):
        async def stream(*args, **kwargs):
            assert [s.name for s in kwargs["tools"]] == ["activity_start_live"]
            for chunk in chunks:
                yield chunk, SimpleNamespace(error=None)
        return await _choose(SimpleNamespace(stream=stream, native_tools_support=lambda *_: True), cfg, "配乐")

    proposal = ModelChunk(tool_call=ToolCall("abc", "activity_start_live", "{}"), tool_call_complete=True)
    closed = ModelChunk(done=True, finish_reason="tool_calls")
    assert await choice(proposal, closed) == "start"
    assert await choice(proposal) == "unavailable"
    assert await choice(proposal, proposal, closed) == "unavailable"
    assert await choice(proposal, closed, closed) == "unavailable"
    assert await choice(ModelChunk(delta="开播", done=True, finish_reason="stop")) == "unavailable"
    assert await choice(ModelChunk(delta="等待", done=True, finish_reason="stop")) == "wait"



def test_speech_skip_is_a_complete_marker():
    from ling.kernel.live.speech import is_speech_skip

    for marker in ("跳过", "「跳过」。", "“跳过。”", '"跳过".', "  跳过！"):
        assert is_speech_skip(marker)
    for sentence in ("不要跳过这段", "跳过这一段。", "他说「跳过」", "跳过？"):
        assert not is_speech_skip(sentence)
