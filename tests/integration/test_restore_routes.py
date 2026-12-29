"""Collect live restrictions, roll back to a snapshot, then replay against real PostgreSQL."""

import json

import pytest
from deploy.backup.restore_full import collect_memory_privacy
from sqlalchemy import select

from ling.domains.conversation.service import ConversationService
from ling.domains.memory.restore_privacy import ForgetState
from ling.infra.db import session_scope
from ling.infra.group_identity import routes
from ling.infra.models import (
    ActorAccount,
    ArchiveReview,
    ConsentRule,
    GroupIdentity,
    IdempotencyKey,
    Message,
    PrivateContinuity,
    SessionPolicyRow,
    utcnow,
)
from ling.kernel.group_forget import erase, scope_for
from ling.kernel.restore_privacy import replay_forgetting
from tests.integration.test_archive_reproof import _prepare, _save
from tests.integration.test_group_directory import _add, _pair
from tests.integration.test_platform_window_identity import _route
from tests.integration.test_private_continuity import ROUTES, _inspect, _preview, _scope

pytestmark = pytest.mark.w0_web


def _capture(sync) -> ForgetState:
    class Stack:
        def run(self, *args):
            row = sync.connection().exec_driver_sql(args[-1]).one()
            if all(type(v) is bool for v in row):
                return "|".join("t" if v else "f" for v in row)
            return json.dumps(row[0])

    state = collect_memory_privacy(Stack())
    assert not any(key in json.dumps(state, ensure_ascii=False) for key in (
        "古典吉他", "街景", "原群发言", "暂存的草稿", "复核凭据", "其他私聊", "group_body",
    ))
    return ForgetState.model_validate_json(json.dumps(state))


@pytest.mark.parametrize("change", ["binding", "policy", "grant", "direction", "none"])
async def test_restore_does_not_revive_private_grants_or_drop_unchanged_ones(logged_in, change):
    env = logged_in
    account, source, target = await _scope(env)
    choice = await _preview(env, source, target)
    assert (await env.client.put(ROUTES, json=choice)).status_code == 200
    assert (await _inspect(env, target))[0] == (True, True)
    async with session_scope() as db:
        snapshot = await db.begin_nested()
        if change == "binding":
            (await db.get_one(ActorAccount, account)).revoked_at = utcnow()
        elif change == "policy":
            policy = await db.get_one(SessionPolicyRow, env.subject_id)
            policy.mode, policy.revision = "per_window", policy.revision + 1
        elif change == "grant":
            grant = await db.scalar(select(ConsentRule).where(
                ConsentRule.scope == "memory.cross_device", ConsentRule.subject_id == env.subject_id,
            ))
            grant.granted = False
        elif change == "direction":
            row = await db.get_one(PrivateContinuity, env.subject_id)
            row.choices = {key: dict(entry, enabled=False) for key, entry in row.choices.items()}
            row.revision += 1
        await db.flush()
        latest = await db.run_sync(_capture)
        await snapshot.rollback()
        await replay_forgetting(db, latest)
        stamp = (await db.get_one(PrivateContinuity, env.subject_id)).revision
        await replay_forgetting(db, latest)
        assert (await db.get_one(PrivateContinuity, env.subject_id)).revision == stamp
    assert (await _inspect(env, target))[0] == ((True, True) if change == "none" else (False, False))
    if change == "direction":
        # The user can still give a fresh explicit consent after restoration.
        fresh = await _preview(env, source, target)
        assert (await env.client.put(ROUTES, json=fresh)).status_code == 200
        assert (await _inspect(env, target))[0] == (True, True)


async def test_restore_revoked_import_review_stays_closed(logged_in):
    path, args, _ = await _prepare(logged_in)
    await _save(logged_in, path, args)
    assert (await _inspect(logged_in, args["target"]))[0] == (True, True)
    async with session_scope() as db:
        snapshot = await db.begin_nested()
        (await db.scalar(select(ArchiveReview).where(ArchiveReview.ended_at.is_(None)))).ended_at = utcnow()
        await db.flush()
        latest = await db.run_sync(_capture)
        await snapshot.rollback()
        await replay_forgetting(db, latest)
    assert (await _inspect(logged_in, args["target"]))[0] == (False, False)


