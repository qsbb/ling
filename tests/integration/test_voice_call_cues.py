"""A timed action has a single transport, existing authorization and separate receipts."""

import json
import re

import pytest
from sqlalchemy import select

from ling.contracts.voice_calls import AudioPacket
from ling.infra.db import session_scope
from ling.infra.models import UniversalCall
from ling.ports.model import ModelChunk
from tests.integration.test_universal_links import grant, serving
from tests.integration.test_voice_call_live import hangup, history, part, text_turn
from tests.integration.test_voice_call_media import speech as speech
from tests.integration.voice_call_support import (
    allow_calls,
    call_args,
    call_peer,
    configured,
    handshake,
    media_socket,
    phone_headers,
    receive,
    send,
)
from tests.regression.chat_fixture import ReplyProvider, install_provider, new_window

pytestmark = pytest.mark.w0_web

MOTION = {
    "kind": "action",
    "id": "motion.example",
    "supports": ["status", "cancel"],
    "inputSchema": {
        "type": "object",
        "properties": {
            "motion": {"type": "string", "enum": ["m6", "m8"]},
            "mode": {"type": "string", "enum": ["once", "repeat"]},
        },
        "required": ["motion"],
        "additionalProperties": False,
        "description": json.dumps([["m6", "轻轻点头", 1.3], ["m8", "抬头", 2.1]]),
    },
}


async def phone(env, *, policy="allow", action_only=False, greeting=False, capability=MOTION):
    await configured(env)
    wid = await new_window(env)
    peer, key, post = await call_peer(env, capabilities=[capability])
    if policy:
        await grant(env, key, wid, capability["id"], policy)
    await allow_calls(env, peer, key, wid, captions=True)
    headers = phone_headers(peer)
    path = f"/v1/universal/{key}/voice-calls"
    profile = (await env.client.get(path, headers=headers)).json()
    result = await env.client.post(path, headers=headers, json=call_args(profile, captions=True))
    assert result.status_code == 200, result.text

    async def script(request):
        text = "\n".join(m.content for m in request.messages)
        if "接听选择" in text:
            answer = {"act": "accept"}
            if greeting:
                answer["gesture"] = "g1"
            value = json.dumps(answer)
        else:
            menu = next((m.content for m in request.messages if m.role == "system" and "做 g1" in m.content), "")
            code = re.search(r"<<动作 (\S+) 动作名和参数>>", menu)
            prefix = f"<<动作 {code[1]} 做 g1>>\n" if code else ""
            value = prefix + ("" if action_only else "好呀。")
        yield ModelChunk(delta=value)
        yield ModelChunk(done=True, finish_reason="stop")

    model = ReplyProvider(script)
    install_provider(env, model)
    resource = {"resource": peer.resource, "revision": peer.revision, "attachment": "model-A"}
    return wid, key, headers, result.json(), [resource], post, model


async def receipt(ws, cue, state, proof):
    await send(
        ws,
        "cue.receipt",
        cue_id=cue["cue_id"],
        operation_id=cue["operation_id"],
        state=state,
        evidence=proof,
    )


