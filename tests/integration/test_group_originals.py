"""New account can recall a shared arrangement only with whole-audience evidence for every original."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from ling.domains.audience import AudienceSnapshot
from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.domains.memory.shared_events import recall_arrangements
from ling.infra.db import session_scope
from ling.infra.models import (
    ConnectorInstance,
    GroupSource,
    Message,
    SharedArrangementEvidence,
    Window,
)
from ling.kernel.group_history import verified_history
from ling.kernel.pending_reply import needs_recheck, projections_current
from ling.ports.config import MemoryPolicy
from ling.worker import drain_outbox
from tests.integration.test_group_directory import _pair
from tests.integration.test_group_routing import _bot, _in
from tests.integration.test_platform_group_proof import authority

pytestmark = pytest.mark.w0_web


async def test_whole_audience_proof_restricts_every_arrangement_dependency(logged_in, monkeypatch):
    env = logged_in
    _, a, b = await _pair(env)
    first, _ = _bot(False)
    second, _ = _bot(True)
    first._ling_instance_key, second._ling_instance_key = ("onebot", "default"), ("onebot", "other")
    await _in(env, first, 801, "提议周六在星桥图书馆见面")
    await _in(env, first, 802, "[CQ:reply,id=801]我确认", sender=23002)
    assert await drain_outbox(only_topic="memory.shared_arrangement") == 2
    async with session_scope() as db:
        window = await db.get_one(Window, b)
        timeline = list(await db.scalars(select(SharedArrangementEvidence).order_by(SharedArrangementEvidence.sequence)))
        assert len(timeline) == 2
        proposal, confirmation = timeline
        ids = {e.message_id for e in timeline}
        subject = confirmation.subject_id

        async def proof(numbers, **changes):
            def edit(data):
                data["visible_originals"] = [
                    dict(group="97888", instance="default", account="100001", message_id=str(n)) | changes
                    for n in numbers
                ]

            async with authority(monkeypatch, edit):
                result = await verified_history(db, window=window, window_ref=window.platform_reference,
                                                connector=second, policy=MemoryPolicy())
                assert result
                return result.source_ids

        async def recall(sources):
            return await recall_arrangements(
                db, window_id=b, query="我们约好在哪见面？", whole_group_source_ids=sources,
                retention_days=30, limit=4,
            )

        async def freeze(sources):
            return await AudienceSnapshot.freeze(
                db, subject_id=subject, window_id=b, window_visibility="group_scope", whole_group_source_ids=sources,
            )

        # The same numbers from the receiver's legacy v1 list prove nothing on another account.
        assert not await proof([])
        for wrong in (dict(group="98765"), dict(account="100009"), dict(instance="other")):
            assert not await proof([801, 802], **wrong)
        partial = await proof([801])
        assert partial == {proposal.message_id}
        assert not await recall(partial)
        sources = await proof([801, 802])
        assert sources == ids
        assert not (await freeze(sources)).whole_group_source_ids
        await AwarenessService(db).set_mode(subject, IsolationMode.continuous)
        audience = await freeze(sources)
        assert audience.group_windows == {a, b} and audience.whole_group_source_ids == ids
        hits = await recall(audience.whole_group_source_ids)
        assert len(hits) == 1 and "星桥图书馆" in hits[0].text and hits[0].source_window_id == a
        refs = {"shared:" + item for item in ids}
        assert needs_recheck(refs)
        assert await projections_current(db, sources=refs, subject_id=subject, window_id=b, group_sources=sources)
        assert not await projections_current(db, sources=refs, subject_id=subject, window_id=b, group_sources=partial)
        slot = await db.get_one(ConnectorInstance, ("onebot", "default"))
        slot.enabled = False
        await db.flush()
        assert await proof([801, 802]) == ids
        original = await db.scalar(select(GroupSource).where(GroupSource.window_id == a))
        original.excluded = True
        await db.flush()
        assert not await proof([801, 802])
        assert not await projections_current(db, sources=refs, subject_id=subject, window_id=b, group_sources=sources)
        original.excluded = False
        (await db.get_one(Message, confirmation.message_id)).recovery_record_only = True
        await db.flush()
        assert not await recall(await proof([801, 802]))
