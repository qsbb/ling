"""An intent can cite only retained evidence that is still available to this recipient."""

from datetime import timedelta

from ling.domains.intent.self_source import source_visibility
from ling.infra.db import session_scope
from ling.infra.models import MemoryRow, Message, utcnow
from ling.settings.service import published_memory_policy
from tests.integration.test_audience_snapshot import _window


async def test_intent_rechecks_message_and_both_retention_limits(logged_in):
    window = await _window(logged_in)
    actor, owner = logged_in.settings.actor_id, logged_in.subject_id
    async with session_scope() as db:
        limit = (await published_memory_policy(db)).max_retention_days
        db.add(Message(
            id="pencil", window_id=window, role="user", text="铅笔", sequence=1,
            state="completed", origin="user_statement",
        ))
        await db.flush()
        for key, age, retention in (("fresh", 0, 1), ("old", 2, 1), ("over", limit + 1, limit + 5)):
            db.add(MemoryRow(
                id=key, kind="assertion", text="铅笔", subject_id=owner,
                visibility="subject_private", origin="user_statement",
                source_visibility="subject_private", source_window_id=window,
                source_message_id="pencil", created_at=utcnow() - timedelta(days=age),
                retention_days=retention,
            ))

    async def visible(key):
        async with session_scope() as db:
            return await source_visibility(
                db, actor=actor, ref=f"memory:{key}", window_id=window, subject_id=owner, kind="act",
            )

    assert await visible("fresh") == "subject_private"
    assert await visible("old") is None
    assert await visible("over") is None
    async with session_scope() as db:
        (await db.get(Message, "pencil")).retracted_at = utcnow()
    assert await visible("fresh") is None