async def test_group_forgetting_with_unsourced_actor_and_user_and_other_group_recall(logged_in):
    env = logged_in
    gid, a, b = await _pair(env)
    first = await _add(env, a, "原群发言", utcnow())
    other, _ = await _route(env, account="100001", group="97123")
    later = await _add(env, other, "group_body", utcnow())
    safe = await _add(env, other, "不相关记录", utcnow())
    async with session_scope() as db:
        sent = await ConversationService(db, actor_id=env.settings.actor_id).add_message(
            b, role="actor", text="暂存的草稿",
        )
        await db.flush()
        snapshot = await db.begin_nested()
        g = await db.get_one(GroupIdentity, gid)
        await erase(db, g, scope_for(await routes(db, gid, history=True), env.subject_id))
        when = utcnow()
        (await db.get_one(Message, later)).retracted_at = when
        db.add(IdempotencyKey(id="withdrawn", key="100001:908", scope="connector:onebot:default:recall"))
        await db.flush()
        latest = await db.run_sync(_capture)
        await snapshot.rollback()
        assert not (await db.get_one(Message, first)).memory_hidden_at
        for _ in range(2):
            await replay_forgetting(db, latest)
            for mid in (first, sent.message_id):
                row = await db.get_one(Message, mid, populate_existing=True)
                assert row.memory_hidden_at
            assert (await db.get_one(Message, later)).retracted_at == when
            assert (await db.get_one(Message, safe)).memory_hidden_at is None
            assert (await db.get_one(GroupIdentity, gid)).settings["forgotten"][env.subject_id]["generation"] == 1
            assert (await db.scalars(select(IdempotencyKey.key).where(
                IdempotencyKey.scope == "connector:onebot:default:recall",
            ))).all() == ["100001:908"]


async def test_restoring_a_pre_transfer_backup_cannot_reenable_the_retired_account(logged_in):
    env = logged_in
    gid, a, b = await _pair(env)
    async with session_scope() as db:
        group = await db.get_one(GroupIdentity, gid)
        group.primary_window = a
        await db.flush()
        snapshot = await db.begin_nested()
        group.primary_window = b
        group.settings = {"held_instances": ["default"], "handover": {"request": "later-transfer"},
                          "contexts": {"p": {"advice": "其他私聊"}}}
        await db.flush()
        latest = await db.run_sync(_capture)
        await snapshot.rollback()
        await replay_forgetting(db, latest)
        restored = await db.get_one(GroupIdentity, gid)
        assert restored.primary_window == a and restored.paused
        assert restored.settings == {"held_instances": ["default"]}
        assert not next(row.usable for row in await routes(db, gid) if row.window.id == a)
        stamp = restored.revision
        await replay_forgetting(db, latest)
        assert (await db.get_one(GroupIdentity, gid)).revision == stamp


async def test_group_forget_after_correcting_a_window_does_not_wipe_an_older_unpartitioned_copy(logged_in):
    from ling.infra.group_identity import correct

    env = logged_in
    gid, a, _ = await _pair(env)
    first = await _add(env, a, "实际属于别的群", utcnow())
    second = await _add(env, a, "原群发言", utcnow())
    async with session_scope() as db:
        snapshot = await db.begin_nested()
        group = await db.get_one(GroupIdentity, gid)
        source = next(row.source for row in await routes(db, gid) if row.window.id == a)
        seq = (await db.get_one(Message, first)).sequence
        assert await correct(db, group=group, subject=env.subject_id, source_id=source.id,
                             start=seq, end=seq, excluded=True)
        await erase(db, group, scope_for(await routes(db, gid, history=True), env.subject_id))
        await db.flush()
        latest = await db.run_sync(_capture)
        await snapshot.rollback()
        with pytest.raises(ValueError, match="restored_group_forget_interval_mismatch"):
            async with db.begin_nested():
                await replay_forgetting(db, latest)
        for mid in (first, second):
            assert not (await db.get_one(Message, mid, populate_existing=True)).memory_hidden_at
