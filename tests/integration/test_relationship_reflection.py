"""One extraction may revise the role's view, never the participant's facts or identity."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from ling import worker
from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.infra.db import session_scope
from ling.infra.models import (
    MemoryRow,
    Message,
    OutboxEvent,
    RelationshipEvent,
    RelationshipState,
    Window,
    utcnow,
)
from ling.kernel.context import ContextCompiler
from ling.kernel.relationship_review import current, parse_reflection
from ling.ports.config import MemoryPolicy
from tests.integration.conftest import TestEnv
from tests.integration.test_economical_reflection import Router
from tests.integration.test_memory_pipeline import _send

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize(
    "raw",
    [
        "[]",
        "null",
        '[{"relationship":42}]',
        '[{"relationship":{"信任":100}}]',
        '[{"relationship":{"":"空白"}}]',
        '[{"relationship":{"a":"b"},"subject_id":"other"}]',
        '[{"relationship":{}},{"relationship":{}}]',
        '注释 [{"relationship":{"a":"b"}}]',
        '[{"relationship":{"x":"\\n"}}]',
        json.dumps([{"relationship": {"很长": "文" * 350}}]),
    ],
)
def test_reject_non_subjective_or_ambiguous_proposals(raw: str) -> None:
    assert parse_reflection(raw) is None
    clear = parse_reflection('[{"relationship":{}}]')
    assert clear is not None and clear.note == "{}"


@pytest.fixture
def extractor(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch) -> Router:
    router = Router()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)
    return router


async def _packet(env: TestEnv, window: str, text: str) -> dict:
    await _send(env.client, window, text)
    async with session_scope() as db:
        return (
            await db.scalars(
                select(OutboxEvent.payload).where(
                    OutboxEvent.topic == "memory.extract",
                    OutboxEvent.payload["user_text"].as_string() == text,
                )
            )
        ).one()


@pytest.mark.parametrize("role", ["剧本里我叫青舟", "我在戏里叫青舟"])
async def test_rehearsal_can_be_remembered_without_adopting_the_characters_identity(
    logged_in: TestEnv, extractor: Router, role: str,
) -> None:
    env = logged_in
    window = (await env.client.post("/v1/sessions", json={"title": "排练"})).json()["session_id"]
    text = f"{role}，住在临川。现实里我叫白芷，我喜欢海岛。"
    packet = await _packet(env, window, text)
    extractor.answer = json.dumps([
        {"slot": slot, "value": value, "attribution": "user"}
        for slot, value in (("name", "青舟"), ("lives_in", "临川"), ("name", "白芷"), ("likes", "海岛"))
    ] + [{"relationship": {"排戏": "我喜欢和对方排练即兴戏。"}}], ensure_ascii=False)
    await worker.handle_memory_extract(packet)
    assert len(extractor.seen) == 1 and "戏里的身份" in extractor.instructions[0]
    async with session_scope() as db:
        facts = list(await db.scalars(select(MemoryRow).where(
            MemoryRow.subject_id == env.subject_id, MemoryRow.kind == "assertion",
        )))
        assert {(row.slot, row.value) for row in facts} == {("name", "白芷"), ("likes", "海岛")}
        view = await current(
            db, window=await db.get_one(Window, window), subject_id=env.subject_id, policy=MemoryPolicy(),
        )
        assert view and "排练即兴戏" in view.note
        original = await db.get_one(Message, facts[0].source_message_id)
        assert original.text == text and original.turn_id == packet["turn_id"]


async def test_a_request_to_edit_a_groups_line_does_not_enroll_the_speaker_in_the_project(
    logged_in: TestEnv, extractor: Router,
) -> None:
    env = logged_in
    window = (await env.client.post("/v1/sessions", json={})).json()["session_id"]
    text = "剧社在排一场餐厅戏，台词是「随便你点，我都答应了」。帮我把这句改得口语一点。"
    packet = await _packet(env, window, text)
    extractor.answer = json.dumps([
        {"slot": "ongoing_project", "value": "剧社在排一场餐厅戏", "confidence": 0.7, "attribution": "user"},
        {"relationship": "我喜欢和对方一起琢磨台词。"},
    ], ensure_ascii=False)
    await worker.handle_memory_extract(packet)
    assert len(extractor.seen) == 1
    async with session_scope() as db:
        assert not await db.scalar(select(MemoryRow).where(
            MemoryRow.turn_id == packet["turn_id"], MemoryRow.kind == "assertion",
        ))
        view = await current(
            db, window=await db.get_one(Window, window), subject_id=env.subject_id, policy=MemoryPolicy(),
        )
        assert view and "琢磨台词" in view.note


async def test_ending_tonights_activity_keeps_independent_facts_and_the_roles_impression(
    logged_in: TestEnv, extractor: Router,
) -> None:
    env = logged_in
    window = (await env.client.post("/v1/sessions", json={"title": "舞蹈排练"})).json()["session_id"]
    limit = "（我退到一边。）先停，今晚不继续了。咱们说点别的"
    packet = await _packet(env, window, f"{limit}。我平时喜欢听爵士乐。")
    extractor.answer = json.dumps([
        {"slot": "boundary", "value": limit, "attribution": "user"},
        {"slot": "likes", "value": "爵士乐", "attribution": "user"},
        {"relationship": "我喜欢对方直接说出自己的想法。"},
    ], ensure_ascii=False)
    await worker.handle_memory_extract(packet)
    assert len(extractor.seen) == 1
    async with session_scope() as db:
        facts = await db.scalars(select(MemoryRow).where(
            MemoryRow.turn_id == packet["turn_id"], MemoryRow.kind == "assertion",
        ))
        assert [(row.slot, row.value) for row in facts] == [("likes", "爵士乐")]
        view = await current(
            db, window=await db.get_one(Window, window), subject_id=env.subject_id, policy=MemoryPolicy(),
        )
        assert view and json.loads(view.note)["view"] == "我喜欢对方直接说出自己的想法。"


async def test_incomplete_action_preserves_the_speakers_conditions_and_an_independent_view(
    logged_in: TestEnv, extractor: Router,
) -> None:
    env = logged_in
    window = (await env.client.post("/v1/sessions", json={})).json()["session_id"]
    packet = await _packet(env, window, "以后不要牵我的手。替我点餐之前要先问我。我平时喜欢听爵士乐。")
    extractor.answer = json.dumps([
        {"slot": "boundary", "value": "以后牵我的手", "attribution": "user"},
        {"slot": "boundary", "value": "替我点餐", "attribution": "user"},
        {"slot": "likes", "value": "爵士乐", "attribution": "user"},
        {"relationship": "我欣赏对方坦率地说出想法。"},
    ], ensure_ascii=False)
    await worker.handle_memory_extract(packet)
    async with session_scope() as db:
        facts = await db.scalars(select(MemoryRow).where(
            MemoryRow.turn_id == packet["turn_id"], MemoryRow.kind == "assertion",
        ))
        assert sorted((row.slot, row.value) for row in facts) == [
            ("boundary", "以后不要牵我的手，替我点餐之前要先问我"), ("likes", "爵士乐"),
        ]
        view = await current(
            db, window=await db.get_one(Window, window), subject_id=env.subject_id, policy=MemoryPolicy(),
        )
        assert view and json.loads(view.note)["view"] == "我欣赏对方坦率地说出想法。"
        await db.execute(update(Message).where(Message.turn_id == packet["turn_id"]).values(
            created_at=utcnow() - timedelta(days=1),
        ))
        for query, expected in [
            ("我对牵手有什么要求？", "以后不要牵我的手，替我点餐之前要先问我"),
            ("上次我怎么说牵手这件事的？", packet["user_text"]),
        ]:
            later = await ContextCompiler(db).compile(subject_id=env.subject_id, window_id=window, user_text=query)
            assert any(expected in m.content for m in later.messages if m.role == "system")


@pytest.mark.parametrize(("text", "proposal"), [
    ("戏里叫我阿宁。私下可以叫我阿宁，当众别叫我阿宁。", "叫我阿宁"),
    ("戏里叫我阿宁。私下可以叫我“阿宁”，当众别叫我“阿宁”。", "私下可以叫我“阿宁”；当众别叫我“阿宁”。"),
    ("戏里叫我阿宁。私下可以叫我“阿宁”，当众别叫我“阿宁”。", "私下可以称呼为“阿宁”，当众别称呼为“阿宁”"),
    ("戏里叫我阿宁。私下可以叫我“阿宁”，当众别叫我“阿宁”。", "私下可以叫我阿宁，当众别叫我阿宁"),
    ("戏里叫我阿宁。私下可以叫我「阿宁」，当众别叫我「阿宁」。", "私下可以叫“阿宁”，当众别叫“阿宁”"),
])
async def test_extraction_separates_a_script_and_two_real_uses_of_the_same_name(
    logged_in: TestEnv, extractor: Router, text: str, proposal: str,
) -> None:
    env = logged_in
    window = (await env.client.post("/v1/sessions", json={})).json()["session_id"]
    packet = await _packet(env, window, text)
    extractor.answer = json.dumps([
        {"slot": "boundary", "value": proposal, "attribution": "user"},
        {"relationship": "我喜欢对方把私下和公开的称呼说清楚。"},
    ], ensure_ascii=False)
    await worker.handle_memory_extract(packet)
    async with session_scope() as db:
        facts = list(await db.scalars(select(MemoryRow).where(
            MemoryRow.turn_id == packet["turn_id"], MemoryRow.kind == "assertion",
        )))
        assert [(row.slot, row.value) for row in facts] == [("boundary", "私下可以叫我阿宁，当众别叫我阿宁")]
        view = await current(
            db, window=await db.get_one(Window, window), subject_id=env.subject_id, policy=MemoryPolicy(),
        )
        assert view and "私下和公开的称呼" in view.note
        # As long as the original message is in the conversation, the
        # compiler omits its duplicate fact. Test both sources of context.
        question = "我们平时怎么称呼彼此？"
        recent = await ContextCompiler(db).compile(subject_id=env.subject_id, window_id=window, user_text=question)
        assert any(m.role == "user" and text in m.content for m in recent.messages)
        assert facts[0].id not in recent.memory_ids
        await db.execute(update(Message).where(Message.turn_id == packet["turn_id"]).values(
            created_at=utcnow() - timedelta(days=1),
        ))
        later = await ContextCompiler(db).compile(subject_id=env.subject_id, window_id=window, user_text=question)
        assert all(text not in m.content for m in later.messages)
        assert facts[0].id in later.memory_ids
        assert any(
            "私下可以叫我阿宁，当众别叫我阿宁" in m.content for m in later.messages if m.role == "system"
        )


@pytest.mark.parametrize("claims", [
    ["平时私下称呼用户为「阿宁」", "不要称呼用户为「宝贝」"],
    ["私下叫我阿宁", "不要叫我宝贝"],
    ["平时私下：叫我「阿宁」", "不要叫“宝贝”"],
])
async def test_separate_address_requests_share_one_turn_without_losing_the_second(
    logged_in: TestEnv, extractor: Router, claims: list[str],
) -> None:
    env = logged_in
    window = (await env.client.post("/v1/sessions", json={})).json()["session_id"]
    packet = await _packet(env, window, "我叫周宁。平时私下就叫我「阿宁」吧，不要叫我“宝贝”。")
    extractor.answer = json.dumps([
        {"slot": "name", "value": "周宁", "attribution": "user"},
        *({"slot": "boundary", "value": phrase, "attribution": "user"} for phrase in claims),
    ], ensure_ascii=False)
    await worker.handle_memory_extract(packet)
    await worker.handle_memory_extract(packet)
    async with session_scope() as db:
        facts = await db.scalars(select(MemoryRow).where(
            MemoryRow.turn_id == packet["turn_id"], MemoryRow.kind == "assertion",
        ))
        assert sorted((row.slot, row.value) for row in facts) == [
            ("boundary", "平时私下就叫我阿宁，不要叫我宝贝"), ("name", "周宁"),
        ]


@pytest.mark.parametrize("fenced", [False, True])
@pytest.mark.parametrize("finish", ["stop", "end_turn"])
async def test_revision_reuses_extraction_without_changing_trust_or_crossing_windows(
    logged_in: TestEnv,
    extractor: Router,
    fenced: bool,
    finish: str,
) -> None:
    extractor.finish = finish
    env = logged_in
    window, other = [
        (await env.client.post("/v1/sessions", json={"title": title})).json()["session_id"]
        for title in ("校稿", "散步")
    ]
    first = await _packet(env, window, "我帮你核对了第三段的时间。")
    initial = {"读稿的默契": "我乐意请他校对细节"}
    extractor.answer = json.dumps([{"relationship": initial}], ensure_ascii=False)
    if fenced:
        extractor.answer = f"```json\n{extractor.answer}\n```"
    await worker.handle_memory_extract(first)
    assert len(extractor.seen) == 1 and '"relationship"' in extractor.seen[0]
    async with session_scope() as db:
        start = await current(
            db,
            window=await db.get_one(Window, window),
            subject_id=env.subject_id,
            policy=MemoryPolicy(),
        )
        assert start and json.loads(start.note) == initial
        outside = await current(
            db,
            window=await db.get_one(Window, other),
            subject_id=env.subject_id,
            policy=MemoryPolicy(),
        )
        assert outside is not None and not outside.note
        assert (
            await current(
                db,
                window=await db.get_one(Window, window),
                subject_id=env.subject_id,
                policy=MemoryPolicy(max_injected_memories=0),
            )
            is None
        )
        original_ref = (
            await db.scalars(
                select(Message.id).where(
                    Message.turn_id == first["turn_id"],
                    Message.role == "user",
                )
            )
        ).one()
    second = await _packet(env, window, "我看时间比较仔细，结局还是由你来决定。")
    from ling.infra.models import PromptSnapshot
    from tests.integration.test_independent_onebot import _prompt_lines

    async with session_scope() as db:
        prompt = await db.scalar(
            select(PromptSnapshot).where(PromptSnapshot.turn_id == second["turn_id"])
        )
        assert prompt and "读稿的默契" in _prompt_lines(prompt.payload, lanes={"relationship"})
    changed = {"校对": "日期可以请他核对", "选结局": "我自己拿主意"}
    extractor.answer = json.dumps([{"relationship": changed}], ensure_ascii=False)
    await worker.handle_memory_extract(second)
    assert len(extractor.seen) == 2 and "读稿的默契" in extractor.seen[-1]
    await worker.handle_memory_extract(second)
    async with session_scope() as db:
        target = await db.get_one(Window, window)
        view = await current(db, window=target, subject_id=env.subject_id, policy=MemoryPolicy())
        assert view and json.loads(view.note) == changed and view.event_id != start.event_id
        assert f"message:{original_ref}" in view.refs
        rows = list(
            await db.scalars(
                select(RelationshipEvent).where(RelationshipEvent.kind == "subjective_view")
            )
        )
        assert len(rows) == 2 and all(e.origin == "model_inference" and e.weight == 0 for e in rows)
        scores = await db.scalar(
            select(RelationshipState).where(RelationshipState.subject_id == env.subject_id)
        )
        assert scores is None or (scores.trust, scores.familiarity) == (0.0, 0.0)
        assert not await db.scalar(
            select(MemoryRow.id).where(MemoryRow.text.contains("我自己拿主意"))
        )
        (await db.get_one(Message, original_ref)).memory_hidden_at = utcnow()
    async with session_scope() as db:
        target = await db.get_one(Window, window)
        view = await current(db, window=target, subject_id=env.subject_id, policy=MemoryPolicy())
        assert view is not None and not view.note
        await AwarenessService(db).set_mode(env.subject_id, IsolationMode.sealed)
        assert (
            await current(db, window=target, subject_id=env.subject_id, policy=MemoryPolicy())
            is None
        )


async def test_recalled_reply_during_extraction_cannot_become_a_relationship(
    logged_in: TestEnv,
    extractor: Router,
) -> None:
    window = (await logged_in.client.post("/v1/sessions", json={"title": "作者"})).json()[
        "session_id"
    ]
    packet = await _packet(logged_in, window, "我帮你检查了书里的引文。")
    extractor.answer = '[{"relationship":{"查证":"我可以找他核实引文"}}]'
    extractor.resume.clear()
    task = asyncio.create_task(worker.handle_memory_extract(packet))
    try:
        await asyncio.wait_for(extractor.started.wait(), timeout=5)
        async with session_scope() as db:
            reply = (await db.scalars(select(Message).where(Message.role == "actor"))).one()
            reply.recalled_at = utcnow()
    finally:
        extractor.resume.set()
        await task
    assert '"relationship"' in extractor.seen[0]
    async with session_scope() as db:
        assert not await db.scalar(
            select(RelationshipEvent.id).where(RelationshipEvent.kind == "subjective_view")
        )


async def _seed_exchange(db, window_id, subject_id, index):
    from ling.domains.conversation.service import PLATFORM_MESSAGE_ID_SCOPE
    from ling.infra.models import IdempotencyKey, Turn

    key = f"event-{index}"
    db.add(Turn(id=key, window_id=window_id, client_turn_id=key, state="completed"))
    source = Message(
        id=f"in-{index}",
        window_id=window_id,
        role="user",
        turn_id=key,
        sequence=2 * index,
        text=f"一起校稿第{index}段",
        sender_subject_id=subject_id,
    )
    reply = Message(
        id=f"out-{index}",
        window_id=window_id,
        role="actor",
        turn_id=key,
        sequence=2 * index + 1,
        text=f"我正好读到第{index}段",
        delivery_confirmed_at=utcnow(),
        context_sources=[],
    )
    db.add_all(
        [
            source,
            reply,
            IdempotencyKey(
                id=f"key-{index}",
                scope=PLATFORM_MESSAGE_ID_SCOPE,
                key=source.id,
                result_ref=f"platform-{index}",
            ),
        ]
    )
    await db.flush()
    return source, reply


async def test_group_review_rechecks_history_for_read_and_write(
    logged_in: TestEnv,
    extractor: Router,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from tests.integration.test_attention_reply_delivery import _group_window
    from tests.integration.test_independent_relationship import _allow_group_history

    await _allow_group_history(logged_in)
    wid = await _group_window(logged_in)
    subject = logged_in.subject_id
    async with session_scope() as db:
        (await db.get_one(Window, wid)).platform_account_ref = "100200300"
    visible = {"platform-1", "platform-2", "platform-3"}

    class Connector:
        connector_id = instance_id = "onebot"
        configured_account_id = "100200300"

        async def whole_group_history(self, ref):
            return frozenset(visible)

    monkeypatch.setattr(worker, "_connector_for_window", AsyncMock(return_value=Connector()))

    async def extract(index, text):
        async with session_scope() as db:
            from ling.kernel.context import ContextCompiler
            from ling.ports.channel import GroupHistoryAccess

            sources = []
            if index > 1:
                compiled = await ContextCompiler(
                    db,
                    memory_policy=MemoryPolicy(shared_events="enabled"),
                    group_history=GroupHistoryAccess(
                        wid, frozenset(f"in-{j}" for j in range(1, index))
                    ),
                ).compile(
                    subject_id=subject,
                    window_id=wid,
                    user_text="我们之前一起读到哪一段了？",
                    is_group=True,
                )
                sources = sorted(compiled.context_sources)
                assert "shared:in-1" in sources
                assert "message:out-1" in sources and "shared:out-1" not in sources
            original, reply = await _seed_exchange(db, wid, subject, index)
            reply.context_sources = sources
            payload = dict(
                window_id=wid,
                turn_id=original.turn_id,
                subject_id=subject,
                source_visibility="group_scope",
                user_text=original.text,
                actor_text=reply.text,
                read_confirmed_reply=True,
            )
        extractor.answer = json.dumps([{"relationship": {"合拍": text}}], ensure_ascii=False)
        await worker.handle_memory_extract(payload)

    await extract(1, "先看看")
    await extract(2, "愿意一起读稿")
    assert "先看看" in extractor.seen[1]
    extractor.started.clear()
    extractor.resume.clear()
    task = asyncio.create_task(extract(3, "不能发布"))
    try:
        await asyncio.wait_for(extractor.started.wait(), 5)
        assert "愿意一起读稿" in extractor.seen[2]
        visible.remove("platform-1")
    finally:
        extractor.resume.set()
        await task
    async with session_scope() as db:
        window = await db.get_one(Window, wid)
        opts = dict(window=window, subject_id=subject, policy=MemoryPolicy(shared_events="enabled"))
        view = await current(db, group_sources=frozenset({"in-1", "in-2", "in-3"}), **opts)
        assert view and "愿意一起读稿" in view.note
        partial = await current(db, group_sources=frozenset({"in-2", "in-3"}), **opts)
        assert partial is not None and not partial.note
        assert await current(db, **opts) is None


async def test_review_bound_and_explicit_clear_do_not_resurrect_a_stale_edit(
    logged_in: TestEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ling.kernel import relationship_review as reflection

    wid = (await logged_in.client.post("/v1/sessions", json={"title": "读稿"})).json()["session_id"]
    async with session_scope() as db:
        window = await db.get_one(Window, wid)
        opts = dict(window=window, subject_id=logged_in.subject_id, policy=MemoryPolicy())
        original = await current(db, **opts)

        async def edit(index, previous, note):
            source, reply = await _seed_exchange(db, wid, logged_in.subject_id, index)
            await reflection.revise(
                db, source=source, reply=reply, previous=previous, note=note, **opts
            )
            return await current(db, **opts)

        monkeypatch.setattr(reflection, "MAX_SOURCES", 2)
        first = await edit(1, original, '{"审稿":"愿意"}')
        assert first and "愿意" in first.note
        second = await edit(2, first, '{"审稿":"不愿意"}')
        assert second and "不愿意" in second.note and second.event_id != first.event_id
        assert "message:in-1" in second.refs and "message:out-2" in second.refs
        cleared = await edit(3, second, "{}")
        assert cleared and not cleared.note and cleared.event_id != first.event_id
        assert await edit(4, original, '{"过期":"迟到"}') == cleared


async def test_older_habit_cannot_overwrite_a_later_withdrawal(logged_in: TestEnv):
    from ling.kernel import relationship_review as review

    wid = (await logged_in.client.post("/v1/sessions", json={"title": "修订"})).json()["session_id"]
    async with session_scope() as db:
        opts = dict(window=await db.get_one(Window, wid), subject_id=logged_in.subject_id, policy=MemoryPolicy())
        previous = await current(db, **opts)
        early = await _seed_exchange(db, wid, logged_in.subject_id, 1)
        later = await _seed_exchange(db, wid, logged_in.subject_id, 2)
        assert await review.revise(
            db, source=later[0], reply=later[1], previous=previous,
            note='{"habit":"朗读","change":"想先放下"}', **opts,
        )
        assert not await review.revise(
            db, source=early[0], reply=early[1], previous=previous,
            note='{"habit":"朗读","view":"想尝试","change":"喜欢这本书"}', **opts,
        )
        assert not await review.habits(db, view=previous, **opts)


async def test_long_view_checks_every_batch_without_expanding_the_prompt(logged_in: TestEnv):
    from ling.kernel import relationship_review as review

    wid = (await logged_in.client.post("/v1/sessions", json={"title": "长期"})).json()["session_id"]
    async with session_scope() as db:
        opts = dict(window=await db.get_one(Window, wid), subject_id=logged_in.subject_id, policy=MemoryPolicy())
        previous = await current(db, **opts)
        for index in range(1, review.MAX_SOURCES // 2 + 3):
            source, reply = await _seed_exchange(db, wid, logged_in.subject_id, index)
            assert await review.revise(
                db, source=source, reply=reply, previous=previous, note=json.dumps({"view": str(index)}), **opts
            )
            previous = await current(db, **opts)
        assert len([ref for ref in previous.refs if ref.startswith("message:")]) > review.MAX_SOURCES
        for key in ("in-1", "out-16", reply.id):
            msg = await db.get_one(Message, key)
            msg.recalled_at = utcnow()
            await db.flush()
            assert not (await current(db, **opts)).note
            msg.recalled_at = None
            await db.flush()
            assert (await current(db, **opts)).note == previous.note


async def test_forget_removes_dependent_revisions_and_behavior_respects_active_persona(
    logged_in: TestEnv,
) -> None:
    from ling.kernel.autonomy import make_situation_reader
    from ling.kernel.forget_source import apply_source_forget
    from ling.kernel.relationship_review import revise

    wid = (await logged_in.client.post("/v1/sessions", json={"title": "校对"})).json()["session_id"]
    async with session_scope() as db:
        window = await db.get_one(Window, wid)
        args = dict(
            window=window,
            subject_id=logged_in.subject_id,
            policy=MemoryPolicy(),
            persona_id="reader",
        )
        for index in (1, 2):
            source, reply = await _seed_exchange(db, wid, logged_in.subject_id, index)
            before = await current(db, **args)
            await revise(
                db,
                source=source,
                reply=reply,
                previous=before,
                note=json.dumps({"合作": f"共同读到{index}段"}, ensure_ascii=False),
                **args,
            )

        async def hint(persona):
            reader = make_situation_reader(
                db,
                actor_id=window.actor_id,
                window_id=wid,
                subject_id=logged_in.subject_id,
                persona_id=persona,
            )
            return (await reader()).relationship_hint

        assert "共同读到2段" in await hint("reader")
        assert "共同读到" not in await hint("another")
        await apply_source_forget(
            db,
            subject_id=logged_in.subject_id,
            message_id="in-1",
            window_id=wid,
            turn_id="event-1",
            forgotten_at=utcnow(),
        )
        assert "共同读到" not in await hint("reader")
        notes = await db.scalars(
            select(RelationshipEvent.note).where(RelationshipEvent.kind == "subjective_view")
        )
        assert list(notes) == [None, None]
