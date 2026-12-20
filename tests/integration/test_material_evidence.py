"""Revalidate the stored experience and its supporting activity in warm sessions."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.domains.agenda.observation import ObserveRequest
from ling.domains.agenda.observation_sources import (
    observation_dependencies,
    observation_dependencies_current,
    read_observation,
)
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, SelfExperienceRow, User, utcnow
from ling.kernel.self_view import SelfViewBuilder
from tests.integration.test_audience_snapshot import _window
from tests.integration.test_material_presence import chat_input
from tests.integration.test_self_timeline import _completed_activity

pytestmark = pytest.mark.w0_web


def _request(env):
    now = utcnow()
    return ObserveRequest(
        env.settings.actor_id,
        "solitude",
        now,
        "UTC",
        now,
        now + timedelta(hours=1),
        budget=2400,
        strict_time=True,
    )


async def test_same_content_new_revision_invalidates_even_a_cached_experience(logged_in):
    env = logged_in
    aid = await _completed_activity(env, evidence="观察台检修记录")
    q = _request(env)
    async with session_scope() as db:
        cached = await db.scalar(
            select(SelfExperienceRow).where(
                SelfExperienceRow.dedupe_key == f"activity:{aid}",
            )
        )
        assert cached
        visible = await read_observation(db, q, env.settings)
        items = tuple(i for i in visible.facts if i.source == "actual" and i.fact.key == cached.id)
        assert len(items) == 1 and "观察台检修记录" in items[0].fact.text
        bound = observation_dependencies(replace(visible, facts=items), q)
        assert bound and await observation_dependencies_current(db, env.settings, bound, now=q.now)
        async with session_scope() as other:
            stored = await other.get_one(SelfExperienceRow, cached.id)
            stored.updated_at = cached.updated_at + timedelta(seconds=1)
        assert await observation_dependencies_current(db, env.settings, bound, now=q.now) is False
        latest = await read_observation(db, q, env.settings)
        assert "观察台检修记录" in str(latest.model_facts())
        assert "观察台检修记录" not in str(
            (
                await read_observation(
                    db,
                    replace(q, budget=0),
                    env.settings,
                )
            ).model_facts()
        )


async def test_private_library_needs_owner_and_live_evidence(logged_in, monkeypatch):
    env = logged_in
    window = await _window(env)
    await _completed_activity(env, evidence="公示栏摘录", visibility="public")
    aid = await _completed_activity(env, evidence="台灯下的原稿")
    q = _request(env)
    async with session_scope() as db:
        recipient = replace(q, audience="recipient", subject_id=env.subject_id)
        text = str((await read_observation(db, recipient, env.settings)).model_facts())
        assert "公示栏摘录" in text and "台灯下的原稿" not in text

        async def self_view(session):
            return (
                await SelfViewBuilder(
                    session,
                    actor_id=q.actor_id,
                    subject_id=env.subject_id,
                    window_id=window,
                ).build()
            ).render()

        assert "台灯下的原稿" in await self_view(db)
        owner = await db.scalar(select(User).where(User.subject_id == env.subject_id))
        owner.disabled = True
        await db.flush()
        limited = await self_view(db)
        assert "公示栏摘录" in limited and "台灯下的原稿" not in limited
        owner.disabled = False
    prompt = await chat_input(env, monkeypatch, window, "library")
    assert "台灯下的原稿" in prompt and "公示栏摘录" in prompt
    async with session_scope() as db:
        cached = await db.get_one(ActivityRow, aid)
        assert "台灯下的原稿" in await self_view(db)
        async with session_scope() as other:
            row = await other.get_one(ActivityRow, aid)
            row.completion_evidence = ""
        assert cached.id == aid
        fresh = await self_view(db)
        assert "公示栏摘录" in fresh and "台灯下的原稿" not in fresh
        plan = str((await read_observation(db, _request(env), env.settings)).model_facts())
        assert "公示栏摘录" in plan and "台灯下的原稿" not in plan


@pytest.mark.parametrize("autoflush", [True, False])
async def test_caller_can_still_roll_back_its_own_evidence(logged_in, autoflush):
    env = logged_in
    aid = await _completed_activity(env, evidence="可撤销的原始回执")
    window = await _window(env)
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        old = row.completion_evidence
        row.completion_evidence = ""
        with nullcontext() if autoflush else db.no_autoflush:
            view = await SelfViewBuilder(
                db,
                actor_id=env.settings.actor_id,
                subject_id=env.subject_id,
                window_id=window,
            ).build()
        assert "可撤销的原始回执" not in view.render()
        assert row.completion_evidence == ""
        await db.rollback()
    async with session_scope() as db:
        assert (await db.get_one(ActivityRow, aid)).completion_evidence == old
        observed = await read_observation(db, _request(env), env.settings)
        assert "可撤销的原始回执" in str(observed.model_facts())
