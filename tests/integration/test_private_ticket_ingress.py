"""用模拟连接器中止入站事务，核对原件、票据和平台去重是否同步提交。"""

import asyncio
import json

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.attention import tickets
from ling.domains.conversation.service import ConversationService
from ling.infra.asr_jobs import AsrJob
from ling.infra.db import independent_session_scope
from ling.infra.models import AttentionTicketRow, MediaEvidenceRow, Message
from ling.kernel import voice_quotes
from ling.kernel.bridge import InboundBridge
from ling.kernel.inbound_intake import process_inbound_payload
from tests.integration.test_attention_tickets import _sends, _setup
from tests.integration.test_onebot_loop import (
    _IMAGE_CQ,
    _event_body,
    _grant_inbound,
    _old_record,
    _post,
    _quote_asr_fixture,
)


def _receive(env):
    source = "明天下午去看展览"
    event = json.loads(_event_body(message=source, raw_message=source, message_id=83199))
    return process_inbound_payload(env.app, env.app.state.onebot_connector, event)


async def _verify_one_ticket(fake):
    async with independent_session_scope() as db:
        [message] = (await db.scalars(select(Message).where(Message.role == "user"))).all()
        [ticket] = (await db.scalars(select(AttentionTicketRow))).all()
        assert message.text == "明天下午去看展览" and message.attention_state == "unseen"
        assert ticket.message_ids == [message.id] and ticket.state == "pending"
    assert not _sends(fake)


@pytest.mark.parametrize("stage", ["after_claim", "before_ticket", "after_ticket_write"])
async def test_cancelled_acceptance_can_be_redelivered(logged_in, monkeypatch, stage):
    fake = await _setup(logged_in)
    original = tickets.note_inbound

    async def interrupt(*args, **kwargs):
        if stage == "after_ticket_write":
            await original(*args, **kwargs)
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        if stage == "after_claim":
            patch.setattr(InboundBridge, "handle", interrupt)
        else:
            patch.setattr(tickets, "note_inbound", interrupt)
        with pytest.raises(asyncio.CancelledError):
            await _receive(logged_in)

    async with independent_session_scope() as db:
        assert not await db.scalar(select(Message.id))
        assert not await db.scalar(select(AttentionTicketRow.id))
    retried = await _receive(logged_in)
    assert retried.get("decision") == "deferred_attention"
    assert (await _receive(logged_in))["duplicate"]
    await _verify_one_ticket(fake)


@pytest.mark.parametrize("fail_first", [True, False])
async def test_parallel_redelivery_survives_older_cleanup(logged_in, monkeypatch, fail_first):
    fake = await _setup(logged_in)
    claim, note, cleanup = ConversationService.claim_event, tickets.note_inbound, ConversationService.release_event
    first, second, accepted = asyncio.Event(), asyncio.Event(), asyncio.Event()
    writes = 0

    async def track_claim(*args, **kwargs):
        if first.is_set():
            second.set()
        return await claim(*args, **kwargs)

    async def register(*args, **kwargs):
        nonlocal writes
        writes += 1
        ticket = await note(*args, **kwargs)
        if writes == 1:
            first.set()
            await asyncio.wait_for(second.wait(), 6)
            if fail_first:
                raise RuntimeError("模拟收件事务回滚")
        return ticket

    async def delay_cleanup(*args, **kwargs):
        await asyncio.wait_for(accepted.wait(), 8)
        return await cleanup(*args, **kwargs)

    monkeypatch.setattr(ConversationService, "claim_event", track_claim)
    monkeypatch.setattr(tickets, "note_inbound", register)
    monkeypatch.setattr(ConversationService, "release_event", delay_cleanup)
    a = asyncio.create_task(_receive(logged_in))
    try:
        await asyncio.wait_for(first.wait(), 5)
        b = await asyncio.wait_for(_receive(logged_in), 7)
    finally:
        accepted.set()
        older = await asyncio.wait_for(a, 5)
    if fail_first:
        assert not older["accepted"] and b.get("decision") == "deferred_attention"
    else:
        assert older.get("decision") == "deferred_attention" and b["duplicate"]
    assert (await _receive(logged_in))["duplicate"]
    assert writes == 1 + int(fail_first)
    await _verify_one_ticket(fake)


