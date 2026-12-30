"""Crash boundary. Only committed speaker receipts survive a process and database handoff."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.app import _recover_dangling_turns
from ling.contracts.v1 import TurnState
from ling.contracts.voice_calls import Playback
from ling.domains.conversation.service import ConversationService, TurnAttemptChanged
from ling.infra.db import session_scope
from ling.infra.models import Message, Subject, Turn, Window, utcnow
from ling.infra.voice_calls import CallOutput, VoiceCall
from ling.kernel.call_delivery import SpokenContext
from ling.voice_calls import evidence
from ling.voice_calls.playback import Output
from ling.voice_calls.recovery import recover_expired
from ling.voice_calls.tickets import bind, renew
from tests.integration.test_voice_call_access import socket, ticket
from tests.integration.test_voice_call_live import FIRST, SECOND, history, setup
from tests.integration.voice_call_support import call_args

pytestmark = pytest.mark.w0_web


async def abandoned(env, *, kind="reply", hidden=False, sources=(), played=638):
    wid, invitation, model = await setup(env)
    ws = socket(env)
    call, _ = await bind(ws, ticket(invitation))
    target = await renew(ws, call.id, connecting=True)
    out = Output(1, kind, input_id="input1" if kind == "reply" else None)
    await evidence.begin(call.id, out)
    async with session_scope() as db:
        conversation = ConversationService(db)
        ids = ()
        if kind == "reply":
            turn = await conversation.create_turn(
                wid, client_turn_id=f"call:{call.id}:input1", config_revision=call.config_revision
            )
            await evidence.attach_turn(db, call.id, out, "text", turn.id, turn.attempt)
            user = await conversation.add_message(
                wid,
                role="user",
                text="周末呢",
                turn_id=turn.id,
                sender_subject_id=target.subject_id,
            )
            ids = (user.message_id,)
            await conversation.set_turn_state(turn.id, TurnState.streaming)
            turn.updated_at = utcnow() - timedelta(hours=1)
        owner = await db.get(Subject, target.subject_id)
        out.context = SpokenContext(
            generation=owner.forget_generation,
            source_ids=ids,
            hidden=hidden,
            context_sources=sources,
        )
    out.sent = 960
    out.boundary(480, FIRST)
    out.boundary(960, SECOND)
    assert out.receipt(Playback(type="playback", output_id=1, played_until=played, state="playing"))
    await evidence.checkpoint(env.app.state.secret_box, call.id, out, target)
    return wid, call.id, out, model


async def expire(call_id):
    async with session_scope() as db:
        (await db.get(VoiceCall, call_id)).expires_at = utcnow() - timedelta(minutes=1)


async def recover(env):
    return await recover_expired(env.app.state.secret_box, env.settings.actor_id)


@pytest.mark.parametrize("startup", [_recover_dangling_turns, worker.recover_dangling_turns])
async def test_old_live_turn_is_not_failed_then_two_workers_settle_only_once(logged_in, startup):
    env = logged_in
    wid, call_id, out, model = await abandoned(env)
    await startup()
    assert await recover(env) == 0
    async with session_scope() as db:
        assert (await db.get(Turn, out.turn_id)).state == "streaming"
        assert (await db.get(CallOutput, (call_id, 1))).sealed_prefix
    await expire(call_id)
    assert sum(await asyncio.gather(recover(env), recover(env))) == 1
    assert await recover(env) == 0
    assert await history(wid) == [("user", "周末呢"), ("actor", FIRST)]
    async with session_scope() as db:
        row = await db.get(CallOutput, (call_id, 1))
        assert row.state == "unknown" and not row.sealed_prefix and row.message_id
        assert row.played_until == 638 and row.confirmed_until == 480
        assert (await db.get(Turn, out.turn_id)).state == "completed"
        assert (await db.get(VoiceCall, call_id)).reason == "expired"
    assert not model.requests
    # A previously paused worker cannot commit a second copy after recovery.
    out.seal("unknown")
    with pytest.raises(TurnAttemptChanged):
        async with session_scope() as db:
            duplicate = await ConversationService(db).add_message(wid, role="actor", text=SECOND)
            await evidence.settle(db, call_id, out, message_id=duplicate.message_id)
    assert await history(wid) == [("user", "周末呢"), ("actor", FIRST)]


async def test_redial_recovers_and_preserves_memory_exclusion(logged_in):
    env = logged_in
    wid, call_id, _, _ = await abandoned(env, hidden=True)
    await expire(call_id)
    path = f"/v1/sessions/{wid}/voice-calls"
    args = call_args((await env.client.get(path)).json())
    next_call = await env.client.post(path, json=dict(args, request_id="redial"))
    assert next_call.status_code == 200 and next_call.json()["call_id"] != call_id
    async with session_scope() as db:
        row = await db.get(CallOutput, (call_id, 1))
        message = await db.get(Message, row.message_id)
        assert message.text == FIRST and message.memory_hidden_at
        assert (await db.get(Window, wid)).message_count == 2


@pytest.mark.parametrize(
    "changed",
    ["forgotten", "retracted", "attempt", "audience", "cursor", "corrupt", "source", "unplayed"],
)
async def test_stale_or_unsubstantiated_text_never_returns(logged_in, changed):
    env = logged_in
    wid, call_id, out, _ = await abandoned(
        env,
        sources=("message:deleted",) if changed == "source" else (),
        played=100 if changed == "unplayed" else 960,
    )
    async with session_scope() as db:
        if changed == "forgotten":
            (await db.get(Subject, env.subject_id)).forget_generation += 1
        elif changed == "retracted":
            (await db.get(Message, out.context.source_ids[0])).retracted_at = utcnow()
        elif changed == "attempt":
            (await db.get(Turn, out.turn_id)).attempt += 1
        elif changed == "audience":
            window = await db.get(Window, wid)
            window.visibility = (
                "window_private" if window.visibility == "subject_private" else "subject_private"
            )
        elif changed == "cursor":
            (await db.get(CallOutput, (call_id, 1))).confirmed_until = 480
        elif changed == "corrupt":
            (await db.get(CallOutput, (call_id, 1))).sealed_prefix = "unreadable"
    await expire(call_id)
    assert await recover(env) == 1
    async with session_scope() as db:
        row = await db.get(CallOutput, (call_id, 1))
        assert row.state == "unknown" and not row.sealed_prefix and not row.message_id
        assert not await db.scalar(select(Message.id).where(Message.role == "actor"))
        assert (await db.get(Window, wid)).message_count == 1
        turn = await db.get(Turn, out.turn_id)
        assert turn.state == ("streaming" if changed == "attempt" else "stopped")


async def test_greeting_without_a_user_turn_restores_only_audible_words(logged_in):
    env = logged_in
    wid, call_id, _, _ = await abandoned(env, kind="initiative")
    await expire(call_id)
    assert await recover(env) == 1
    assert await history(wid) == [("actor", FIRST)]
    async with session_scope() as db:
        assert not await db.scalar(select(Turn.id))
        assert (await db.get(CallOutput, (call_id, 1))).message_id
