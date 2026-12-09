"""旧候选经 0121 升级，再交给正常的意向与投递 worker。"""

import importlib
from datetime import timedelta

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text

from ling import worker
from ling.domains.intent.service import IntentService
from ling.infra.db import dispose_engine, init_engine, session_scope
from ling.infra.models import IntentRow, ProactiveOpportunity
from tests.integration.test_proactive_dispatch import (
    ACTOR,
    SAFE_NOW,
    SUBJ,
    _Connector,
    _dispatch,
    _window,
)

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("later_state", ["candidate", "uncertain"])
async def test_old_candidates_upgrade_restart_and_dispatch(logged_in, monkeypatch, later_state):
    monkeypatch.setattr(worker, "utcnow", lambda: SAFE_NOW)
    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)
    window = await _window()
    async with session_scope() as db:
        item = await IntentService(db, actor_id=ACTOR).propose(
            kind="reach_out",
            goal="看完后聊聊",
            source_kind="event",
            source_ref="test-seed",
            subject_id=SUBJ,
            window_id=window,
            not_before=SAFE_NOW,
            expires_at=SAFE_NOW + timedelta(days=1),
        )
        ref = f"intent:{item.intent_id}"
        cases = [
            ("other-reason", ACTOR, "activity_done", "rejected"),
            ("other-actor", "other", "intent_due", "candidate"),
            ("first", ACTOR, "intent_due", "candidate"),
            ("later", ACTOR, "intent_due", later_state),
        ]
        if later_state == "uncertain":
            cases.append(cases.pop(0))
        for i, (key, actor, reason, state) in enumerate(cases):
            db.add(
                ProactiveOpportunity(
                    id=key,
                    actor_id=actor,
                    subject_id=SUBJ,
                    source_event_id=ref,
                    reason_code=reason,
                    kind="reach_out",
                    reason="问候",
                    draft_text="那本书看完了。",
                    state=state,
                    expires_at=SAFE_NOW + timedelta(hours=2),
                    created_at=SAFE_NOW - timedelta(minutes=10 - i),
                    delivery_operation_id="attempt-1" if state == "uncertain" else None,
                    delivery_state="uncertain" if state == "uncertain" else None,
                )
            )
        await db.flush()
        # Each PostgreSQL fixture owns its schema. Reconstruct the four touched 0120 tables.
        assert (await db.scalar(text("select current_schema()"))) == logged_in.schema
        await db.execute(text("DROP TABLE actor_intent_notes"))
        for table in ("activities", "deferred_replies", "desktop_tasks"):
            await db.execute(text(f"ALTER TABLE {table} DROP COLUMN intent_id"))
        await db.execute(text("ALTER TABLE intents DROP COLUMN handoff_ref"))
        migration = importlib.import_module("migrations.versions.0121_intent_handoffs")

        def upgrade(connection):
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()

        await (await db.connection()).run_sync(upgrade)

    await dispose_engine()
    init_engine(logged_in.settings)
    await worker.handle_intent_tick({})
    await worker.handle_intent_tick({})
    async with session_scope() as db:
        rows = dict(
            (await db.execute(select(ProactiveOpportunity.id, ProactiveOpportunity.state))).all()
        )
        assert rows["other-actor"] == "candidate" and rows["other-reason"] == "rejected"
        expected = "later" if later_state == "uncertain" else "first"
        assert {rows["first"], rows["later"]} == {"rejected", later_state}
        assert (await db.get(IntentRow, item.intent_id)).handoff_ref == f"opportunity:{expected}"

    connector = _Connector()
    await _dispatch(connector)
    await dispose_engine()
    init_engine(logged_in.settings)
    await _dispatch(connector)
    assert [m.text for m in connector.sent] == (
        [] if later_state == "uncertain" else ["那本书看完了。"]
    )
    async with session_scope() as db:
        selected = await db.get(ProactiveOpportunity, expected)
        assert selected.state == ("uncertain" if later_state == "uncertain" else "sent")
        if later_state == "uncertain":
            assert selected.delivery_operation_id == "attempt-1" and selected.sent_at is None
