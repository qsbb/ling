"""An ASR job must stay with the receiving account of its original window."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from ling.domains.speech import asr_runtime
from ling.infra.asr_jobs import AsrJob
from ling.infra.db import session_scope
from ling.infra.models import Message, Window
from ling.ports.speech import AsrResult, SpeechUsage
from tests.integration import test_connector_runtime_multi_acceptance as wire
from tests.integration.test_connector_runtime_multi_acceptance import protocol_wire as protocol_wire


@pytest.mark.parametrize(
    "scope,case",
    [
        ("onebot", "same"),
        ("onebot", "unconfigured"),
        ("onebot", "unsupported"),
        ("onebot", "timeout"),
        ("onebot", "revoked_during_login"),
        ("onebot", "mismatch_then_unknown"),
        ("onebot", "restored_login"),
        ("onebot", "config_before"),
        ("onebot", "config_during"),
        ("onebot", "login_before"),
        ("onebot", "login_during"),
        ("qqbot", "same"),
        ("qqbot", "config_before"),
        ("qqbot", "config_during"),
    ],
)
async def test_asr_rechecks_window_receiver(logged_in, protocol_wire, monkeypatch, scope, case):
    env = logged_in
    await wire._create(env, scope, "alpha")
    values = wire._values(scope, "alpha")
    if case == "unconfigured":
        values.pop("LING_ONEBOT_SELF_ID")
    configured = await wire._save(env, scope, "alpha", values)
    assert configured.status_code == 202 and configured.json()["state"] == "active"
    chat = await wire._chat(env, monkeypatch, asr=True)
    await wire._bind(env, scope)
    granted = await env.client.put("/v1/consents", json={"scope": "media.inbound", "granted": True})
    assert granted.status_code == 200
    host = "audio.example.test" if scope == "onebot" else "multimedia.nt.qq.com.cn"
    event = wire._event(scope, "", audio_ref=f"https://{host}/clip.wav")
    received = await wire._post(env, scope, "alpha", event)
    assert received.status_code == 200 and received.json()["accepted"], received.text

    connector = env.app.state.connector_runtime.connector(scope, "alpha")
    account = connector.configured_account_id
    assert bool(account) is (case != "unconfigured")
    replacement = "100200399" if scope == "onebot" else "other-app"
    async with session_scope() as db:
        job = (await db.scalars(select(AsrJob))).one()
        window = await db.get_one(Window, job.window_id)
        assert window.platform_account_ref == (account or None)
        assert job.state == "queued" and job.submission == "pending"
        if case == "config_before":
            # Even a payload claiming the new ID must not override the window's identity.
            envelope = {**job.payload["envelope"], "receiver_account_ref": replacement}
            job.payload = {**job.payload, "envelope": envelope}

    async def replace_config():
        key = "LING_ONEBOT_SELF_ID" if scope == "onebot" else "LING_QQBOT_APP_ID"
        response = await wire._save(env, scope, "alpha", {key: replacement})
        active = env.app.state.connector_runtime.connector(scope, "alpha")
        if scope == "onebot":
            assert response.status_code == 409, response.text
            assert response.json()["error"]["detail"] == "account_history_conflict"
            assert active is connector and active.configured_account_id == account
            # Simulate drift outside the settings API. Both configuration and the live
            # login now agree on B, only the persisted window still identifies A.
            monkeypatch.setattr(active, "_config", replace(active._config, self_id=replacement))
            monkeypatch.setattr(wire, "SELF_ID", replacement)
            assert await active.verified_recovery_receiver(refresh=True) == replacement
        else:
            assert response.status_code == 202, response.text
        assert active.instance_id == connector.instance_id and active.configured_account_id == replacement

    if case == "config_before":
        await replace_config()
    elif case == "login_before":
        monkeypatch.setattr(wire, "SELF_ID", replacement)
    elif case == "unsupported":
        monkeypatch.setattr(wire, "SELF_ID", None)
    elif case == "revoked_during_login":
        verify = connector.verified_recovery_receiver

        async def revoke(*, refresh):
            result = await verify(refresh=refresh)
            response = await env.client.put(
                "/v1/consents", json={"scope": "media.inbound", "granted": False},
            )
            assert response.status_code == 200
            return result

        monkeypatch.setattr(connector, "verified_recovery_receiver", revoke)
    elif case == "timeout":
        receiver_checks: set[bool] = set()

        async def timed_out(*, refresh=False):
            receiver_checks.add(refresh)
            raise TimeoutError

        monkeypatch.setattr(connector, "verified_recovery_receiver", timed_out)
    elif case in {"mismatch_then_unknown", "restored_login"}:
        monkeypatch.setattr(wire, "SELF_ID", replacement)
        assert await connector.verified_recovery_receiver(refresh=True) is None
        monkeypatch.setattr(wire, "SELF_ID", account if case == "restored_login" else None)

    recognition = []

    class Recognizer:
        async def transcribe(self, request, *, call):
            recognition.append(call)
            if case == "login_during":
                monkeypatch.setattr(wire, "SELF_ID", replacement)
            if case == "config_during":
                await replace_config()
            return AsrResult("这句只给原账号", "zh", None, None, SpeechUsage())

    async def build(config, *, secret_reader):
        return SimpleNamespace(
            ok=True, provider=Recognizer(), provider_id="accept-asr", model_id="recognizer",
        )

    monkeypatch.setattr("ling.domains.speech.asr_providers.build_asr_provider", build)
    protocol_wire.calls.clear()
    assert await asr_runtime.process_job(env.app, job.id)
    downloads = [call for call in protocol_wire.calls if call["path"].endswith(".wav")]
    should_download = case not in {
        "login_before", "config_before", "mismatch_then_unknown", "revoked_during_login",
    }
    assert bool(downloads) is should_download
    assert bool(recognition) is should_download

    should_resume = case in {"same", "unconfigured", "unsupported", "timeout", "restored_login"}
    assert bool(chat.inputs()) is should_resume
    assert bool(protocol_wire.sends()) is should_resume
    if case == "timeout":
        # ASR checks the live account. Optional actions use the ordinary cached lookup.
        assert receiver_checks == {True, False}
        offered = {tool["function"]["name"] for req in chat.requests for tool in req.get("tools", [])}
        assert "clock_now" in offered
        assert not {"qq_send_msg", "qq_delete_msg", "qq_messages_current_objects"} & offered
    async with session_scope() as db:
        result = await db.get_one(AsrJob, job.id)
        if should_resume:
            assert result.state == "succeeded" and result.submission == "committed"
        else:
            assert result.state == "cancelled" and result.submission == "suppressed"
            assert not result.text and not result.result
            source = await db.get_one(Message, result.source_message_id)
            assert source.handled_as == "ignored" and "这句只给原账号" not in source.text
