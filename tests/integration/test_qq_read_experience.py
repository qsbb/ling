"""Only explicitly selected, provider-observed QQ reads reach the event graph."""

from dataclasses import replace

import pytest
from sqlalchemy import select

from ling.domains.audience import AudienceSnapshot
from ling.domains.consent.service import ConsentService
from ling.domains.media.service import INBOUND_SCOPE
from ling.domains.memory.experience import PINNED_SLOT
from ling.domains.memory.graph import build_memory_graph, read_event
from ling.domains.memory.service import MemoryService
from ling.infra.db import session_scope
from ling.infra.models import (
    MemoryEpisode,
    MemoryGraphEventRow,
    MemoryRow,
    Message,
    OutboxEvent,
    Window,
)
from ling.worker import handle_memory_extract
from tests.integration.test_onebot_loop import _bind, _event_body, _grant_inbound, _install, _post
from tests.integration.test_qq_forward_user_flow import ForwardFixture
from tests.integration.test_tools_turn_wiring import _bind_model
from tests.integration.test_tools_turn_wiring import endpoint as endpoint  # noqa: F401

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("opens", [True, False])
async def test_onebot_read_is_not_promoted_until_selected(logged_in, endpoint, opens):
    transport = ForwardFixture()
    _install(logged_in, transport)
    await _bind(logged_in)
    await _grant_inbound(logged_in)
    await _bind_model(logged_in, enabled=False, native_tools=False)
    endpoint.script.extend([({"content": "收到。"}, "stop")] * 3)

    async def send(mid, segments):
        result = await _post(logged_in, _event_body(message_id=mid, message=segments, raw_message=""))
        assert result.is_success and result.json()["delivered"], result.text
        return result.json()

    def quote(words):
        return [
            {"type": "reply", "data": {"id": "33101"}},
            {"type": "text", "data": {"text": words}},
        ]

    first = await send(33101, [{"type": "forward", "data": {"id": "synthetic-forward-flow"}}])
    async with session_scope() as session:
        source = await session.scalar(select(Message).where(
            Message.turn_id == first["turn_id"], Message.role == "user",
        ))
        assert source is not None and "card-note-01" in source.text
        source_id, window_id, subject_id = source.id, source.window_id, source.sender_subject_id
        payloads = await session.scalars(select(OutboxEvent.payload).where(
            OutboxEvent.topic == "memory.extract", OutboxEvent.payload["turn_id"].as_string() == first["turn_id"],
        ))
        payload = payloads.one()
    # Drive the real memory worker: the externally authored preview cannot be
    # extracted as the sender's durable speech (even if the preview reached the model).
    await handle_memory_extract(payload)
    async with session_scope() as session:
        assert await session.scalar(select(MemoryEpisode.id).where(MemoryEpisode.source_message_id == source_id)) is None

    if opens:
        await send(33102, quote("展开这份聊天记录"))
        assert any("card-note-95" in item["content"] for item in endpoint.requests[-1]["messages"])
    async with session_scope() as session:
        assert await session.scalar(select(MemoryRow.id).where(
            MemoryRow.source_message_id == source_id, MemoryRow.slot == PINNED_SLOT,
        )) is None
        assert (await build_memory_graph(session, subject_id=subject_id)).events == 0

    await send(33103, quote("记住这条"))
    if opens:
        await send(33104, quote("重新打开，核对原文第九十五条"))
        assert any("card-note-95" in item["content"] for item in endpoint.requests[-1]["messages"])
    await send(33105, quote("记住这条"))
    async with session_scope() as session:
        row = (await session.scalars(select(MemoryRow).where(
            MemoryRow.source_message_id == source_id, MemoryRow.slot == PINNED_SLOT,
        ))).one()
        assert row.origin == "external_observation"
        assert row.text == ("我打开过这份合并转发。" if opens else "对方分享过一份合并转发。")
        assert row.source_event_ids == [f"message:{source_id}"]
        assert row.visibility == row.source_visibility == "window_private"
        assert bool(row.value) is opens
        window = await session.get_one(Window, window_id)
        audience = await AudienceSnapshot.freeze(
            session, subject_id=subject_id, window_id=window_id, window_visibility=window.visibility,
        )
        assert audience.memory_row_visible(row)
        assert not replace(audience, window_id="different-window").memory_row_visible(row)
        assert (await build_memory_graph(session, subject_id=subject_id)).events == 1
        event = (await session.scalars(select(MemoryGraphEventRow))).one()
        evidence = await read_event(session, subject_id=subject_id, event_id=event.id)
        assert evidence is not None and row.text in evidence["summary"]
        assert "card-note-" not in str(evidence)
        event_id = event.id
        memory_id = row.id
    assert (await logged_in.client.get(f"/v1/memory/{memory_id}/source")).status_code == 200

    if opens:
        # Editing the pinned wording must not sever its original consent gate.
        async with session_scope() as session:
            edited_id = await MemoryService(session).supersede(
                memory_id, "固定：看过那份合并转发。", reason="fixture wording correction",
            )
            assert edited_id is not None
            assert (await session.get_one(MemoryRow, edited_id)).value
            assert (await build_memory_graph(session, subject_id=subject_id)).events == 1
            edited_event = (await session.scalars(select(MemoryGraphEventRow))).one()
            event_id = edited_event.id
        async with session_scope() as session:
            await ConsentService(session).revoke(subject_id=subject_id, scope=INBOUND_SCOPE)
        async with session_scope() as session:
            assert await read_event(session, subject_id=subject_id, event_id=event_id) is None
        assert (await logged_in.client.get(f"/v1/memory/{memory_id}/source")).status_code == 404
        assert (await logged_in.client.get(f"/v1/memory/{edited_id}/source")).status_code == 404
    else:
        async with session_scope() as session:
            original = await session.get_one(Message, source_id)
            from ling.infra.models import utcnow

            original.retracted_at = utcnow()
        async with session_scope() as session:
            assert await read_event(session, subject_id=subject_id, event_id=event_id) is None
