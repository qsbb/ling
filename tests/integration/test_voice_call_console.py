"""Use the shipping browser client, PostgreSQL, loopback media and a local duplex speech service."""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from ling.infra.db import session_scope
from ling.infra.models import OutboxEvent
from ling.infra.voice_calls import CallOutput, VoiceCall
from ling.kernel.self_recall import RECALL_PROMPT
from ling.models import bailian_call as ba
from ling.ports.model import ModelChunk
from ling.voice_calls import decisions, timing
from tests.integration.test_universal_links import serving
from tests.integration.test_voice_call_live import history
from tests.integration.voice_call_support import BASE, create_call_persona
from tests.regression.chat_fixture import ReplyProvider, install_provider, new_window

pytestmark = pytest.mark.w0_web
ROOT = Path(__file__).resolve().parents[2]
CONSOLE = ROOT / "clients" / "web-console"
DRIVER = ROOT / "tests" / "fixtures" / "voice_calls" / "console.cjs"


@pytest.fixture(autouse=True)
def built_console(tmp_path, monkeypatch):
    vite = CONSOLE / "node_modules/vite/bin/vite.js"
    if (
        not shutil.which("node")
        or not vite.is_file()
        or not (CONSOLE / "node_modules/playwright").exists()
    ):
        pytest.skip("requires Vite, Playwright and Chromium")
    dist = tmp_path / "web"
    subprocess.run(
        ["node", str(vite), "build", "--outDir", str(dist)], cwd=CONSOLE, check=True, timeout=180
    )
    monkeypatch.setenv("LING_WEB_DIST", str(dist))


async def test_private_phone_conversation_with_real_console(logged_in, monkeypatch):
    env = logged_in
    await create_call_persona(env)
    wid = await new_window(env, title="周末安排")
    answers = ["去河边吧。", "下午两点。"]
    requests = []
    timings = []
    emit = timing.emit_event

    def record(*args, **kwargs):
        assert kwargs["event_name"] == "voice_call_output"
        timings.append(kwargs["attributes"])
        emit(*args, **kwargs)

    monkeypatch.setattr(timing, "emit_event", record)

    async def script(request):
        system = request.messages[0].content
        if system.startswith(decisions.OPEN):
            text = '{"act":"accept"}'
        elif system.startswith(decisions.LISTEN):
            text = '{"act":"submit"}'
        elif system.startswith(RECALL_PROMPT):
            text = '{"action":"continue"}'
        else:
            requests.append(str([m.content for m in request.messages]))
            text = answers[len(requests) - 1]
        yield ModelChunk(delta=text)
        yield ModelChunk(done=True, finish_reason="stop")

    install_provider(env, ReplyProvider(script))
    verified = []
    spoken = []
    frames = []

    async def verify(self, url, *, headers, json):
        assert url == BASE + "/api/v1/services/audio/tts/customization"
        assert headers == {"Authorization": "Bearer sample-credentials"}
        assert json["input"] == {"action": "query_voice", "voice_id": "sample-voice"}
        verified.append(True)
        return httpx.Response(
            200,
            json={
                "output": {
                    "voice_id": "sample-voice",
                    "target_model": ba.TTS_MODEL,
                    "status": "OK",
                    "gmt_modified": "v1",
                }
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", verify)

    async def speech(ws):
        mode = task = ""

        async def emit(event, **payload):
            await ws.send(
                json.dumps({"header": {"event": event, "task_id": task}, "payload": payload})
            )

        async for raw in ws:
            if isinstance(raw, bytes):
                assert mode == "asr" and len(raw) == 640
                frames.append(len(raw))
                if len(frames) in (3, 12):
                    final = len(frames) == 12
                    await emit(
                        "result-generated",
                        output={
                            "sentence": {
                                "sentence_id": 0,
                                "sentence_end": final,
                                "text": "周日去哪里" if final else "周四去哪里",
                                "begin_time": 0,
                                "end_time": len(frames) * 20,
                            }
                        },
                    )
                continue
            message = json.loads(raw)
            header, payload = message["header"], message["payload"]
            if header["action"] == "run-task":
                task = header["task_id"]
                mode = payload["task"]
                if mode == "tts":
                    assert payload["parameters"]["voice"] == "sample-voice"
                    assert payload["model"] == ba.TTS_MODEL
                else:
                    assert mode == "asr" and payload["model"] == ba.ASR_MODEL
                await emit("task-started")
            elif header["action"] == "continue-task":
                assert mode == "tts" and task == header["task_id"]
                spoken.append(payload["input"]["text"])
            else:
                assert header["action"] == "finish-task" and task == header["task_id"]
                if mode == "tts":
                    await ws.send(bytes(201))
                    await ws.send(bytes(9399))
                    await emit("task-finished", usage={"input_tokens": 3, "output_tokens": 7})
                else:
                    await emit("task-finished", usage={"duration": 1})
                    return

    async with serve(speech, "127.0.0.1", 0) as upstream, serving(env.app) as host:

        async def local(url, **kwargs):
            assert url == "wss://" + BASE[8:] + "/api-ws/v1/inference"
            assert kwargs["additional_headers"] == {"Authorization": "Bearer sample-credentials"}
            return await connect(
                f"ws://127.0.0.1:{upstream.sockets[0].getsockname()[1]}", proxy=None, **kwargs
            )

        monkeypatch.setattr(ba, "Direct", local)
        proc = await asyncio.create_subprocess_exec("node", str(DRIVER), f"http://{host}/", wid)
        try:
            assert await asyncio.wait_for(proc.wait(), timeout=100) == 0
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
    assert len(verified) >= 3 and len(frames) >= 12
    assert [entry["source"] for entry in timings] == ["preview", "asr", "text"]
    for entry in timings:
        assert entry["endpoint"] == "web" and entry["outcome"] == "completed"
        stages = [
            "playable_ms",
            "synthesis_ms",
            "first_pcm_ms",
            "first_send_ms",
            "first_progress_ms",
            "duration_ms",
        ]
        if entry["source"] != "preview":
            stages.insert(0, "submit_ms")
        if entry["source"] == "asr":
            stages.insert(0, "decision_ms")
        values = [entry[stage] for stage in stages]
        assert values == sorted(values) and min(values) >= 0
        metadata = {"endpoint", "outcome", "source"}
        if entry["source"] != "preview":
            metadata.add("turn_id")
        assert set(entry) == metadata | set(stages)
    assert spoken == ["我在听呢，慢慢说。", *answers]
    assert "周日去哪里" in requests[0] and "周四去哪里" not in repr(requests)
    assert "去河边吧" in requests[1] and "那几点出发" in requests[1]
    assert await history(wid) == [
        ("user", "周日去哪里"),
        ("actor", answers[0]),
        ("user", "那几点出发？"),
        ("actor", answers[1]),
    ]
    async with session_scope() as db:
        calls = list(await db.scalars(select(VoiceCall).order_by(VoiceCall.created_at)))
        assert [(c.purpose, c.reason, c.tts_tokens) for c in calls] == [
            ("preview", "completed", 10),
            ("call", "hangup", 20),
        ]
        assert calls[1].asr_seconds == 1
        outputs = list(await db.scalars(select(CallOutput)))
        assert len(outputs) == 3 and all(not r.sealed_prefix for r in outputs)
        assert sum(bool(r.message_id) for r in outputs) == 2
        topics = await db.scalars(select(OutboxEvent).where(OutboxEvent.topic == "memory.extract"))
        assert sorted(e.payload["actor_text"] for e in topics) == sorted(answers)
