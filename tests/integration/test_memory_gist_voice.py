"""An authorized model call does not grant future synthesis or voice playback."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import update

from ling.domains.speech.orchestration import SpeechOrchestrator
from ling.infra.db import session_scope
from ling.infra.models import Message
from tests.integration.conftest import TestEnv, read_sse
from tests.integration.test_memory_gists import RAW, start
from tests.integration.test_memory_policy import _publish
from tests.integration.test_voice_reply_acceptance import (
    _completed_message,
    _install_voice_runtime,
    _publish_voice_settings,
    _VoiceModelEndpoint,
    _VoiceTtsEndpoint,
)

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("withdraw", ["never", "reserved", "submitted"])
async def test_voice_request_checks_the_source_at_each_boundary(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, withdraw: str,
) -> None:
    window = await start(logged_in)
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.window_id == window).values(
            created_at=Message.created_at - timedelta(days=7),
        ))
    model = _VoiceModelEndpoint("<<动作 {code} 语音>>\n" + RAW)
    tts = _VoiceTtsEndpoint()
    _install_voice_runtime(logged_in, monkeypatch, model, tts)
    await _publish_voice_settings(logged_in)
    claim = SpeechOrchestrator._claim
    reservations = []

    async def revoke(_):
        await _publish(logged_in, {"memory": {"max_injected_memories": 0}})

    async def reserve(self, request):
        result = await claim(self, request)
        reservations.append(request.text)
        if withdraw == "reserved":
            await revoke(request)
        return result

    if withdraw == "submitted":
        tts.on_request = revoke
    monkeypatch.setattr(SpeechOrchestrator, "_claim", reserve)
    response = await logged_in.client.post(f"/v1/sessions/{window}/turns", json={
        "client_turn_id": "voice", "text": "我形容路灯的原话是什么？",
    })
    events = await read_sse(response)
    assert RAW in json.dumps(model.requests[-1]["messages"], ensure_ascii=False)
    assert reservations == [RAW]
    assert [request["text"] for request in tts.calls] == ([] if withdraw == "reserved" else [RAW])
    message = _completed_message(events)
    assert message["text"] == "" and message["output_modality"] == "voice"
    assert message["speech_state"] == ("ready" if withdraw == "never" else "cancelled")
    playback = await logged_in.client.get(f"/v1/messages/{message['message_id']}/voice")
    assert (playback.status_code == 200) == (withdraw == "never")
