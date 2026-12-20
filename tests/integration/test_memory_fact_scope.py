"""A correction can replace facts only within the same evidence and audience scope."""

from datetime import UTC, datetime, timedelta

import pytest

from ling.contracts.v1 import MemoryProposal, Origin, Visibility
from ling.domains.audience import visibility_set
from ling.domains.memory.service import MemoryService
from ling.infra.db import session_scope
from ling.infra.models import MemoryRow
from ling.kernel.memory_tools import recall_current_fact
from tests.integration.conftest import TestEnv
from tests.integration.test_audience_snapshot import _snapshot, _window
from tests.integration.test_identity_binding import _other_subject

pytestmark = pytest.mark.w0_web

SUBJECT = "subject_private"
WINDOW = "window_private"
GROUP = "group_scope"
PUBLIC = "public"
OLD = "木棉书屋"
NEW = "松影资料室"


async def _write(
    subject: str, window: str | None, value: str, at: datetime, *,
    scope=(WINDOW, SUBJECT), operation="change", turn=None,
):
    async with session_scope() as db:
        return await MemoryService(db).propose(
            MemoryProposal(
                proposal_id=f"place-{value}", kind="assertion", text=f"用户在{value}工作",
                origin=Origin.user_statement, visibility=Visibility(scope[0]), source_event_ids=[f"event-{value}"],
            ),
            subject_id=subject, source_window_id=window, source_visibility=scope[1],
            slot="works_at", value=value, occurred_at=at, fact_operation=operation, turn_id=turn,
        )


async def _current(env, window):
    audience = await _snapshot(env, window)
    async with session_scope() as db:
        result = await MemoryService(db).recall(
            subject_id=env.subject_id, visibility_allow=visibility_set(audience),
            query="工作地点", fact_slot="works_at", audience=audience, record_log=False,
        )
        return [hit.memory_id for hit in result.hits]


async def _pair(old_id, new_id):
    assert old_id and new_id and old_id != new_id
    async with session_scope() as db:
        old = await db.get_one(MemoryRow, old_id)
        new = await db.get_one(MemoryRow, new_id)
        assert (old.value, new.value) == (OLD, NEW)
        return old, new


def _independent(old, new):
    for row in (old, new):
        assert row.supersedes is None and row.superseded_by is None
        assert row.valid_until is None and not row.retracted and row.retracted_at is None


@pytest.mark.parametrize("visibility,source,shared", [
    (WINDOW, SUBJECT, False), (SUBJECT, WINDOW, False),
    (WINDOW, WINDOW, False), (SUBJECT, SUBJECT, True),
])
@pytest.mark.parametrize("reverse", [False, True], ids=["ordered", "late-original"])
async def test_new_job_respects_both_window_scopes(
    logged_in: TestEnv, visibility: str, source: str, shared: bool, reverse: bool,
):
    env = logged_in
    left, right = await _window(env), await _window(env)
    now = datetime.now(UTC)
    items = [(left, OLD, now - timedelta(hours=1)), (right, NEW, now - timedelta(minutes=5))]
    ids = {}
    for window, value, at in reversed(items) if reverse else items:
        ids[value] = await _write(env.subject_id, window, value, at, scope=(visibility, source))
    old, new = await _pair(ids[OLD], ids[NEW])
    assert (old.visibility, old.source_visibility) == (new.visibility, new.source_visibility) == (visibility, source)
    assert (old.source_window_id, new.source_window_id) == (left, right)
    if shared:
        assert old.valid_until == new.valid_from and not old.retracted
        assert old.superseded_by == new.id and new.supersedes == old.id
    else:
        _independent(old, new)
    assert await _current(env, left) == [new.id if shared else old.id]
    assert await _current(env, right) == [new.id]


