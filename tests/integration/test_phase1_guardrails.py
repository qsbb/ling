"""Exercise both sides of the audience and delivery contracts on PostgreSQL."""

from __future__ import annotations

import pytest

from ling.contracts.v1 import Origin, Visibility
from ling.domains.memory.service import MemoryService
from ling.infra.db import session_scope
from ling.infra.models import Message
from ling.kernel.context import ContextCompiler
from tests.integration.conftest import TestEnv
from tests.integration.test_audience_snapshot import _window as audience_window
from tests.integration.test_proactive_dispatch import (
    _AcceptedThenRaised,
    _candidate,
    _Connector,
    _dispatch,
    _settlement,
)
from tests.integration.test_proactive_dispatch import (
    _window as delivery_window,
)

pytestmark = pytest.mark.w0_web


async def test_same_material_reaches_only_original_audience(logged_in: TestEnv) -> None:
    private = await audience_window(logged_in, title="原私聊")
    group = await audience_window(logged_in, visibility="group_scope", title="另一个群")
    material = "松影试验：我的猫叫金桂"
    async with session_scope() as session:
        session.add(Message(
            id="phase1_private_source", window_id=private, role="user",
            text=material, sequence=1, state="completed", origin="user_statement",
        ))
        await session.flush()
        await MemoryService(session).record_episode(
            subject_id=logged_in.subject_id, window_id=private, summary=material,
            source_event_ids=["phase1_private_evt"], source_message_id="phase1_private_source",
            origin=Origin.user_statement, visibility=Visibility.subject_private,
            source_visibility="subject_private",
        )

    compiled = {}
    for target, is_group in ((private, False), (group, True)):
        async with session_scope() as session:
            packet = await ContextCompiler(session).compile(
                subject_id=logged_in.subject_id, window_id=target,
                user_text="你记得金桂是谁吗？", is_group=is_group,
            )
        compiled[target] = "\n".join(str(message.content) for message in packet.messages)
    assert material in compiled[private]
    assert material not in compiled[group]


async def test_delivery_accepts_receipt_and_does_not_repeat_unknown(logged_in: TestEnv) -> None:
    await delivery_window()
    unknown_id = await _candidate(draft="结果未知的尝试", oid="opp_phase1_unknown")
    uncertain = _AcceptedThenRaised()
    await _dispatch(uncertain)
    state, sent_at, _, _ = await _settlement(unknown_id)
    assert state == "uncertain" and sent_at is None
    assert len(uncertain.sent) == 1

    known_id = await _candidate(draft="有真实回执的尝试", oid="opp_phase1_known")
    known = _Connector()
    await _dispatch(known)
    state, sent_at, operation_id, result = await _settlement(known_id)
    assert state == "sent" and sent_at and operation_id and result in {"sent", "delivered"}
    assert [msg.text for msg in known.sent] == ["有真实回执的尝试"]

    await _dispatch(known)
    assert len(known.sent) == 1
    assert len(uncertain.sent) == 1