async def test_exact_motion_only_claimed_by_call_with_actual_evidence(logged_in, speech):
    env = logged_in
    wid, key, headers, ticket, resources, post, model = await phone(env)
    async with serving(env.app) as host, media_socket(env, host, ticket, headers=headers) as ws:
        await handshake(ws, ticket, resources=resources)
        out = await text_turn(ws, "点个头好吗")
        assert (await receive(ws, "output.part"))["text"] == "好呀。"
        cue = await receive(ws, "cue")
        assert cue["anchor"]["output_id"] == out and cue["anchor"]["at_sample"] == 0
        assert cue["args"] == {"motion": "m6", "mode": "once"}
        assert all(cue[k] == v for k, v in resources[0].items())
        assert any("轻轻点头" in m.content for r in model.requests for m in r.messages)
        assert AudioPacket.decode(await receive(ws), uplink=False).stream_id == out
        await receive(ws, "output.boundary")
        await receive(ws, "output.end")
        assert (await post({"type": "claim"}))["type"] == "idle"
        await receipt(ws, cue, "accepted", "queued")
        await receipt(ws, cue, "started", "scheduled")
        await receipt(ws, cue, "started", "playback_started")
        await receipt(ws, cue, "completed", "playback_started")
        await receipt(ws, cue, "completed", "expression_applied")
        await receipt(ws, cue, "completed", "scheduled")
        await receipt(ws, {**cue, "cue_id": "other"}, "completed", "finished")
        await send(ws, "playback", state="playing", output_id=out, played_until=999)
        await receive(ws, "error")
        async with session_scope() as db:
            op = (await db.scalars(select(UniversalCall))).one()
            assert op.id == cue["operation_id"] and op.state == "started" and op.sequence == 2
            assert op.context["voice_call"] == ticket["call_id"] and op.endpoint == key
            forged = await env.client.post(
                f"/v1/universal/{key}/frames",
                headers=headers,
                json={
                    "type": "receipt",
                    "operation_id": op.id,
                    "state": "completed",
                    "generation": op.generation,
                    "sequence": 3,
                },
            )
            assert forged.status_code != 200 or not forged.json().get("applied")
        await send(ws, "interrupt", event_id="cut", output_id=out, played_until=1, reason="button")
        assert (await receive(ws, "cue.cancel"))["operation_id"] == cue["operation_id"]
        await receive(ws, "settled")
        assert (await post({"type": "claim"}))["type"] == "idle"
        await receipt(ws, cue, "cancelled", "stopped")
        await receipt(ws, cue, "completed", "late")
        await hangup(ws)
    assert await history(wid) == [("user", "点个头好吗")]
    async with session_scope() as db:
        op = (await db.scalars(select(UniversalCall))).one()
        assert op.state == "cancelled" and op.sequence == 3 and not op.sealed
        assert "stopped" not in str(op.evidence)


@pytest.mark.parametrize("policy,offer", [(None, True), ("confirm", True), ("allow", False)])
async def test_no_automatic_motion_without_an_issued_exact_choice(logged_in, speech, policy, offer):
    env = logged_in
    wid, key, headers, ticket, resources, post, model = await phone(env, policy=policy)
    async with serving(env.app) as host, media_socket(env, host, ticket, headers=headers) as ws:
        await handshake(ws, ticket, resources=resources if offer else [])
        out = await text_turn(ws, "点个头好吗")
        await part(ws, out, text="好呀。")
        await receive(ws, "output.end")
        await send(ws, "playback", state="done", output_id=out, played_until=480)
        await receive(ws, "settled")
        assert not any("做 g1" in msg.content for r in model.requests for msg in r.messages)
        await hangup(ws)
    async with session_scope() as db:
        assert not await db.scalar(select(UniversalCall))


async def test_activity_motion_has_own_opportunity_no_audio_no_fake_text(logged_in, speech):
    env = logged_in
    wid, key, headers, ticket, resources, post, model = await phone(
        env, policy="allow_activity", greeting=True
    )
    async with serving(env.app) as host, media_socket(env, host, ticket, headers=headers) as ws:
        await handshake(ws, ticket, resources=resources)
        assert (await receive(ws, "output.open"))["kind"] == "initiative"
        opportunity = (await receive(ws, "opportunity.open"))["opportunity_id"]
        cue = await receive(ws, "cue")
        assert cue["anchor"] == {"opportunity_id": opportunity}
        await receipt(ws, cue, "completed", "playback_completed")
        assert (await receive(ws, "opportunity.end"))["opportunity_id"] == opportunity
        assert (await receive(ws, "output.end"))["total_samples"] == 0
        assert (await receive(ws, "settled"))["state"] == "silent"
        await hangup(ws)
    assert not speech and await history(wid) == []