async def test_unknown_acknowledgement_of_ticket_commit_cannot_duplicate_input(logged_in, monkeypatch):
    fake = await _setup(logged_in)
    note, commit = tickets.note_inbound, AsyncSession.commit
    awaiting = None

    async def register(session, *args, **kwargs):
        nonlocal awaiting
        awaiting = session
        return await note(session, *args, **kwargs)

    async def commit_without_ack(session):
        nonlocal awaiting
        await commit(session)
        if awaiting is session:
            awaiting = None
            raise RuntimeError("模拟提交后断开连接")

    with monkeypatch.context() as patch:
        patch.setattr(tickets, "note_inbound", register)
        patch.setattr(AsyncSession, "commit", commit_without_ack)
        assert not (await _receive(logged_in))["accepted"]

    assert (await _receive(logged_in))["duplicate"]
    await _verify_one_ticket(fake)


@pytest.mark.parametrize("listen", [True, False])
async def test_interrupted_quoted_voice_choice_returns_to_one_path(logged_in, monkeypatch, listen):
    fake = await _setup(logged_in)
    await _grant_inbound(logged_in)
    assert (await _post(logged_in, _old_record(83001, "old"))).json()["media_evidence_ids"]
    reads, _ = await _quote_asr_fixture(logged_in, monkeypatch, choose_listen=listen)
    event = json.loads(_event_body(message_id=83002, message="[CQ:reply,id=83001]方便告诉我里面的大意吗？"))
    app = logged_in.app

    def submit():
        return process_inbound_payload(
            app, app.state.onebot_connector, event, trusted_instance_key=("onebot", "default"),
        )

    async def interrupt(*args, **kwargs):
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(voice_quotes, "choose_to_listen", interrupt)
        with pytest.raises(asyncio.CancelledError):
            await submit()
    changed = {**event, "message": "[CQ:reply,id=83001]这句话和原件不同"}
    rejected = await process_inbound_payload(
        app, app.state.onebot_connector, changed, trusted_instance_key=("onebot", "default"),
    )
    assert not rejected["accepted"]
    outcome = await submit()
    assert outcome.get("decision") == "deferred_attention"
    assert (await submit())["duplicate"]
    async with independent_session_scope() as db:
        jobs = (await db.scalars(select(AsrJob))).all()
        queued = (await db.scalars(select(AttentionTicketRow))).all()
        assert len(jobs) == int(listen)
        assert len(queued) == int(not listen)
    assert not _sends(fake) and not reads


async def test_media_evidence_and_private_ticket_survive_the_same_commit(logged_in, monkeypatch):
    fake = await _setup(logged_in)
    await _grant_inbound(logged_in)
    text = f"要不要一起看这个{_IMAGE_CQ}"
    event = json.loads(_event_body(message_id=83006, message=text, raw_message=text))
    app = logged_in.app

    def submit():
        return process_inbound_payload(
            app, app.state.onebot_connector, event, trusted_instance_key=("onebot", "default"),
        )

    async def interrupt(*args, **kwargs):
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(tickets, "note_inbound", interrupt)
        with pytest.raises(asyncio.CancelledError):
            await submit()
    async with independent_session_scope() as db:
        assert await db.scalar(select(MediaEvidenceRow.id)) is None
        assert await db.scalar(select(Message.id)) is None
    result = await submit()
    assert result["decision"] == "deferred_attention" and len(result["media_evidence_ids"]) == 1
    assert (await submit())["duplicate"]
    async with independent_session_scope() as db:
        assert list(await db.scalars(select(MediaEvidenceRow.id))) == result["media_evidence_ids"]
        [message] = (await db.scalars(select(Message).where(Message.role == "user"))).all()
        [ticket] = (await db.scalars(select(AttentionTicketRow))).all()
        assert ticket.message_ids == [message.id]
    assert not _sends(fake)
