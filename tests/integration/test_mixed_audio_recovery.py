"""A retry is allowed only before a mixed audio input crosses an external boundary."""

from __future__ import annotations

import asyncio
import json

import pytest
from sqlalchemy import select

from ling.infra.asr_jobs import AsrJob
from ling.infra.db import session_scope
from ling.infra.models import IdempotencyKey, MediaEvidenceRow, Message
from ling.kernel.autonomy import AutonomyTurnService, Situation, TurnChoice
from ling.kernel.bridge import InboundBridge, TurnResult
from ling.kernel.inbound_intake import MixedAudioClaim
from tests.integration.test_onebot_loop import (
    FakeOneBot,
    _bind,
    _event_body,
    _grant_inbound,
    _install,
    _post,
)

pytestmark = pytest.mark.w0_web
CAPTION = "帮我看看这段话"


async def _mixed(env, *, authorized=False):
    fake = FakeOneBot()
    _install(env, fake)
    await _bind(env)
    if authorized:
        await _grant_inbound(env)
    return fake, _event_body(message=[
        {"type": "text", "data": {"text": CAPTION}},
        {"type": "record", "data": {"url": "https://media.example.test/demo.silk"}},
    ])


async def _snapshot():
    async with session_scope() as db:
        assert not await db.scalar(select(AsrJob.id))
        claims = list(await db.scalars(select(IdempotencyKey.id).where(IdempotencyKey.key == "10001:777")))
        assert len(claims) == 1
        return list(await db.scalars(select(Message).where(Message.role == "user")))


@pytest.mark.parametrize("authorized", [False, True], ids=["consent-off", "asr-unconfigured"])
async def test_retry_after_claim_commit_does_not_lose_the_caption(logged_in, monkeypatch, authorized):
    fake, body = await _mixed(logged_in, authorized=authorized)
    calls = []
    ready = asyncio.Event()

    async def decide(self, window, text, *args, **kwargs):
        calls.append(text)
        if len(calls) == 1:
            ready.set()
            await asyncio.Event().wait()
        return TurnChoice(respond=False, reason="已读", skip_code="model_chose_silence")

    monkeypatch.setattr(InboundBridge, "_decide", decide)
    await _interrupt(logged_in, body, ready)
    assert await _snapshot() == []
    result = (await _post(logged_in, body)).json()
    assert result["accepted"] and not result.get("duplicate"), result
    [row] = await _snapshot()
    assert CAPTION in row.text and calls == [row.text, row.text]
    assert (await _post(logged_in, body)).json()["duplicate"]
    assert len(calls) == 2 and not fake.sent
    async with session_scope() as db:
        assert len(list(await db.scalars(select(MediaEvidenceRow.id)))) == int(authorized)


async def _interrupt(env, body, ready):
    task = asyncio.create_task(_post(env, body))
    try:
        await asyncio.wait_for(ready.wait(), timeout=8)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("withdraw", [False, True])
async def test_retry_reuses_the_committed_input_and_choice(logged_in, monkeypatch, withdraw):
    from ling.infra.models import utcnow

    fake, body = await _mixed(logged_in)
    ready = asyncio.Event()
    choices = []
    generations = []
    original = MixedAudioClaim.before_effect

    async def decide(self, *args, **kwargs):
        choices.append(True)
        return TurnChoice(respond=True, reason="现在回复")

    async def before(self):
        if not ready.is_set():
            ready.set()
            await asyncio.Event().wait()
        await original(self)

    async def generate(self, **kwargs):
        generations.append(kwargs["turn_id"])
        return TurnResult(text="好的", state="completed")

    monkeypatch.setattr(InboundBridge, "_decide", decide)
    monkeypatch.setattr(InboundBridge, "_run_turn", generate)
    monkeypatch.setattr(MixedAudioClaim, "before_effect", before)
    await _interrupt(logged_in, body, ready)
    [before_row] = await _snapshot()
    if withdraw:
        async with session_scope() as db:
            (await db.get_one(Message, before_row.id)).retracted_at = utcnow()
    result = (await _post(logged_in, body)).json()
    [after] = await _snapshot()
    assert after.id == before_row.id and after.turn_id == before_row.turn_id
    assert choices == [True]
    if withdraw:
        assert not result["accepted"] and not generations and not fake.sent
    else:
        assert result["delivered"] and (await _post(logged_in, body)).json()["duplicate"]
        assert generations == [before_row.turn_id] and len(fake.sent) == 1