@pytest.mark.parametrize("same", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
async def test_correction_may_retract_only_its_own_window(logged_in: TestEnv, same: bool, reverse: bool):
    env = logged_in
    left = await _window(env)
    right = left if same else await _window(env)
    now = datetime.now(UTC)
    items = [(left, OLD, now - timedelta(hours=1), "change"), (right, NEW, now, "correct")]
    ids = {}
    for window, value, at, operation in reversed(items) if reverse else items:
        ids[value] = await _write(env.subject_id, window, value, at, operation=operation)
    old, new = await _pair(ids[OLD], ids[NEW])
    if same:
        assert old.retracted and old.retract_reason == "user_correction"
        assert old.superseded_by == new.id and new.supersedes == old.id
    else:
        _independent(old, new)
    assert await _current(env, left) == [new.id if same else old.id]
    assert await _current(env, right) == [new.id]


@pytest.mark.parametrize("first,second", [
    ((SUBJECT, SUBJECT), (WINDOW, SUBJECT)), ((WINDOW, SUBJECT), (SUBJECT, SUBJECT)),
    ((WINDOW, SUBJECT), (WINDOW, WINDOW)), ((SUBJECT, WINDOW), (WINDOW, SUBJECT)),
    ((SUBJECT, PUBLIC), (SUBJECT, SUBJECT)),
])
async def test_same_window_does_not_merge_different_record_or_source_scopes(logged_in: TestEnv, first, second):
    env = logged_in
    left, right = await _window(env), await _window(env)
    now = datetime.now(UTC)
    initial = await _write(env.subject_id, left, OLD, now - timedelta(hours=1), scope=first)
    recent = await _write(env.subject_id, left, NEW, now, scope=second, operation="correct")
    old, new = await _pair(initial, recent)
    _independent(old, new)
    assert await _current(env, left) == [new.id]
    across = [item.id for item in (new, old) if WINDOW not in (item.visibility, item.source_visibility)]
    assert await _current(env, right) == across[:1]


@pytest.mark.parametrize("scope", [(GROUP, PUBLIC), (PUBLIC, GROUP), (GROUP, GROUP)])
async def test_different_groups_never_share_a_revision(logged_in: TestEnv, scope):
    env = logged_in
    left, right = await _window(env, visibility=GROUP), await _window(env, visibility=GROUP)
    now = datetime.now(UTC)
    first = await _write(env.subject_id, left, OLD, now - timedelta(hours=1), scope=scope)
    second = await _write(env.subject_id, right, NEW, now, scope=scope, operation="correct")
    old, new = await _pair(first, second)
    _independent(old, new)
    if scope[1] == PUBLIC:
        assert await _current(env, left) == [old.id]
        assert await _current(env, right) == [new.id]
    else:
        # These two rows have no group source receipt.
        assert await _current(env, left) == await _current(env, right) == []


@pytest.mark.parametrize("scope,location", [
    ((WINDOW, SUBJECT), None), ((SUBJECT, WINDOW), None), ((WINDOW, WINDOW), ""),
    ((GROUP, GROUP), "  "), ((GROUP, PUBLIC), None),
])
async def test_missing_location_cannot_establish_a_match(logged_in: TestEnv, scope, location):
    subject = logged_in.subject_id
    now = datetime.now(UTC)
    first = await _write(subject, location, OLD, now - timedelta(hours=1), scope=scope)
    second = await _write(subject, location, NEW, now, scope=scope, operation="correct")
    _independent(*await _pair(first, second))


@pytest.mark.parametrize("missing_first", [True, False])
async def test_unlocated_fact_does_not_replace_located_fact(logged_in: TestEnv, missing_first: bool):
    env = logged_in
    here = await _window(env)
    now = datetime.now(UTC)
    first = await _write(env.subject_id, None if missing_first else here, OLD, now - timedelta(hours=1))
    second = await _write(env.subject_id, here if missing_first else None, NEW, now, operation="correct")
    _independent(*await _pair(first, second))
    assert await _current(env, here) == [second if missing_first else first]


async def test_same_group_can_correct_its_public_source(logged_in: TestEnv):
    env = logged_in
    group = await _window(env, visibility=GROUP)
    now = datetime.now(UTC)
    first = await _write(env.subject_id, group, OLD, now - timedelta(hours=1), scope=(GROUP, PUBLIC))
    second = await _write(env.subject_id, group, NEW, now, scope=(GROUP, PUBLIC), operation="correct")
    old, new = await _pair(first, second)
    assert old.retracted and old.superseded_by == new.id and new.supersedes == old.id
    assert await _current(env, group) == [new.id]


async def test_two_subjects_in_one_group_keep_independent_values(logged_in: TestEnv):
    group = await _window(logged_in, visibility=GROUP)
    other = await _other_subject()
    now = datetime.now(UTC)
    first = await _write(logged_in.subject_id, group, OLD, now - timedelta(hours=1), scope=(GROUP, GROUP))
    second = await _write(other, group, NEW, now, scope=(GROUP, GROUP), operation="correct")
    _independent(*await _pair(first, second))


@pytest.mark.parametrize("state", ["revoked", "expired", "active"])
async def test_current_cross_device_grant_does_not_widen_a_window_limited_source(
    logged_in: TestEnv, state: str,
):
    env = logged_in
    left, right = await _window(env), await _window(env)
    now = datetime.now(UTC)
    # The actor-private fact may be read across windows only with a current grant.
    async def grant(value, *, until=None):
        response = await env.client.put("/v1/consents", json={
            "scope": "memory.cross_device", "granted": value, "valid_until": until,
        })
        assert response.is_success

    await grant(True)
    initial = await _write(env.subject_id, left, OLD, now - timedelta(hours=2), scope=("actor_private", SUBJECT))
    assert await _current(env, right) == [initial]
    until = (now - timedelta(minutes=1)).isoformat() if state == "expired" else None
    await grant(state != "revoked", until=until)
    recent = await _write(
        env.subject_id, right, NEW, now - timedelta(hours=1), scope=("actor_private", SUBJECT), operation="correct",
    )
    old, new = await _pair(initial, recent)
    assert old.visibility == new.visibility == "actor_private"
    if state == "active":
        assert old.retracted and old.superseded_by == new.id and new.supersedes == old.id
        assert await _current(env, left) == [new.id]
    else:
        _independent(old, new)
        assert await _current(env, right) == await _current(env, left) == []

    await grant(True)
    narrow = await _write(env.subject_id, left, "冬青花园", now, scope=("actor_private", WINDOW), operation="correct")
    assert await _current(env, left) == [narrow]
    assert await _current(env, right) == [recent]
    async with session_scope() as db:
        assert (await db.get_one(MemoryRow, narrow)).supersedes is None
        assert (await db.get_one(MemoryRow, recent)).superseded_by is None
    await grant(False)
    assert await _current(env, left) == await _current(env, right) == []

@pytest.mark.parametrize("mismatch", [
    "subject", "record", "source", "window", "unlocated", "event", "origin", "account", "message", "kind",
    "different-value", "same-source",
])
async def test_single_value_retry_preserves_scope_and_fact(logged_in: TestEnv, mismatch: str):
    env = logged_in
    window, other = await _window(env), await _window(env)
    old_scope = (SUBJECT, SUBJECT) if mismatch != "unlocated" else (WINDOW, SUBJECT)
    location = window if mismatch != "unlocated" else None
    at = datetime.now(UTC)
    turn = "same-turn-same-slot"
    before = await _write(env.subject_id, location, OLD, at, scope=old_scope, turn=turn)
    assert before
    audience = await _snapshot(env, other)
    visible = await recall_current_fact({"slot": "works_at"}, audience=audience)
    assert (OLD in visible) == (mismatch != "unlocated")

    # Keep the value unchanged in the scope cases. Checking only the value
    # would still copy the restricted wording into the earlier, wider record.
    value = NEW if mismatch == "different-value" else OLD
    updated = f"用户的工作地点是{value}，备注为柳叶"
    owner = await _other_subject() if mismatch == "subject" else env.subject_id
    async with session_scope() as db:
        attempted = await MemoryService(db).propose(
            MemoryProposal(
                proposal_id="retry-place", kind="episode" if mismatch == "kind" else "assertion", text=updated,
                visibility=Visibility.window_private if mismatch == "record" else Visibility(old_scope[0]),
                origin=Origin.external_observation if mismatch == "origin" else Origin.user_statement,
                source_event_ids=["different-event" if mismatch == "event" else f"event-{OLD}"],
            ),
            subject_id=owner, source_window_id=other if mismatch == "window" else location,
            source_visibility=WINDOW if mismatch == "source" else SUBJECT,
            source_account="other-account" if mismatch == "account" else None,
            source_message_id="other-message" if mismatch == "message" else None,
            slot="works_at", value=value, occurred_at=at, turn_id=turn,
        )

    rendered = await recall_current_fact({"slot": "works_at"}, audience=audience)
    if mismatch == "same-source":
        assert updated in rendered
    else:
        assert rendered == visible
    async with session_scope() as db:
        original = await db.get_one(MemoryRow, before)
        assert original.value == OLD
        assert original.text == (updated if mismatch == "same-source" else f"用户在{OLD}工作")
        assert original.superseded_by is None and original.valid_until is None
    if mismatch in {"same-source", "different-value"}:
        assert attempted == before
    else:
        assert attempted is None
