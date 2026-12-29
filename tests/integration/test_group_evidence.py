"""One group conversation cannot borrow an unproved vocabulary or a personal viewpoint."""

import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.domains.group_audience import group_binding
from ling.domains.memory.group_jargon import (
    export_group_ids,
    extract_group_jargon,
    learned_sources,
    save_culture_settings,
    save_manual_jargon,
)
from ling.infra.db import session_scope
from ling.infra.group_jargon import GroupJargon
from ling.infra.models import GroupSource, Message, RelationshipEvent, Window, utcnow
from ling.kernel.context import ContextCompiler
from ling.kernel.pending_reply import projections_current
from ling.kernel.relationship_review import record
from ling.ports.channel import GroupHistoryAccess
from ling.ports.config import MemoryPolicy
from tests.integration.test_group_directory import _add, _pair

pytestmark = pytest.mark.w0_web


async def _prepare(env):
    group, a, b = await _pair(env)
    now = utcnow().replace(microsecond=0)
    mid = await _add(env, a, "大家都说要去看晨雾开灯", now)
    another = await _add(env, a, "那就周末一起出发", now)
    aside = await _add(env, a, "副本绝不学习", now)
    async with session_scope() as db:
        await AwarenessService(db).set_mode(env.subject_id, IsolationMode.continuous)
        settings = await save_culture_settings(db, "97888", {"jargon_learning_enabled": True})
        settings.updated_at = now - timedelta(minutes=2)
        for key in [mid, another, aside]:
            row = await db.get_one(Message, key)
            row.sender_subject_id = env.subject_id
            row.created_at = now
            row.recovery_record_only = key == aside
    return group, a, b, mid, another, int(now.timestamp())


async def _compile(db, env, wid, *ids):
    view = GroupHistoryAccess(wid, frozenset(ids)) if ids else None
    output = await ContextCompiler(
        db, group_history=view, actor_id=env.settings.actor_id, memory_policy=MemoryPolicy(),
    ).compile(subject_id=env.subject_id, window_id=wid, is_group=True, user_text="想知道咱们群说的晨雾开灯是什么意思？")
    return "\n".join(m.content for m in output.messages), set(output.context_sources)


async def test_make_and_recheck_only_terms_with_originals(logged_in):
    env = logged_in
    group, a, b, mid, second, bucket = await _prepare(env)

    async def generate(_, text):
        assert "副本绝不学习" not in text and "周末" in text and "晨雾开灯" in text
        return json.dumps([dict(term="晨雾开灯", meaning="黎明集合的暗号", visibility="cross_group_ok")])

    await extract_group_jargon(group_id="97888", window_id=a, slice_id="slice", bucket=bucket, generate=generate)
    async with session_scope() as db:
        word = await db.scalar(select(GroupJargon))
        assert word and learned_sources(word) == {mid, second} and word.evidence["group"] == group
        assert not await export_group_ids(db, current_group=None, text="晨雾开灯", direct=True)
        for invalid in [(), (mid,), (second,)]:
            assert "黎明集合" not in (await _compile(db, env, b, *invalid))[0]
        prompt, refs = await _compile(db, env, b, mid, second)
        assert "黎明集合" in prompt and any(key.startswith("group_word:") for key in refs)
        assert {"shared:" + mid, "shared:" + second} <= refs

        async def valid():
            return await projections_current(
                db, sources=refs, window_id=b, subject_id=env.subject_id, group_sources=frozenset({mid, second}),
            )

        assert await valid()
        (await db.get_one(Message, second)).recalled_at = utcnow()
        await db.flush()
        assert not await valid()
        assert "黎明集合" not in (await _compile(db, env, b, mid, second))[0]
        await save_manual_jargon(db, "97888", "晨雾开灯", {"meaning": "作者独立说明"})
        assert "作者独立说明" in (await _compile(db, env, b))[0]
        assert not await valid()


async def test_correction_during_extraction_discards_result(logged_in):
    _, a, _, _, _, bucket = await _prepare(logged_in)

    async def generate(_, text):
        async with session_scope() as db:
            (await db.scalar(select(GroupSource).where(GroupSource.window_id == a))).excluded = True
        return json.dumps([dict(term="晨雾开灯", meaning="不应写回")])

    await extract_group_jargon(group_id="97888", window_id=a, slice_id="late", bucket=bucket, generate=generate)
    async with session_scope() as db:
        assert not await db.scalar(select(GroupJargon))


async def test_show_earlier_group_perspective_only_while_complete_and_not_cleared(logged_in):
    env = logged_in
    group, a, b, mid, second, _ = await _prepare(env)
    async with session_scope() as db:
        original = await db.get_one(Window, a)
        persona = (await group_binding(db, original, None)).persona_id
        prefix = ("audience:group_scope", "persona:" + persona, "revision:group")
        assert await record(
            db, window=original, subject_id=env.subject_id, group=True, task_id="old-review",
            note=json.dumps({"view": "交换画稿让我放松"}, ensure_ascii=False),
            refs=(*prefix, "window:" + a, "message:" + mid, "message:" + second),
        )
        await db.flush()
        row = await db.scalar(select(RelationshipEvent).where(RelationshipEvent.kind == "group_view"))
        assert row.target_group_id == group and row.subject_id == a
        assert "交换画稿" not in (await _compile(db, env, b, mid))[0]
        prompt, sources = await _compile(db, env, b, mid, second)
        assert "交换画稿" in prompt and any(key.startswith("group_view:") for key in sources)
        assert "shared:" + second in sources and "shared:" + mid in sources

        async def valid():
            return await projections_current(
                db, sources=sources, window_id=b, subject_id=env.subject_id, group_sources=frozenset({mid, second}),
            )

        assert await valid()
        assert await record(
            db, window=await db.get_one(Window, b), subject_id=env.subject_id, group=True, task_id="clear-local",
            note="{}", refs=(*prefix, "window:" + b, "reason:clear"),
        )
        await db.flush()
        assert not await valid()
        assert "交换画稿" not in (await _compile(db, env, b, mid, second))[0]


async def test_previous_member_request_needs_the_actual_sender_and_stays_revocable(logged_in):
    from ling.domains.relationship.preferences import save_preference
    from ling.infra.models import Subject

    env = logged_in
    _, a, b, mid, second, _ = await _prepare(env)
    async with session_scope() as db:
        db.add(Subject(id="other-author"))
        await db.flush()
        (await db.get_one(Message, second)).sender_subject_id = "other-author"
        await db.flush()
        for text, source in (("青石巷口", mid), ("不应带入的花园", second)):
            await save_preference(
                db, actor_id=env.settings.actor_id, subject_id=env.subject_id, scope=a, kind="boundary",
                text=text, state="active", source_message_id=source, proactive_only=False,
            )
        assert "青石巷口" not in (await _compile(db, env, b))[0]
        prompt, refs = await _compile(db, env, b, mid, second)
        assert "青石巷口" in prompt and "不应带入的花园" not in prompt
        assert "shared:" + mid in refs and any(r.startswith("group_rule:") for r in refs)
        await save_preference(
            db, actor_id=env.settings.actor_id, subject_id=env.subject_id, scope=a, kind="boundary",
            text="青石巷口", state="disabled", source_message_id=mid, proactive_only=False,
        )
        assert not await projections_current(
            db, sources=refs, subject_id=env.subject_id, window_id=b, group_sources=frozenset((mid, second)),
        )
        assert "青石巷口" not in (await _compile(db, env, b, mid, second))[0]