@pytest.mark.parametrize("phase", ["decision", "generation", "platform"])
async def test_unknown_effect_is_never_repeated(logged_in, monkeypatch, phase):
    fake, body = await _mixed(logged_in)
    ready = asyncio.Event()
    effects = []

    async def pause():
        ready.set()
        await asyncio.Event().wait()

    class Router:
        async def stream(self, *args, **kwargs):
            effects.append("decision")
            await pause()
            yield  # pragma: no cover

    async def available(self):
        return Situation()

    async def generate(self, **kwargs):
        effects.append("generation")
        if phase == "generation":
            await pause()
        return TurnResult(text="已经读过了", state="completed")

    async def send(request):
        effects.append("platform")
        await pause()

    if phase == "decision":
        logged_in.app.state.router = Router()
        monkeypatch.setattr(AutonomyTurnService, "_model_may_decide", staticmethod(lambda *args: True))
        monkeypatch.setattr(AutonomyTurnService, "_situation", available)
    if phase == "platform":
        monkeypatch.setattr(fake, "handler", send)
        _install(logged_in, fake)
    monkeypatch.setattr(InboundBridge, "_run_turn", generate)
    await _interrupt(logged_in, body, ready)
    result = (await _post(logged_in, body)).json()
    assert result.get("state") == "uncertain" and not result["accepted"]
    assert effects == (["generation", "platform"] if phase == "platform" else [phase])
    assert len(await _snapshot()) == (0 if phase == "decision" else 1)
    assert not fake.sent


async def test_older_attempt_cannot_overwrite_the_winner(logged_in, monkeypatch):
    fake, body = await _mixed(logged_in)
    ready, release = asyncio.Event(), asyncio.Event()
    choices = []

    async def decide(self, *args, **kwargs):
        choices.append(True)
        if len(choices) == 1:
            ready.set()
            await release.wait()
        return TurnChoice(respond=False, reason="已读", skip_code="model_chose_silence")

    monkeypatch.setattr(InboundBridge, "_decide", decide)
    first = asyncio.create_task(_post(logged_in, body))
    try:
        await asyncio.wait_for(ready.wait(), timeout=8)
        changed = json.loads(body)
        changed["message"][0]["data"]["text"] = "不同的正文"
        assert not (await _post(logged_in, json.dumps(changed).encode())).json()["accepted"]
        winner = (await asyncio.wait_for(_post(logged_in, body), timeout=8)).json()
    finally:
        release.set()
        stale = (await asyncio.wait_for(first, timeout=8)).json()
    assert winner["accepted"] and not winner.get("duplicate") and not stale["accepted"]
    assert len(choices) == 2 and len(await _snapshot()) == 1 and not fake.sent


async def test_preempted_decision_never_reaches_the_model(logged_in, monkeypatch):
    from ling.models.router import StreamOutcome
    from ling.ports.model import ModelChunk

    fake, body = await _mixed(logged_in)
    ready, release = asyncio.Event(), asyncio.Event()
    calls = []
    before = MixedAudioClaim.before_effect

    class Router:
        async def stream(self, *args, **kwargs):
            calls.append(kwargs["profile"])
            yield ModelChunk(delta='{"respond":false,"reason":"已读"}'), StreamOutcome()
            yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome()

    async def available(self):
        return Situation()

    async def checkpoint(self):
        if not ready.is_set():
            ready.set()
            await release.wait()
        await before(self)

    logged_in.app.state.router = Router()
    monkeypatch.setattr(AutonomyTurnService, "_model_may_decide", staticmethod(lambda *args: True))
    monkeypatch.setattr(AutonomyTurnService, "_situation", available)
    monkeypatch.setattr(MixedAudioClaim, "before_effect", checkpoint)
    first = asyncio.create_task(_post(logged_in, body))
    try:
        await asyncio.wait_for(ready.wait(), timeout=8)
        winner = (await asyncio.wait_for(_post(logged_in, body), timeout=8)).json()
    finally:
        release.set()
        stale = (await asyncio.wait_for(first, timeout=8)).json()
    assert winner["accepted"] and not winner.get("duplicate") and not stale["accepted"]
    assert len(calls) == 1 and not fake.sent and len(await _snapshot()) == 1


async def test_configured_asr_still_owns_its_single_queued_input(logged_in, monkeypatch):
    from tests.integration.test_onebot_loop import _quote_asr_fixture

    fake, body = await _mixed(logged_in, authorized=True)
    await _quote_asr_fixture(logged_in, monkeypatch)
    response = (await _post(logged_in, body)).json()
    assert response["accepted"] and response["reason"] == "语音识别已排队"
    assert (await _post(logged_in, body)).json()["duplicate"] and not fake.sent
    async with session_scope() as db:
        [job] = list(await db.scalars(select(AsrJob)))
        [mid] = list(await db.scalars(select(Message.id).where(Message.role == "user")))
        assert job.source_message_id == mid