async def test_rule_changed_during_call_does_not_cancel_ordinary_speech(logged_in, speech):
    env = logged_in
    wid, key, headers, ticket, resources, post, model = await phone(env)
    async with serving(env.app) as host, media_socket(env, host, ticket, headers=headers) as ws:
        await handshake(ws, ticket, resources=resources)
        await grant(env, key, wid, MOTION["id"], "off")
        out = await text_turn(ws, "点头吗")
        assert (await receive(ws, "output.part"))["text"] == "好呀。"
        assert (await receive(ws, "error"))["scope"] == "cue"
        assert AudioPacket.decode(await receive(ws), uplink=False).stream_id == out
        await receive(ws, "output.boundary")
        await receive(ws, "output.end")
        await send(ws, "playback", state="done", output_id=out, played_until=480)
        await receive(ws, "settled")
        await hangup(ws)
    assert await history(wid) == [("user", "点头吗"), ("actor", "好呀。")]
    async with session_scope() as db:
        assert not await db.scalar(select(UniversalCall))


async def test_face_needs_expression_state_not_a_playback_witness(logged_in, speech):
    env = logged_in
    face = {
        "kind": "action",
        "id": "face.example",
        "inputSchema": {
            "type": "object",
            "properties": {"expression": {"type": "string", "enum": ["smile"]}},
            "required": ["expression"],
            "additionalProperties": False,
        },
    }
    wid, _, headers, ticket, resources, _, _ = await phone(env, capability=face)
    async with serving(env.app) as host, media_socket(env, host, ticket, headers=headers) as ws:
        await handshake(ws, ticket, resources=resources)
        out = await text_turn(ws, "笑一下")
        await receive(ws, "output.part")
        cue = await receive(ws, "cue")
        assert cue["args"] == {"expression": "smile"}
        await receive(ws)
        await receive(ws, "output.boundary")
        await receive(ws, "output.end")
        await receipt(ws, cue, "accepted", "scheduled")
        await receipt(ws, cue, "started", "playback_started")
        await receipt(ws, cue, "completed", "playback_completed")
        await send(ws, "playback", state="playing", output_id=out, played_until=481)
        assert (await receive(ws, "error"))["code"] == "invalid_cursor"
        async with session_scope() as db:
            op = await db.get(UniversalCall, cue["operation_id"])
            assert op.state == "accepted" and op.sequence == 1
        await receipt(ws, cue, "completed", "expression_applied")
        await send(ws, "playback", state="done", output_id=out, played_until=480)
        await receive(ws, "settled")
        await hangup(ws)
    async with session_scope() as db:
        op = await db.get(UniversalCall, cue["operation_id"])
        assert op.state == "completed" and op.sequence == 2
    assert await history(wid) == [("user", "笑一下"), ("actor", "好呀。")]


async def test_missing_motion_completion_cannot_be_inferred_from_audio_or_hangup(logged_in, speech):
    env = logged_in
    wid, _, headers, ticket, resources, _, _ = await phone(env)
    async with serving(env.app) as host, media_socket(env, host, ticket, headers=headers) as ws:
        await handshake(ws, ticket, resources=resources)
        out = await text_turn(ws, "点一下头")
        await receive(ws, "output.part")
        cue = await receive(ws, "cue")
        await receive(ws)
        await receive(ws, "output.boundary")
        await receive(ws, "output.end")
        await receipt(ws, cue, "accepted", "scheduled")
        await receipt(ws, cue, "started", "playback_started")
        await send(ws, "playback", state="done", output_id=out, played_until=480)
        assert (await receive(ws, "settled"))["state"] == "completed"
        await send(ws, "hangup", event_id="bye")
        assert (await receive(ws, "cue.cancel"))["operation_id"] == cue["operation_id"]
        assert (await receive(ws, "ended"))["reason"] == "hangup"
    async with session_scope() as db:
        op = await db.get(UniversalCall, cue["operation_id"])
        assert op.state == "unknown" and op.sequence == 2
    assert await history(wid) == [("user", "点一下头"), ("actor", "好呀。")]
