"""Existing invited editions stay intact, and a downgrade must respect any live trials."""

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from ling.infra.models import User, Window, WorkEvent, WorkRow, utcnow
from ling.infra.work_trial import WorkTrial
from tests.integration.test_migrations import (
    _current_version,
    _execute,
    _fetch,
    _run_alembic,
    _temporary_database,
)

BEFORE = "0176_study"
AFTER = "0177_trial"


async def _seed(url, *, trial=False):
    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine) as db, db.begin():
            if trial:
                db.add(WorkTrial(
                    work_id="w", invitation_seq=2, id="once", actor_id="a", owner_id="u",
                    subject_id="s", invitation_id="sent", reply_id="reply", source="identity",
                    authorization="specific", created_at=utcnow(), state="pending",
                    expires_at=utcnow() + timedelta(days=1),
                ))
                return
            db.add(User(id="u", username="owner", password_hash="fixture", role="owner", subject_id="s"))
            db.add(Window(id="chat", actor_id="a", persona_id="author", subject_id="s",
                          visibility="subject_private", title="读者"))
            db.add(WorkRow(
                id="w", actor_id="a", request_key="story", fingerprint="fp", state="completed",
                source={"invitation": {"event": 2, "opportunity": "permission"}},
                objective="旧稿", requirements="", budget=5, spent=2,
            ))
            await db.flush()
            # Seed the 0176 schema without fields introduced by later revisions.
            await db.execute(text("""
                INSERT INTO messages (id, window_id, role, text, sequence, state, origin, attempt,
                                      created_at, reply_to_message_id)
                VALUES ('sent', 'chat', 'actor', '来读一读？', 1, 'completed', 'model_inference', 1, now(), NULL),
                       ('reply', 'chat', 'user', '雨声很好', 2, 'completed', 'user_statement', 1, now(), 'sent')
            """))
            db.add(WorkEvent(work_id="w", seq=1, revision=1, kind="write", data={"body": "雨滴"}))
            db.add(WorkEvent(work_id="w", seq=2, revision=1, kind="invitation_allowed", data={"ref": 1}))
    finally:
        await engine.dispose()


def test_old_edition_gets_no_trial_and_existing_permission_is_protected():
    with _temporary_database() as url:
        _run_alembic("upgrade", url, BEFORE)
        asyncio.run(_seed(url))
        query = "SELECT source, seq, data, updated_at FROM works JOIN work_events ON work_id=id ORDER BY seq"
        original = asyncio.run(_fetch(url, query))
        assert len(original) == 2
        _run_alembic("upgrade", url, AFTER)
        assert asyncio.run(_fetch(url, "SELECT id FROM work_trials")) == []
        assert asyncio.run(_fetch(url, query)) == original
        asyncio.run(_seed(url, trial=True))
        with pytest.raises(RuntimeError, match="仍有试改许可"):
            _run_alembic("downgrade", url, BEFORE)
        assert _current_version(url) == AFTER
        assert asyncio.run(_fetch(url, "SELECT id FROM work_trials")) == [("once",)]
        asyncio.run(_execute(url, "DELETE FROM messages WHERE id='reply'"))
        assert not asyncio.run(_fetch(url, "SELECT id FROM work_trials"))
        _run_alembic("downgrade", url, BEFORE)
        assert asyncio.run(_fetch(url, query)) == original
        _run_alembic("upgrade", url, AFTER)
        assert not asyncio.run(_fetch(url, "SELECT id FROM work_trials"))
