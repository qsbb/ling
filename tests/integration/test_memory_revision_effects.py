"""What a new conversation actually sees after changing an earlier memory."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from ling.contracts.v1 import TurnState
from ling.domains.conversation.service import ConversationService
from ling.domains.memory import graph
from ling.domains.memory.core import CoreMemoryService
from ling.domains.memory.service import MemoryService
from ling.infra.db import session_scope
from ling.infra.models import MemoryEpisode, MemoryRow
from ling.kernel.context import ContextCompiler
from tests.integration.conftest import TestEnv
from tests.integration.test_independent_onebot import _install, _qq
from tests.integration.test_onebot_loop import FakeOneBot, _bind
from tests.integration.test_w0_web import _new_session

pytestmark = pytest.mark.w0_web


async def _context(env: TestEnv, prompt: str) -> str:
    window = await _new_session(env.client)
    async with session_scope() as db:
        compiled = await ContextCompiler(db).compile(
            subject_id=env.subject_id, window_id=window, user_text=prompt,
        )
        return "\n".join(m.content for m in compiled.messages if m.role == "system")


async def test_long_chat_pin_and_correction_preserve_every_character_before_confirming(logged_in: TestEnv) -> None:
    env = logged_in
    await _install(env, FakeOneBot())
    await _bind(env)
    original = "记住：" + "甲" * 3997 + "周一除外"
    assert (await _qq(env, 720011, original)).get("delivered")
    async with session_scope() as db:
        row = await db.scalar(select(MemoryRow).where(MemoryRow.slot == "pinned_message"))
        assert row and row.text == original
        mid = row.id
    corrected = "乙" * 4000 + "改成周三除外"
    assert (await _qq(env, 720012, f"/更正 {mid} {corrected}")).get("delivered")
    async with session_scope() as db:
        old = await db.get_one(MemoryRow, mid)
        assert old.retracted and old.superseded_by
        new = await db.get_one(MemoryRow, old.superseded_by)
        assert new.supersedes == mid and new.text == corrected


async def test_chat_correction_follows_an_existing_private_pin_and_event(logged_in: TestEnv) -> None:
    env = logged_in
    await _install(env, FakeOneBot())
    await _bind(env)
    async with session_scope() as db:
        db.add(MemoryRow(
            id="book", subject_id=env.subject_id, kind="assertion", text="我在改紫藤校刊",
            origin="user_statement", visibility="subject_private",
            source_event_ids=["event:book"],
        ))
        await db.flush()
        assert await CoreMemoryService(db).set_pin(env.subject_id, "book", True)
        await graph.build_memory_graph(db, subject_id=env.subject_id)
        events = await graph.read_graph(db, subject_id=env.subject_id, limit=10)
        event = events["events"][0]["id"]
    assert "紫藤校刊" in await _context(env, "早安")
    result = await _qq(env, 720001, "/更正 book 我在改白鹭月报")
    assert result.get("delivered")
    async with session_scope() as db:
        corrected = await db.scalar(select(MemoryRow).where(MemoryRow.supersedes == "book"))
        assert corrected and corrected.text == "我在改白鹭月报"
        refreshed = await graph.read_event(db, subject_id=env.subject_id, event_id=event)
        assert refreshed and refreshed["source_ids"] == [corrected.id]
        assert corrected.source_window_id and corrected.source_message_id
        qq = corrected.source_window_id
        correction_id = corrected.source_message_id
    from ling.domains.awareness.service import AwarenessService, IsolationMode
    from ling.domains.consent.service import ConsentService
    from ling.infra.models import Message, utcnow
    from ling.kernel.pending_reply import projections_current
    from tests.integration.test_archive_gists import _compile
    from tests.integration.test_private_continuity import ROUTES, _preview

    async with session_scope() as db:
        assert (await db.get_one(Message, correction_id)).text == "/更正 book 我在改白鹭月报"
        await AwarenessService(db).set_mode(env.subject_id, IsolationMode.continuous)
        await ConsentService(db).grant(subject_id=env.subject_id, scope="memory.cross_device")
        await CoreMemoryService(db).upsert(
            subject_id=env.subject_id, label="公共提醒", text="周末有市集", scope="global",
        )
    web = await _new_session(env.client)
    assert "[固定记忆] 我在改白鹭月报" in (await _compile(env, qq, "早安"))[0]
    initial, initial_refs = await _compile(env, web, "早安")
    assert "白鹭月报" not in initial and "[公共提醒] 周末有市集" in initial
    assert not any(ref.startswith("private_core:") for ref in initial_refs)
    assert (await env.client.put(ROUTES, json=await _preview(env, qq, web))).status_code == 200
    prompt, refs = await _compile(env, web, "早安")
    assert "[固定记忆] 我在改白鹭月报" in prompt and "紫藤校刊" not in prompt
    core = {r for r in refs if r.startswith("private_core:")}
    assert core
    async with session_scope() as db:
        assert await projections_current(db, sources=core, window_id=web, subject_id=env.subject_id)
    # A third window must not inherit the authorized direction.
    assert "白鹭月报" not in await _context(env, "早安")
    revoke = {**await _preview(env, qq, web), "enabled": False, "batches": []}
    assert (await env.client.put(ROUTES, json=revoke)).status_code == 200
    assert "白鹭月报" not in (await _compile(env, web, "早安"))[0]
    async with session_scope() as db:
        assert not await projections_current(db, sources=core, window_id=web, subject_id=env.subject_id)
    local, local_refs = await _compile(env, qq, "早安")
    assert "[固定记忆] 我在改白鹭月报" in local
    local_pins = {r for r in local_refs if r.startswith("private_core:")}
    assert local_pins
    async with session_scope() as db:
        assert await projections_current(db, sources=local_pins, window_id=qq, subject_id=env.subject_id)
        (await db.get_one(Message, correction_id)).recalled_at = utcnow()
    async with session_scope() as db:
        assert not await projections_current(db, sources=local_pins, window_id=qq, subject_id=env.subject_id)
        assert await graph.read_event(db, subject_id=env.subject_id, event_id=event) is None
    assert "[固定记忆] 我在改白鹭月报" not in (await _compile(env, qq, "早安"))[0]


async def test_correction_does_not_assign_a_mixed_event_to_the_new_window(logged_in):
    env = logged_in
    await _install(env, FakeOneBot())
    await _bind(env)
    async with session_scope() as db:
        for name in ("orchid", "lily"):
            db.add(MemoryRow(
                id=name, subject_id=env.subject_id, kind="assertion", text=name,
                origin="user_statement", visibility="subject_private", source_event_ids=["event:flower"],
            ))
        await db.flush()
        await graph.build_memory_graph(db, subject_id=env.subject_id)
        events = (await graph.read_graph(db, subject_id=env.subject_id, limit=5))["events"]
        assert len(events) == 1
        key = events[0]["id"]
    assert (await _qq(env, 720002, "/更正 orchid 新的花名是铃兰")).get("delivered")
    async with session_scope() as db:
        corrected = await db.scalar(select(MemoryRow).where(MemoryRow.supersedes == "orchid"))
        assert corrected and corrected.source_window_id
        kept = await graph.read_event(db, subject_id=env.subject_id, event_id=key)
        assert kept and kept["source_ids"] == ["lily"] and "铃兰" not in str(kept)
        await graph.build_memory_graph(db, subject_id=env.subject_id)
        rebuilt = (await graph.read_graph(db, subject_id=env.subject_id, limit=5))["events"]
        assert len(rebuilt) == 2


async def _compact(env: TestEnv) -> str:
    window = await _new_session(env.client)
    async with session_scope() as db:
        conversation = ConversationService(db)
        turn = await conversation.create_turn(window, client_turn_id="original", config_revision=0)
        msg = await conversation.add_message(window, role="user", text="我喜欢蓝莓塔", turn_id=turn.id)
        await conversation.set_turn_state(turn.id, TurnState.completed)
        await MemoryService(db).record_episode(
            subject_id=env.subject_id, window_id=window, summary="关于甜点",
            source_event_ids=[f"turn:{turn.id}"], source_message_id=msg.message_id, turn_id=turn.id,
        )
        # Older turn-based assertions can share a summary with independent statements.
        for i, value in enumerate(("蓝莓塔", "香橙派", "银耳汤")):
            source = turn.id if i == 0 else f"other-{i}"
            db.add(MemoryRow(
                id=f"dessert-{i}", subject_id=env.subject_id, kind="assertion",
                text=f"用户喜欢{value}", origin="user_statement", visibility="subject_private",
                source_window_id=window, turn_id=source, source_event_ids=[f"turn:{source}"],
                slot="likes", value=value, confidence=0.25, created_at=datetime.now(UTC) - timedelta(days=90),
            ))
        await db.flush()
        assert (await MemoryService(db).compact_low_value())["groups"] == 1
        summary = await db.scalar(select(MemoryRow).where(MemoryRow.archived_at.is_(None)))
        assert summary and "蓝莓塔" in summary.text
        assert await CoreMemoryService(db).set_pin(env.subject_id, summary.id, True)
        return summary.id


@pytest.mark.parametrize("action", ["supersede", "retract", "forget"])
async def test_changed_member_invalidates_summary_but_keeps_independent_sources(
    logged_in: TestEnv, action: str,
) -> None:
    env = logged_in
    summary = await _compact(env)
    assert "蓝莓塔" in await _context(env, "你还记得我喜欢什么？")
    if action == "forget":
        async with session_scope() as db:
            episode_id = await db.scalar(select(MemoryEpisode.id).where(MemoryEpisode.subject_id == env.subject_id))
        result = await env.client.post(f"/v1/memory/{episode_id}/forget")
    else:
        data = {"text": "用户喜欢桂花糕"} if action == "supersede" else {"reason": "撤回偏好"}
        result = await env.client.post(f"/v1/memory/dessert-0/{action}", json=data)
    assert result.status_code == 200, result.text
    prompt = await _context(env, "你还记得我喜欢什么？")
    assert "蓝莓塔" not in prompt
    assert "香橙派" in prompt and "银耳汤" in prompt
    assert ("桂花糕" in prompt) == (action == "supersede")
    async with session_scope() as db:
        assert not await CoreMemoryService(db).list_active(env.subject_id)
        rows = await MemoryService(db).list_memories(env.subject_id, include="active")
        assert summary not in {item.id for item in rows}
        assert {"dessert-1", "dessert-2"} <= {item.id for item in rows}


async def test_withdrawing_summary_then_one_member_does_not_reactivate_the_others(logged_in: TestEnv) -> None:
    summary = await _compact(logged_in)
    for record in (summary, "dessert-0"):
        result = await logged_in.client.post(f"/v1/memory/{record}/retract", json={"reason": "撤回"})
        assert result.status_code == 200
    async with session_scope() as db:
        assert not await MemoryService(db).list_memories(logged_in.subject_id, include="active")


async def test_compaction_keeps_separate_accounts_and_temporary_facts(logged_in: TestEnv) -> None:
    now = datetime.now(UTC)
    async with session_scope() as db:
        for key, fields in [
            ("甲", {}), ("乙", {}), ("丙", {}), ("丁", {"source_account": "test:b"}),
            ("戊", {"source_visibility": "window_private"}),
            ("己", {"valid_until": now + timedelta(days=2)}), ("庚", {"retention_days": 30}),
        ]:
            db.add(MemoryRow(
                id=key, subject_id=logged_in.subject_id, kind="assertion", text=f"喜欢{key}",
                origin="user_statement", visibility="subject_private", source_window_id="same",
                source_event_ids=[f"event:{key}"], slot="likes", value=key,
                confidence=0.25, created_at=now - timedelta(days=90),
                **({"source_account": "test:a"} | fields),
            ))
        await db.flush()
        assert await MemoryService(db).compact_low_value(now=now) == {"groups": 1, "archived": 3}
        summary = await db.scalar(select(MemoryRow).where(MemoryRow.value.is_(None)))
        assert summary and summary.source_account == "test:a"
        assert set(summary.source_event_ids) == {"event:甲", "event:乙", "event:丙"}


async def test_nightly_compaction_does_not_capture_a_source_under_edit(logged_in: TestEnv) -> None:
    from tests.integration.test_memory_compaction import _seed

    keys = [
        await _seed(logged_in, slot="likes", value=v, days_old=90, confidence=0.25)
        for v in ("薄荷", "松子", "绿茶")
    ]
    async with session_scope() as editing:
        assert await MemoryService(editing).retract(keys[0], subject_id=logged_in.subject_id, reason="撤回")
        async with session_scope() as other:
            assert await MemoryService(other).compact_low_value() == {"groups": 0, "archived": 0}
    async with session_scope() as db:
        remaining = await MemoryService(db).list_memories(logged_in.subject_id, include="active")
        assert {r.id for r in remaining} == set(keys[1:])


async def test_nightly_compaction_preserves_a_manually_pinned_source(logged_in: TestEnv) -> None:
    from tests.integration.test_memory_compaction import _seed

    keys = [
        await _seed(logged_in, slot="likes", value=v, days_old=90, confidence=0.25)
        for v in ("绣球花", "蔷薇", "昙花", "橙花")
    ]
    async with session_scope() as db:
        assert await CoreMemoryService(db).set_pin(logged_in.subject_id, keys[0], True)
        await MemoryService(db).compact_low_value()
    assert "绣球花" in await _context(logged_in, "早安")
    async with session_scope() as db:
        summary = await db.scalar(select(MemoryRow).where(MemoryRow.value.is_(None)))
        assert summary and "绣球花" not in summary.text
        assert all(name in summary.text for name in ("蔷薇", "昙花", "橙花"))
        source = await db.get_one(MemoryRow, keys[1])
        assert f"turn:{source.turn_id}" in summary.source_event_ids


async def test_forgetting_a_legacy_turn_removes_its_corrected_derivatives(logged_in: TestEnv) -> None:
    summary_id = await _compact(logged_in)
    async with session_scope() as db:
        episode_id = await db.scalar(select(MemoryEpisode.id).where(MemoryEpisode.subject_id == logged_in.subject_id))
        for key in (summary_id, "dessert-0"):
            row = await db.get(MemoryRow, key)
            row.source_event_ids = ["legacy-event"]
    corrected = await logged_in.client.post("/v1/memory/dessert-0/supersede", json={"text": "用户喜欢桂花糕"})
    assert corrected.status_code == 200, corrected.text
    assert "桂花糕" in await _context(logged_in, "还记得我喜欢什么？")
    result = await logged_in.client.post(f"/v1/memory/{episode_id}/forget")
    assert result.status_code == 200, result.text
    async with session_scope() as db:
        assert await db.get(MemoryRow, corrected.json()["memory_id"]) is None
        assert await db.get(MemoryRow, summary_id) is None
    prompt = await _context(logged_in, "还记得我喜欢什么？")
    assert "桂花糕" not in prompt and "蓝莓塔" not in prompt
    assert "香橙派" in prompt and "银耳汤" in prompt


async def test_compacted_summary_does_not_restart_the_retention_clock(logged_in: TestEnv) -> None:
    from tests.integration.test_memory_compaction import _seed

    for name in ("雪莲", "玉兰", "绿萝"):
        await _seed(logged_in, slot="likes", value=name, days_old=90, confidence=0.25)
    now = datetime.now(UTC)
    async with session_scope() as db:
        service = MemoryService(db)
        assert (await service.compact_low_value(now=now))["groups"] == 1
        expiry = now + timedelta(days=service.write_retention_days() - 90)
        assert await service.archive_expired(now=expiry) == 1
        assert not await service.list_memories(logged_in.subject_id, include="active")


async def test_forget_legacy_source_removes_edits_to_the_whole_summary(logged_in: TestEnv) -> None:
    env = logged_in
    summary_id = await _compact(env)
    async with session_scope() as db:
        episode = (await db.scalars(select(MemoryEpisode))).one()
        for key in (summary_id, "dessert-0"):
            (await db.get_one(MemoryRow, key)).source_event_ids = ["legacy-event"]
    edits = []
    target = summary_id
    for text in ("用户喜欢蓝莓塔和银耳汤", "用户只喜欢蓝莓塔"):
        edited = await env.client.post(f"/v1/memory/{target}/supersede", json={"text": text})
        assert edited.status_code == 200, edited.text
        target = edited.json()["memory_id"]
        edits.append(target)
    assert "蓝莓塔" in await _context(env, "还记得我喜欢什么？")
    result = await env.client.post(f"/v1/memory/{episode.id}/forget")
    assert result.status_code == 200, result.text
    async with session_scope() as db:
        assert not await CoreMemoryService(db).list_active(env.subject_id)
        for key in (summary_id, "dessert-0", *edits):
            assert await db.get(MemoryRow, key) is None
        # Replacing a whole summary deliberately hid the old group. Leave it hidden.
        for other in ("dessert-1", "dessert-2"):
            assert (await db.get_one(MemoryRow, other)).archived_at is not None
    assert "蓝莓塔" not in await _context(env, "还记得我喜欢什么？")


@pytest.mark.parametrize("operation", ["change", "correct"])
async def test_forgetting_a_turn_keeps_a_later_independent_fact(logged_in: TestEnv, operation: str) -> None:
    from ling.contracts.v1 import MemoryProposal, Origin, Visibility

    env = logged_in
    await _compact(env)
    async with session_scope() as db:
        episode = (await db.scalars(select(MemoryEpisode))).one()
        service = MemoryService(db)
        ids = []
        for name, turn_id in (("西岭书店", episode.turn_id), ("松林书社", "second-turn")):
            key = await service.propose(
                MemoryProposal(
                    proposal_id=f"job-{turn_id}", kind="assertion", text=f"用户在{name}工作",
                    origin=Origin.user_statement, source_event_ids=[f"turn:{turn_id}"],
                    visibility=Visibility.subject_private, confidence=0.95,
                ),
                subject_id=env.subject_id, turn_id=turn_id, slot="works_at", value=name,
                fact_operation=operation, source_window_id=episode.window_id,
            )
            ids.append(key)
        assert (await db.get_one(MemoryRow, ids[1])).supersedes == ids[0]
    result = await env.client.post(f"/v1/memory/{episode.id}/forget")
    assert result.status_code == 200, result.text
    async with session_scope() as db:
        assert await db.get(MemoryRow, ids[0]) is None
        assert not (await db.get_one(MemoryRow, ids[1])).retracted
    assert "松林书社" in await _context(env, "我现在哪儿工作？")


@pytest.mark.parametrize("shortened", [False, True])
async def test_expiring_summary_releases_only_unexpired_sources(logged_in: TestEnv, shortened: bool) -> None:
    from ling.ports.config import MemoryPolicy
    env = logged_in
    now = datetime.now(UTC)
    window = await _new_session(env.client)
    async with session_scope() as db:
        service = MemoryService(db, policy=MemoryPolicy(max_retention_days=365))
        for i, (value, days) in enumerate((("雪莲", 180), ("玉兰", 90), ("绿萝", 80))):
            db.add(MemoryRow(
                id=f"plant-{i}", subject_id=env.subject_id, kind="assertion",
                text=f"用户喜欢{value}", origin="user_statement", visibility="subject_private",
                source_window_id=window, turn_id=f"origin-{i}", source_event_ids=[f"turn:origin-{i}"],
                slot="likes", value=value, confidence=0.25, created_at=now - timedelta(days=days),
            ))
        await db.flush()
        member = await db.get_one(MemoryRow, "plant-1")
        original = member.created_at, member.turn_id, member.source_event_ids, member.visibility
        assert (await service.compact_low_value(now=now))["groups"] == 1
        summary = await db.scalar(select(MemoryRow).where(MemoryRow.value.is_(None)))
        assert summary
        if shortened:
            service = MemoryService(db, policy=MemoryPolicy(max_retention_days=175))
        when = now if shortened else now + timedelta(days=186)
        assert await service.archive_expired(now=when) == 1
        assert summary.archived_at == when
        assert await service.archive_expired(now=when) == 0
        assert (await service.compact_low_value(now=when))["groups"] == 0
        await db.refresh(member)
        assert (member.created_at, member.turn_id, member.source_event_ids, member.visibility) == original
        assert member.archived_at is None and member.archive_reason is None and member.superseded_by is None
        assert (await db.get_one(MemoryRow, "plant-0")).archived_at is not None
    prompt = await _context(env, "你还记得我喜欢什么？")
    assert "玉兰" in prompt and "绿萝" in prompt and "雪莲" not in prompt


async def test_archival_waits_for_source_edits_and_respects_withdrawal(logged_in: TestEnv) -> None:
    from ling.infra.models import Subject
    from ling.ports.config import MemoryPolicy

    env = logged_in
    summary_id = await _compact(env)
    now = datetime.now(UTC)
    policy = MemoryPolicy(max_retention_days=85)
    async with session_scope() as db:
        for key in ("dessert-1", "dessert-2"):
            (await db.get_one(MemoryRow, key)).created_at = now - timedelta(days=75)
    async with session_scope() as editing:
        await editing.get_one(Subject, env.subject_id, with_for_update=True)
        async with session_scope() as maintenance:
            assert await MemoryService(maintenance, policy=policy).archive_expired(now=now) == 0
        await MemoryService(editing).retract(summary_id, subject_id=env.subject_id, reason="整组撤回")
    async with session_scope() as db:
        assert await MemoryService(db, policy=policy).archive_expired(now=now) == 0
        assert (await db.get_one(MemoryRow, "dessert-1")).archived_at is not None


async def test_expiry_keeps_invalid_or_unrelated_members_hidden(logged_in: TestEnv) -> None:
    from ling.ports.config import MemoryPolicy

    await _compact(logged_in)
    now = datetime.now(UTC)
    async with session_scope() as db:
        for key in ("dessert-0", "dessert-1", "dessert-2"):
            (await db.get_one(MemoryRow, key)).created_at = now - timedelta(days=75)
        (await db.get_one(MemoryRow, "dessert-0")).retracted = True
        (await db.get_one(MemoryRow, "dessert-1")).valid_until = now
        (await db.get_one(MemoryRow, "dessert-2")).subject_id = "split-account"
        await db.flush()
        service = MemoryService(db, policy=MemoryPolicy(max_retention_days=85))
        assert await service.archive_expired(now=now) == 1
        assert await db.scalar(select(MemoryRow.id).where(MemoryRow.archived_at.is_(None))) is None
