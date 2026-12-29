"""Automatic handoffs cannot reintroduce cross-window quotes after activation."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import func, select

from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.domains.conversation.service import ConversationService
from ling.infra.db import session_scope
from ling.infra.models import HandoffCapsuleRow, Message
from ling.kernel.handoff import HandoffService
from tests.integration.conftest import TestEnv
from tests.integration.test_independent_onebot import (
    FakeOneBot,
    _bind,
    _completed_prompt,
    _consent,
    _install,
    _qq,
)
from tests.integration.test_memory_policy import _new_session, _publish

pytestmark = [pytest.mark.w0_web, pytest.mark.usefixtures("enabled_group_replies")]

LANDMARK = "青桐街的集合地点叫银杏摆渡亭，请记得。"
QUESTION = "接着聊群里青桐街的集合地点。"


@pytest.fixture(autouse=True)
def no_typing_pauses(monkeypatch: pytest.MonkeyPatch) -> None:
    # Trigger permission changes on the actual part claim, independent of typing speed.
    from ling.capabilities import chunking

    monkeypatch.setattr(chunking, "PART_DELAY_SECONDS", 0.0)


async def source_id(turn: dict) -> tuple[str, str]:
    async with session_scope() as db:
        row = (await db.scalars(select(Message).where(
            Message.turn_id == turn["turn_id"], Message.role == "user",
        ))).one()
        return row.window_id, row.id


@pytest.mark.parametrize(("mode", "existing"), [
    ("off", False), ("shadow", False), ("active", False), ("records", False),
    ("active", True), ("records", True),
])
async def test_automatic_cross_window_quotes_obey_both_write_and_read_policy(
    logged_in: TestEnv, mode: str, existing: bool,
) -> None:
    env = logged_in
    if not existing:
        await _publish(env, {"memory": {"gist_mode": mode}})
    await _install(env, FakeOneBot())
    await _bind(env)
    await _consent(env, "memory.cross_device")
    first = await _qq(env, 681701, f"[CQ:at,qq=10001] {LANDMARK}", group=True)
    assert "银杏摆渡亭" in str((await _completed_prompt(first))["messages"])
    origin, source = await source_id(first)
    async with session_scope() as db:
        captured = bool(await db.scalar(select(HandoffCapsuleRow.id).where(
            HandoffCapsuleRow.source_message_id == source,
        )))
    if existing:
        await _publish(env, {"memory": {"gist_mode": mode}})
    private = await _qq(env, 681702, QUESTION)
    prompt = await _completed_prompt(private)
    target, _ = await source_id(private)
    assert target != origin
    async with session_scope() as db:
        handoff = await HandoffService(db, actor_id=env.settings.actor_id).read(
            subject_id=env.subject_id, current_window_id=target, user_text=QUESTION, validate_window=True,
        )
        read = bool(handoff and "银杏摆渡亭" in (handoff.recent_topic or ""))
        latest = await ConversationService(db, actor_id=env.settings.actor_id).read_latest_capsule(
            subject_id=env.subject_id, exclude_window_id=target,
        )
    legacy = mode in {"off", "shadow"}
    assert (captured, read, "银杏摆渡亭" in str(prompt["messages"])) == (legacy or existing, legacy, legacy)
    assert (latest is not None and latest.source_message_id == source) is legacy
    assert QUESTION in str(prompt["messages"])
    direct = await env.client.get("/v1/handoff", params={"current_window_id": target})
    assert direct.status_code == 200 and ("银杏摆渡亭" in direct.text) is legacy


@pytest.mark.parametrize("allowed", [True, False])
async def test_only_a_deliberate_group_excerpt_can_travel(
    logged_in: TestEnv, allowed: bool,
) -> None:
    env = logged_in
    await _publish(env, {"memory": {"gist_mode": "active"}})
    await _install(env, FakeOneBot())
    await _bind(env)
    await _consent(env, "memory.cross_device")
    await _consent(env, "public_publish")
    group = await _qq(env, 681703, "[CQ:at,qq=10001] 你也来青桐街吗？", group=True)
    await _completed_prompt(group)
    target, _ = await source_id(group)
    await _completed_prompt(await _qq(env, 681704, "我的个人行李寄在了雀羽便利店。"))
    excerpt = "换个话题，" + "说说青桐街的花车。" * 24 + "灯笼花车只在周日巡游。"
    result = await _qq(env, 681705, f"/续接群 {target} {excerpt}")
    assert result.get("delivered") is True
    if not allowed:
        await _consent(env, "public_publish", granted=False)
    followup = await _completed_prompt(await _qq(env, 681706, "[CQ:at,qq=10001] 接着聊", group=True))
    text = str(followup["messages"])
    assert "雀羽便利店" not in text
    assert (excerpt in text) is allowed
    again = await _completed_prompt(await _qq(env, 681709, "[CQ:at,qq=10001] 接着聊", group=True))
    assert "灯笼花车" not in str(again["messages"])


@pytest.mark.parametrize("change", ["none", "active", "records", "revoke", "withdraw", "sealed", "edit"])
async def test_pending_handoff_is_rechecked_before_platform_write(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    from ling.capabilities.delivery import DeliveryService
    from ling.infra.models import utcnow

    env = logged_in
    fake = FakeOneBot()
    await _install(env, fake)
    await _bind(env)
    await _consent(env, "memory.cross_device")
    group = await _qq(env, 681707, f"[CQ:at,qq=10001] {LANDMARK}", group=True)
    await _completed_prompt(group)
    _, source = await source_id(group)
    before = len(fake.sent)
    original = DeliveryService._claim_part
    changes = []

    async def after_claim(service, *args, **kwargs):
        result = await original(service, *args, **kwargs)
        if not changes:
            async with asyncio.timeout(10):
                if change in {"active", "records"}:
                    await _publish(env, {"memory": {"gist_mode": change}})
                if change == "revoke":
                    await _consent(env, "memory.cross_device", granted=False)
                if change == "withdraw":
                    async with session_scope() as db:
                        (await db.get_one(Message, source)).retracted_at = utcnow()
                if change == "sealed":
                    async with session_scope() as db:
                        await AwarenessService(db).set_mode(env.subject_id, IsolationMode.sealed)
                if change == "edit":
                    async with session_scope() as db:
                        (await db.get_one(Message, source)).text = "这里没有集合"
                changes.append(change)
        return result

    monkeypatch.setattr(DeliveryService, "_claim_part", after_claim)
    response = await _qq(env, 681708, QUESTION)
    assert changes == [change]
    if change == "none":
        assert len(fake.sent) - before == response["parts_sent"] > 0
        prompt = await _completed_prompt(response)
        assert "银杏摆渡亭" in str(prompt["messages"])
    else:
        assert len(fake.sent) == before and not response.get("delivered")


@pytest.mark.parametrize("change", ["none", "publish", "withdraw"])
async def test_one_shot_delivery_remains_revocable_after_claim(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    from ling.capabilities.delivery import DeliveryService
    from ling.infra.models import utcnow

    env = logged_in
    fake = FakeOneBot()
    await _publish(env, {"memory": {"gist_mode": "active"}})
    await _install(env, fake)
    await _bind(env)
    await _consent(env, "memory.cross_device")
    await _consent(env, "public_publish")
    start = await _qq(env, 681710, "[CQ:at,qq=10001] 你也要去游园会吗？", group=True)
    await _completed_prompt(start)
    target, _ = await source_id(start)
    issued = await _qq(env, 681711, f"/续接群 {target} 游园会有月白灯塔。")
    assert issued.get("delivered")
    async with session_scope() as db:
        capsule = (await db.scalars(select(HandoffCapsuleRow).where(
            HandoffCapsuleRow.target_window_id == target,
        ))).one()
        assert capsule.source_message_id and capsule.delivery_until is None
        source, expiry = capsule.source_message_id, capsule.expires_at
    before = len(fake.sent)
    original = DeliveryService._claim_part
    checks = []

    async def after_claim(service, *args, **kwargs):
        result = await original(service, *args, **kwargs)
        if not checks:
            async with asyncio.timeout(10):
                if change == "publish":
                    await _consent(env, "public_publish", granted=False)
                if change == "withdraw":
                    async with session_scope() as db:
                        (await db.get_one(Message, source)).retracted_at = utcnow()
                checks.append(change)
        return result

    monkeypatch.setattr(DeliveryService, "_claim_part", after_claim)
    response = await _qq(env, 681712, "[CQ:at,qq=10001] 接着聊", group=True)
    assert checks == [change]
    if change == "none":
        assert len(fake.sent) - before == response["parts_sent"] > 0
        prompt = await _completed_prompt(response)
        assert "月白灯塔" in str(prompt["messages"])
        async with session_scope() as db:
            claimed = (await db.scalars(select(HandoffCapsuleRow).where(
                HandoffCapsuleRow.target_window_id == target,
            ))).one()
            assert claimed.delivery_until == expiry and claimed.expires_at < expiry
            refs = (await db.scalars(select(Message.context_sources).where(
                Message.turn_id == response["turn_id"], Message.role == "actor",
            ))).one()
            assert any(ref.startswith("handoff:") for ref in refs) and "月白灯塔" not in str(refs)
    else:
        assert len(fake.sent) == before and not response.get("delivered")


async def test_deliberately_written_note_is_independent_and_revocable(logged_in: TestEnv) -> None:
    env = logged_in
    await _publish(env, {"memory": {"gist_mode": "records"}})
    source, target = await _new_session(env), await _new_session(env)
    await _consent(env, "memory.cross_device")
    created = await env.client.post("/v1/handoff", json={
        "source_window_id": source, "recent_topic": "另约一个有空的下午。",
    })
    assert created.status_code == 200, created.text
    capsule_id = created.json()["capsule_id"]
    async with session_scope() as db:
        service = HandoffService(db, actor_id=env.settings.actor_id)
        actor = {"subject_id": env.subject_id, "current_window_id": target}
        note = await service.read(**actor, validate_window=True)
        assert note and note.recent_topic == "另约一个有空的下午。"
        ref = note.authorization
        assert ref and await service.authorized(ref, **actor)
        assert not await service.authorized(ref, subject_id=env.subject_id, current_window_id=source)
        assert not await service.authorized(ref + "x", **actor)
        assert await service.revoke(capsule_id, subject_id=env.subject_id)
        assert not await service.authorized(ref, **actor)


@pytest.mark.parametrize("quote_only", [False, True])
async def test_manual_handoff_retains_final_question_and_authorized_quote(logged_in: TestEnv, quote_only: bool) -> None:
    from ling.domains.relationship.preferences import save_preference
    from ling.kernel.context import ContextCompiler

    env = logged_in
    await _publish(env, {"memory": {"gist_mode": "records"}})
    source, target = await _new_session(env), await _new_session(env)
    await _consent(env, "memory.cross_device")
    quote = "北门正在修路，暂时不能走。"
    questions = [] if quote_only else ["哪天？", "从哪里出发？", "背包颜色挑哪个？", "改走南门行吗？"]
    created = await env.client.post("/v1/handoff", json={
        "source_window_id": source, "open_questions": questions, "short_quote": quote,
    })
    assert created.status_code == 200
    async with session_scope() as db:
        await save_preference(
            db, actor_id=env.settings.actor_id, subject_id=env.subject_id, scope="private",
            kind="boundary", state="active", text="背包颜色", proactive_only=False,
        )

    async def continuation():
        async with session_scope() as session:
            context = await ContextCompiler(session, actor_id=env.settings.actor_id).compile(
                subject_id=env.subject_id, window_id=target, user_text="接着聊那趟出门的事吧。",
            )
            return "\n".join(m.content for m in context.messages)

    prompt = await continuation()
    assert quote in prompt and "背包颜色挑哪个" not in prompt
    if questions:
        assert questions[0] in prompt and questions[-1] in prompt
    async with session_scope() as db:
        assert await HandoffService(db, actor_id=env.settings.actor_id).revoke(
            created.json()["capsule_id"], subject_id=env.subject_id,
        )
    assert quote not in await continuation()


async def test_automatic_handoff_keeps_correction_and_waits_for_seen_input(logged_in: TestEnv) -> None:
    env = logged_in
    await _publish(env, {"memory": {"gist_mode": "off"}})
    await _install(env, FakeOneBot())
    await _bind(env)
    await _consent(env, "memory.cross_device")
    end = "改一下，改在落樱书店门口，前面那个地点取消。"
    first = await _qq(env, 681715, "[CQ:at,qq=10001] " + LANDMARK + "午后沿着长街散步。" * 30 + end, group=True)
    await _completed_prompt(first)
    _, message = await source_id(first)
    private = await _qq(env, 681716, QUESTION)
    prompt = await _completed_prompt(private)
    target, _ = await source_id(private)
    note = str([m["content"] for m in prompt["messages"] if m["lane"] == "short_memory"])
    assert "银杏摆渡亭" in note and end in note and "中间省略" in note
    async with session_scope() as db:
        args = {"subject_id": env.subject_id, "current_window_id": target}
        service = HandoffService(db, actor_id=env.settings.actor_id)
        view = await service.read(**args, user_text="落樱书店门口有台阶吗？", validate_window=True)
        assert view and view.authorization and end in view.recent_topic
        assert await service.authorized(view.authorization, **args)
        original = await db.get_one(Message, message)
        original.attention_state, original.seen_at = "missed", None
        await db.flush()
        assert not await service.authorized(view.authorization, **args)
        assert await service.read(**args, user_text=QUESTION, validate_window=True) is None
        original.attention_state = "seen"
        row = await db.get_one(HandoffCapsuleRow, view.capsule_id)
        row.recent_topic = original.text.strip()[:180]
        await db.flush()
        legacy = await service.read(**args, user_text=QUESTION, validate_window=True)
        assert legacy and "后文省略" in legacy.recent_topic and end not in legacy.recent_topic
        assert not await service.authorized(view.authorization, **args)
        row.recent_topic = "另一条消息的内容"
        await db.flush()
        assert await service.read(**args, user_text=QUESTION, validate_window=True) is None


@pytest.mark.parametrize("reason", ["archived", "different_audience"])
async def test_valid_handoff_not_hidden_by_twenty_ineligible_notes(logged_in: TestEnv, reason: str) -> None:
    from ling.infra.models import Window

    env = logged_in
    source, old, target = await _new_session(env), await _new_session(env), await _new_session(env)
    await _consent(env, "memory.cross_device")
    async with session_scope() as db:
        service = HandoffService(db, actor_id=env.settings.actor_id)
        topic = "看看自制的蓝花书签。"
        valid = await service.create(subject_id=env.subject_id, source_window_id=source, recent_topic=topic)
        for _ in range(20):
            await service.create(subject_id=env.subject_id, source_window_id=old, recent_topic="手边的其他事。")
        window = await db.get_one(Window, old)
        if reason == "archived":
            window.archived = True
        else:
            window.visibility = "group_scope"
        await db.flush()
        found = await service.read(subject_id=env.subject_id, current_window_id=target, validate_window=True)
        assert found and found.capsule_id == valid.capsule_id


async def test_concurrent_claim_and_recheck_do_not_issue_a_second_group_copy(logged_in: TestEnv) -> None:
    env = logged_in
    await _publish(env, {"memory": {"gist_mode": "records"}})
    await _install(env, FakeOneBot())
    await _bind(env)
    await _consent(env, "memory.cross_device")
    await _consent(env, "public_publish")
    start = await _qq(env, 681713, "[CQ:at,qq=10001] 下午去书市吗？", group=True)
    await _completed_prompt(start)
    target, _ = await source_id(start)
    issued = await _qq(env, 681714, f"/续接群 {target} 书市在东侧廊桥等。")
    assert issued.get("delivered")
    audience = {"subject_id": env.subject_id, "current_window_id": target}

    async def discoverable_by_old_reader():
        async with session_scope() as db:
            return await db.scalar(select(HandoffCapsuleRow.id).where(
                HandoffCapsuleRow.target_window_id == target, HandoffCapsuleRow.expires_at > func.now(),
            ))

    async def claim():
        async with session_scope() as db:
            return await HandoffService(db, actor_id=env.settings.actor_id).read(
                **audience, user_text="接着聊", validate_window=True,
            )

    assert await discoverable_by_old_reader() is not None
    async with asyncio.timeout(10):
        resolutions = await asyncio.gather(claim(), claim())
    granted = [item for item in resolutions if item is not None]
    assert len(granted) == 1 and granted[0].recent_topic == "书市在东侧廊桥等。"
    ref = granted[0].authorization
    assert ref and await claim() is None
    assert await discoverable_by_old_reader() is None
    async with session_scope() as db:
        service = HandoffService(db, actor_id=env.settings.actor_id)
        assert await service.authorized(ref, **audience)
        assert await service.revoke(granted[0].capsule_id, subject_id=env.subject_id)
        assert not await service.authorized(ref, **audience)
    assert await claim() is None
