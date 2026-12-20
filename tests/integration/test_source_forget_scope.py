"""Pin the write set, including rows that must survive a source withdrawal."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, select

from ling.domains.memory.restore_privacy import ForgetState
from ling.infra import models as m
from ling.infra.db import session_scope
from ling.kernel.forget_source import apply_import_forget, apply_source_forget
from ling.kernel.restore_privacy import replay_forgetting

pytestmark = pytest.mark.w0_web

NOW = datetime(2026, 1, 1, tzinfo=UTC)
LATER = NOW + timedelta(days=3650)
SOURCE = dict(subject_id="owner", window_id="home", message_id="m", turn_id="t", forgotten_at=NOW)
ARCHIVE = dict(subject_id="owner", source_key="a" * 64, forgotten_at=NOW)
TABLES = (
    m.Subject, m.Window, m.Message, m.MemorySourceForgetMarker, m.MemoryImportForgetMarker,
    m.MemoryRow, m.MemoryEpisode, m.MemoryGistBatch, m.MemoryGist, m.MemoryGraphEventRow,
    m.MemoryEntityRow, m.EntityRow, m.MemoryEmbeddingRow, m.SharedArrangement, m.SharedArrangementEvidence,
    m.IntentRow, m.ActivityRow, m.RelationshipPreference, m.RelationshipEvent, m.ProactiveOpportunity,
    m.WorkRow, m.CommitmentRow, m.AwarenessItemRow, m.OutboxEvent, m.HandoffCapsuleRow,
    m.MemoryRetrievalLog, m.WindowContext, m.PromptSnapshot,
)


async def _snapshot():
    """Read every column in a new transaction, including composite keys and cascaded rows."""
    rows = {}
    async with session_scope() as db:
        for model in TABLES:
            table = model.__table__
            for row in (await db.execute(select(table))).mappings():
                key = (model.__name__, *(row[c] for c in table.primary_key))
                rows[key] = dict(row)
    return rows


def _fact(key, subject="owner", **fields):
    return m.MemoryRow(
        id=key, text="同名资料", kind="fact", subject_id=subject,
        origin="user_statement", visibility="subject_private", **fields,
    )


def _intent(key, ref, *, subject="owner", window="home", **fields):
    return m.IntentRow(
        id=key, actor_id="actor", subject_id=subject, window_id=window, dedupe_key=key,
        goal="提醒", rationale="来源原话", source_ref=ref, **fields,
    )


def _share(key, *, subject="owner", **fields):
    return m.ProactiveOpportunity(
        id=key, actor_id="actor", subject_id=subject, kind="share", reason="缘由",
        draft_text="原草稿", expires_at=LATER, **fields,
    )


async def _seed():
    windows = (("home", "owner"), ("sibling", "owner"), ("away", "other"))
    async with session_scope() as db:
        db.add_all([m.Subject(id="owner"), m.Subject(id="other")])
        for window, owner in windows:
            db.add(m.Window(id=window, actor_id="actor", persona_id="persona", subject_id=owner))
        await db.flush()
        for message, turn, window, sender in [
            ("m", "t", "home", "owner"), ("reply", "t", "home", None),
            ("more", "t2", "home", "owner"), ("same_turn", "t", "sibling", "owner"),
            ("elsewhere", "t3", "away", "other"),
        ]:
            db.add(m.Message(
                id=message, turn_id=turn, window_id=window, sender_subject_id=sender,
                role="user" if sender else "actor", text="同一段文字",
            ))
        await db.flush()
        for window, owner in windows:
            db.add_all([
                m.WindowContext(id=window, window_id=window, summary="摘要"),
                m.MemoryRetrievalLog(id=window, window_id=window, query="旧关键词"),
                m.HandoffCapsuleRow(id=window, subject_id=owner, source_window_id=window, expires_at=LATER),
                m.PromptSnapshot(
                    id=window, actor_id="actor", window_id=window, turn_id="snapshot-" + window,
                    created_at=NOW, expires_at=LATER,
                ),
            ])
        db.add_all([
            _fact("direct", source_message_id="m", source_window_id="home"),
            _fact("by_turn", turn_id="t"),
            _fact("by_ref", source_event_ids=["message:m"]),
            _fact("by_turn_ref", source_event_ids=["other", "turn:t"]),
            _fact("next", source_message_id="more"),
            _fact("similar", source_event_ids=["message:more", "turn:t2"]),
            _fact("foreign", "other", source_message_id="m", source_event_ids=["turn:t"]),
            _fact("import", import_key=ARCHIVE["source_key"]),
            _fact("corrected", import_key=ARCHIVE["source_key"], supersedes="import"),
            _fact("another", "other", import_key="a" * 63 + "b"),
            m.MemoryGistBatch(
                id="batch", subject_id="owner", window_id="home", actor_id="actor", persona_id="persona",
                visibility="subject_private", channel="web", access_revision=1, message_ids=["more", "m"],
                last_sequence=3, last_at=NOW, valid_until=LATER,
            ),
            m.SharedArrangement(id="shared", window_id="home", created_at=NOW),
            m.ActivityRow(id="trip", actor_id="actor", kind="read", intent_id="parent"),
            _intent("parent", "msg:m", kind="activity"),
            _intent("direct", "message:m"),
            _intent("closed", "msg:m", state="fulfilled"),
            _intent("followup", "activity:trip", source_kind="activity"),
            _intent("wrong_window", "message:m", window="sibling"),
            _intent("wrong_subject", "message:m", subject="other"),
            _intent("wrong_kind", "msg:m", source_kind="activity"),
            _intent("similar", "message:more"),
            _share("intent", source_event_id="intent:direct", related_memory_id="direct"),
            _share("followup", state="drafting", source_event_id="intent:followup"),
            _share("assertion", related_memory_id="by_ref", state="bound_candidate"),
            _share("previous", related_memory_id="next"),
            _share("unrelated", source_event_id="intent:wrong_window"),
            _share("foreign", subject="other", related_memory_id="by_ref"),
            _share("sent", source_event_id="intent:direct", state="sent"),
            _share("gist", related_memory_id="gist"),
            _share("gist_sent", related_memory_id="gist", state="sent"),
        ])
        await db.flush()
        db.add_all([
            m.MemoryGist(id="gist", batch_id="batch", title="标题", gist="摘要", evidence={}, mentioned_at=NOW),
            m.SharedArrangementEvidence(
                arrangement_id="shared", message_id="m", subject_id="owner", connector_instance="fixture",
                account_ref="account", action="confirmed", sequence=1, recorded_at=NOW,
            ),
        ])
        for key, message, turn, prev in [("episode", "m", "t", None), ("later", "more", "t2", "m")]:
            db.add(m.MemoryEpisode(
                id=key, source_message_id=message, previous_message_id=prev, turn_id=turn,
                subject_id="owner", window_id="home", summary="往事", origin="user_statement",
                visibility="subject_private",
            ))
        for key in ["direct", "episode", "import", "next"]:
            db.add(m.MemoryEmbeddingRow(memory_id=key, model_id="test", dim=1, vector=[1.0]))
            db.add(m.EntityRow(id=key, subject_id="owner", name=key))
            db.add(m.MemoryEntityRow(
                memory_id=key, entity_id=key, record_type="experience" if key == "episode" else "memory",
            ))
        db.add(m.MemoryEntityRow(memory_id="direct", entity_id="next", record_type="memory"))
        for name, subject, source in [("hit", "owner", "m"), ("other", "other", "m"), ("near", "owner", "more")]:
            db.add_all([
                m.AwarenessItemRow(
                    id=name, subject_id=subject, kind="fact", text="资料", audience="private",
                    source_event_ids=["message:" + source],
                ),
                m.RelationshipPreference(
                    id=name, actor_id="actor", subject_id=subject, kind="preference", key=name, text="偏好",
                    scope="private", state="active", source_message_id=source,
                ),
                m.CommitmentRow(
                    id=name, actor_id="actor", subject_id=subject, window_id="home", text="提醒", due_at=LATER,
                    source_event_ids=["turn:t", "message:" + ("reply" if name == "hit" else source)],
                ),
                m.WorkRow(
                    id=name, subject_id=subject, actor_id="actor", window_id="home", request_key=name,
                    fingerprint=name, source={"messages": {source: "文本"}}, requirements="要求", objective="任务",
                    budget=3, progress={"step": 1}, delivery={"mode": "none"}, wake_at=LATER,
                ),
            ])
        for key, subject, kind, turn, ref in [
            ("primary", "owner", "note", "t", "message:more"),
            ("group", "other", "group_view", None, "message:m"),
            ("view", "owner", "subjective_view", None, "turn:t"),
            ("near", "owner", "note", "t2", "message:m"),
            ("other", "other", "independent", "t", "message:m"),
        ]:
            db.add(m.RelationshipEvent(
                id=key, actor_id="actor", subject_id=subject, kind=kind, turn_id=turn,
                source_event_ids=[ref], origin="observed", note="来源印象",
            ))
        for key, state, topic, payload in [
            ("pending", "pending", "memory.extract", {"turn_id": "t"}),
            ("active", "in_flight", "relationship.update", {"message_id": "m"}),
            ("done", "done", "memory.archive", {"message_id": "m"}),
            ("other", "pending", "other", {"message_id": "m"}),
            ("near", "pending", "memory.extract", {"turn_id": "t2"}),
        ]:
            db.add(m.OutboxEvent(id=key, topic=topic, state=state, payload=payload, available_at=LATER))
        for subject in ["owner", "other"]:
            db.add(m.MemoryGraphEventRow(
                id=subject, subject_id=subject, summary="投影", visibility="subject_private",
                source_visibility="subject_private", occurred_start=NOW, occurred_end=NOW, dedupe_key=subject,
            ))
    return await _snapshot()


def _expected(before, *, imported):
    rows = deepcopy(before)

    def remove(model, *ids):
        for key in ids:
            del rows[model.__name__, key]

    def change(model, key, **changes):
        rows[model.__name__, key].update(changes)

    for table in [m.WindowContext, m.PromptSnapshot, m.MemoryRetrievalLog, m.HandoffCapsuleRow]:
        remove(table, "home", "sibling")
    for key in (["import"] if imported else ["direct", "episode"]):
        del rows["MemoryEmbeddingRow", key, "test"]
        del rows["MemoryEntityRow", key, key, "experience" if key == "episode" else "memory"]
        remove(m.EntityRow, key)
    if imported:
        rows["MemoryImportForgetMarker", ARCHIVE["source_key"]] = ARCHIVE
        remove(m.MemoryRow, "import", "corrected")
        return rows

    rows["MemorySourceForgetMarker", "m"] = SOURCE
    for key in ("m", "reply"):
        change(m.Message, key, memory_hidden_at=NOW)
    del rows["MemoryEntityRow", "direct", "next", "memory"]
    remove(m.MemoryRow, "direct", "by_turn", "by_ref", "by_turn_ref")
    remove(m.MemoryEpisode, "episode")
    remove(m.MemoryGraphEventRow, "owner")
    remove(m.MemoryGistBatch, "batch")
    remove(m.MemoryGist, "gist")
    remove(m.SharedArrangement, "shared")
    remove(m.SharedArrangementEvidence, "m")
    for model in [m.CommitmentRow, m.RelationshipPreference, m.AwarenessItemRow]:
        remove(model, "hit")
    change(
        m.WorkRow, "hit", objective="", requirements="", epoch=2, wake_at=None, state="forgotten",
        source={}, delivery={}, progress={},
    )
    for key in ("primary", "view", "group"):
        change(m.RelationshipEvent, key, note=None)
    for key in ("pending", "active", "done"):
        change(
            m.OutboxEvent, key, state="done" if key == "done" else "cancelled",
            payload={"purged": True}, last_error="memory_source_forgotten",
        )
    for key in ("direct", "closed", "followup"):
        change(
            m.IntentRow, key, goal="来源已遗忘", rationale=None,
            state="fulfilled" if key == "closed" else "dropped",
        )
    for key in ("intent", "followup"):
        change(
            m.ProactiveOpportunity, key, state="rejected", reason="来源已遗忘",
            rejected_reason="来源已遗忘", draft_text=None,
        )
    for key in ("assertion", "previous", "gist"):
        change(m.ProactiveOpportunity, key, state="rejected", rejected_reason="共同经历已不可用", draft_text=None)
    change(m.ProactiveOpportunity, "gist_sent", draft_text=None)
    return rows


def _check_rows(actual, expected, *, auto_updated=()):
    assert actual.keys() == expected.keys()
    for key, values in expected.items():
        if key in auto_updated:
            # Only these UPDATE statements advance the ORM-managed clock.
            assert actual[key]["updated_at"] >= values["updated_at"]
            values = {**values, "updated_at": actual[key]["updated_at"]}
        assert actual[key] == values, key


async def _apply(db, imported):
    if imported:
        await apply_import_forget(db, **ARCHIVE)
    else:
        await apply_source_forget(db, **SOURCE)


@pytest.mark.parametrize("imported", [False, True], ids=["turn", "archive"])
async def test_exact_withdrawal_and_replay(web_env, imported):
    before = await _seed()
    expected = _expected(before, imported=imported)
    intentions = {("IntentRow", key) for key in ("direct", "closed", "followup")}
    async with session_scope() as db:
        await _apply(db, imported)
        # A reader outside the caller's transaction must still see all old rows.
        assert await _snapshot() == before
    first = await _snapshot()
    _check_rows(first, expected, auto_updated=() if imported else intentions | {("WorkRow", "hit")})

    async with session_scope() as db:
        await _apply(db, imported)
    second = await _snapshot()
    _check_rows(second, first, auto_updated=() if imported else intentions)
    state = ForgetState.model_validate({"imports": [ARCHIVE]} if imported else {"sources": [SOURCE]})
    async with session_scope() as db:
        await replay_forgetting(db, state)
    assert await _snapshot() == second


@pytest.mark.parametrize("imported", [False, True], ids=["turn", "archive"])
async def test_last_cache_failure_rolls_back_every_owner(web_env, imported):
    before = await _seed()

    def fail_after_writes(command):
        if command.is_delete and command.statement.table.name == m.HandoffCapsuleRow.__tablename__:
            connection = command.session.connection()
            marker = m.MemoryImportForgetMarker if imported else m.MemorySourceForgetMarker
            assert connection.scalar(select(marker.__table__)) is not None
            removed = "import" if imported else "direct"
            assert connection.scalar(select(m.MemoryRow.id).where(m.MemoryRow.id == removed)) is None
            if not imported:
                assert connection.scalar(select(m.IntentRow.state).where(m.IntentRow.id == "direct")) == "dropped"
            raise RuntimeError("late cache failure")

    with pytest.raises(RuntimeError, match="late cache failure"):
        async with session_scope() as db:
            event.listen(db.sync_session, "do_orm_execute", fail_after_writes)
            await _apply(db, imported)
    assert await _snapshot() == before
