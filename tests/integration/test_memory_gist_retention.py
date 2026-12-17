"""A shorter retention horizon must take effect without waiting for cleanup."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select, update

from ling.domains.audience import AudienceSnapshot
from ling.domains.conversation.context_sources import context_sources_available
from ling.domains.memory.gist_store import projections_current
from ling.infra.db import session_scope
from ling.infra.models import MemoryGist, MemoryGistBatch, Message
from ling.kernel.continuity_sharing import _recollection
from ling.kernel.memory_tools import recall_memory_lookup
from tests.integration.conftest import TestEnv
from tests.integration.test_memory_gist_library import BASE
from tests.integration.test_memory_gists import GIST, consolidate
from tests.integration.test_memory_policy import _publish

pytestmark = pytest.mark.w0_web


async def test_one_horizon_for_confirmed_and_original_backed_experiences(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    subject, client = logged_in.subject_id, logged_in.client
    cases = {}
    for i, name in enumerate(["earlier", "fresh", "ordinary"]):
        window = await consolidate(logged_in, monkeypatch)
        item, = [r for r in (await client.get(BASE)).json()["items"] if r["kind"] == "live"]
        text = GIST
        if name != "ordinary":
            text = "记得雨后那排路灯。"
            path = f"{BASE}/{item['id']}/retain"
            data = {"title": "雨里的街", "gist": text, "revision": item["revision"]}
            review = (await client.post(path, json=data)).json()
            result = await client.post(path, json={**data, "ticket": review["ticket"]})
            assert result.status_code == 200
            item = result.json()
        async with session_scope() as db:
            event = await db.get_one(MemoryGist, item["id"])
            batch = await db.get_one(MemoryGistBatch, event.batch_id)
            if name != "fresh":
                batch.last_at -= timedelta(days=2)
                event.mentioned_at -= timedelta(days=2)
                await db.execute(update(Message).where(Message.window_id == window).values(
                    created_at=Message.created_at - timedelta(days=2),
                ))
            ref = f"gist:{batch.id}:{batch.version}"
            reply = f"response_{i}"
            db.add(Message(
                id=reply, window_id=window, role="actor", text="有点印象。",
                sequence=100, context_sources=[ref],
            ))
            audience = await AudienceSnapshot.freeze(
                db, subject_id=subject, window_id=window, window_visibility="subject_private",
            )
            cases[name] = (event.id, ref, reply, audience, text)

    for days in (30, 1):
        await _publish(logged_in, {"memory": {"max_retention_days": days}})
        visible = {r["id"] for r in (await client.get(BASE)).json()["items"]}
        async with session_scope() as db:
            shareable = set(await db.scalars(_recollection(days)))
            replies = set(await db.scalars(select(Message.id).where(
                Message.role == "actor", context_sources_available(Message),
            )))
            # No maintenance has run. Positive controls prove each reader was active.
            for name, (key, ref, reply, audience, text) in cases.items():
                current = await projections_current(
                    db, sources=[ref], subject_id=subject, window_id=audience.window_id,
                )
                recalled = await recall_memory_lookup({"query": "路灯"}, audience=audience)
                expected = days == 30 or name == "fresh"
                assert {
                    "library": key in visible, "recall": text in recalled, "sharing": key in shareable,
                    "in_flight": current, "history": reply in replies,
                } == dict.fromkeys(("library", "recall", "sharing", "in_flight", "history"), expected), name


@pytest.mark.parametrize("days", [30, 1])
async def test_history_resumes_across_a_changed_retention_boundary(logged_in: TestEnv, days: int) -> None:
    """An expired first page must not swallow the next eligible message."""
    from ling.domains.memory.gist_store import schedule
    from ling.infra.gist_privacy import available_batch
    from ling.infra.models import Window, utcnow
    from ling.settings.service import published_memory_policy
    from tests.integration.test_memory_gists import submit
    from tests.integration.test_memory_policy import _new_session

    window = await _new_session(logged_in)
    await submit(logged_in, window, "昨天去了湖边看白鹭。")
    await submit(logged_in, window, "回程在车上听到了熟悉的曲子。")
    await _publish(logged_in, {"memory": {"gist_mode": "active", "max_retention_days": 30}})
    async with session_scope() as db:
        early, later = list(await db.scalars(select(Message).where(
            Message.window_id == window, Message.role == "user",
        ).order_by(Message.sequence)))
        early.created_at = utcnow() - timedelta(hours=25)
        later.created_at = utcnow() - timedelta(hours=23)
        batch = await schedule(
            db, subject_id=logged_in.subject_id, window=await db.get_one(Window, window),
            policy=await published_memory_policy(db), source=early, reply=None, historical=True,
        )
        assert batch and batch.message_ids == [early.id]
        a, b, original = early.id, later.id, batch.id
    await _publish(logged_in, {"memory": {"max_retention_days": days}})
    result = await logged_in.client.post(BASE + "/refresh", json={"action": "history"})
    assert result.status_code == 200 and result.json()["queued"] == 1
    async with session_scope() as db:
        batches = list(await db.scalars(select(MemoryGistBatch).where(
            MemoryGistBatch.window_id == window, available_batch(ready=False, retention_days=days),
        )))
        assert len(batches) == 1
        assert batches[0].message_ids == ([a, b] if days == 30 else [b])
        assert (batches[0].id == original) == (days == 30)
