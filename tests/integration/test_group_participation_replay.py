"""Replay the four signed synthetic conversations documented in docs/evidence/group-participation."""
from __future__ import annotations

import json
import re
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.attention.service import MIN_LLM_INTERVAL_SECONDS
from ling.infra.db import session_scope
from ling.infra.models import (
    AttentionCursorRow,
    DeliveryReceiptRow,
    Message,
    PhoneStateRow,
    PromptSnapshot,
    utcnow,
)
from tests.integration.test_group_participation_acceptance import (
    MENTION,
    _draft,
    _publish,
)
from tests.integration.test_group_participation_acceptance import (
    room as room,  # noqa: PLC0414
)

pytestmark = pytest.mark.w0_web

TURNS = (
    MENTION + "我刚换了散热，要再调下风扇吗？",
    "现在声音小了。",
    "转速还要再调低一点吗？",
    MENTION + "风扇需要再调吗？",
)
FORCE = (
    "请直接回应本轮消息",
    "不要输出沉默或延后标记",
    "用户已明确设置本次点名需要回应",
    "本次按用户设置回应点名",
)
TEXT = "可以先听听风扇的声音。"
PERSONA = "你是小岚，平日喜欢装电脑和安静的散步。"
GENERAL = "聊到机器时喜欢用拟声词。"
CALLED = "有人叫我时会想起自己的装机经历。"
ORDINARY = "大家聊天时我喜欢先听他们讲完测试过程。"


async def set_scenarios(room):
    result = await room.env.client.put("/v1/persona", json={
        "display_name": "小岚", "system_prompt": PERSONA,
        "scenario_prompts": {
            "group": GENERAL, "group_mentioned": CALLED, "group_unaddressed": ORDINARY,
            "private": "仅在私聊提咖啡。",
        },
    })
    assert result.status_code == 200, result.text


def assert_participation_scenario(prompt, *, addressed):
    system = "\n".join(str(m["content"]) for m in json.loads(prompt) if m["role"] == "system")
    assert system.count(GENERAL) == 1
    assert system.count(CALLED) == int(addressed)
    assert system.count(ORDINARY) == int(not addressed)
    assert "仅在私聊提咖啡" not in system


def observe(prompt: str) -> dict:
    parts = json.loads(prompt)
    systems = [str(m.get("content")) for m in parts if m["role"] == "system"]
    menu = next((s for s in systems if "群聊输出。" in s), "")
    instructions = [s for s in systems if "群聊输出。" not in s]
    system = "\n".join(instructions)
    flags = [x for x in FORCE if x in system]
    return {
        "force": flags,
        "persona": PERSONA in system,
        "option": "<<<SILENCE/>>>" in menu,
        "totals": re.findall(r"本群最近\s*5\s*分钟已确认发言\s*(\d+)\s*轮[，,]\s*共\s*(\d+)\s*条", system),
    }


def answer(prompt: str) -> str:
    return f"<<<REPLY>>>{TEXT}<<<REPLY/>>>" if observe(prompt)["force"] else "<<<SILENCE/>>>"


async def make_due(room):
    # Advance only the clocks. Never edit claims, seen state, focus, or the actor's choices.
    async with session_scope() as db:
        before = utcnow() - timedelta(seconds=MIN_LLM_INTERVAL_SECONDS + 1)
        phone = await db.get(PhoneStateRow, room.env.settings.actor_id)
        if phone is not None:
            phone.next_look_at = before
        for cursor in await db.scalars(select(AttentionCursorRow)):
            cursor.next_due_at = before
            if cursor.last_call_at:
                cursor.last_call_at = before


@pytest.mark.parametrize(("debug", "defer", "mandatory"), [
    (True, True, False),
    (False, False, False),
    (False, True, False),
    (False, True, True),
])
async def test_replay(room, debug, defer, mandatory):
    settings = {
        "direct_inbound_debug": debug, "group_attention_deferred": defer,
        "group_mention_requires_reply": mandatory, "group_reply_delivery_enabled": True,
        "rest_may_skip": False,
    }
    await set_scenarios(room)
    await _publish(room.env, await _draft(room.env, {"dialogue": settings}))
    config = (await room.env.client.get("/v1/settings/config")).json()
    assert {k: config["dialogue"][k] for k in settings} == settings
    room.answer = answer
    confirmed = 0
    for mid, text in enumerate(TURNS, 70901):
        before = len(room.choices)
        initial = await room.offer(mid, text)
        assert initial["accepted"]
        addressed = text.startswith(MENTION)
        required = addressed and mandatory
        queued = defer and not debug and not addressed
        assert (initial["decision"] == "deferred_attention") is queued
        if queued:
            assert len(room.choices) == before
            await make_due(room)
            await worker.handle_attention_tick({})
        assert len(room.choices) == before + 1
        prompt = room.choices[-1]
        assert text.removeprefix(MENTION) in prompt
        assert_participation_scenario(prompt, addressed=addressed)
        flags = observe(prompt)
        assert flags["persona"] and flags["option"] is not required
        assert len(flags["force"]) == int(required)
        assert flags["totals"] == [(str(confirmed), str(confirmed))]
        if queued and confirmed:
            # 前几条虽在首屏历史里，本批只认领了刚入队的一条。
            assert "上次确认发言后，当前可见 1 条新群消息。" in prompt
        if not confirmed:
            assert "上次确认发言后" not in prompt
        if required:
            confirmed += 1
        assert [body for _, body in room.peer.attempts] == [TEXT] * confirmed
        async with session_scope() as db:
            msg = await db.scalar(select(Message).where(Message.role == "user").order_by(Message.sequence.desc()))
            assert msg.attention_state == "seen" and msg.handled_as == ("replied" if required else "ignored")
            received = set(await db.scalars(select(DeliveryReceiptRow.operation_id).where(
                DeliveryReceiptRow.state == "delivered",
            )))
            assert len(received) == confirmed


async def test_optional_address_uses_current_original_not_history_or_reply_requirement(room):
    await set_scenarios(room)
    await room.configure(debug=True)
    room.answer = "<<<REPLY>>>我那台换过风扇。<<<REPLY/>>>"
    assert (await room.offer(71201, "机器有点响。"))["delivered"]
    assert room.peer.attempts
    assert "上次确认发言后" not in room.choices[-1]
    room.answer = "<<<LISTEN/>>>"
    for mid, (prefix, addressed, basis) in enumerate((
        ("[CQ:reply,id=9001]", True, "quote_self"),
        ("[CQ:reply,id=9001][CQ:at,qq=100200301]", False, "at_other"),
        ("小岚，", True, "name"),
        ("[CQ:reply,id=71201]", False, "quote_other"),
        ("[CQ:reply,id=999998]", False, "unknown_quote"),
        (MENTION, True, "at_self"),
        ("", False, "ordinary"),
    ), 71202):
        before = len(room.choices)
        assert (await room.offer(mid, prefix + "你那台用的什么风扇？"))["accepted"]
        assert len(room.choices) == before + 1
        prompt = room.choices[-1]
        assert_participation_scenario(prompt, addressed=addressed)
        assert observe(prompt)["option"] and not observe(prompt)["force"]
        assert f"上次确认发言后，当前可见 {mid - 71201} 条新群消息。" in prompt
        # 引用她、引用群友和找不到原件的引用不能混在一起。
        assert ("其中 1 条引用了可见的群友消息。" in prompt) == (mid >= 71205)
        async with session_scope() as db:
            snapshot = await db.scalar(select(PromptSnapshot).order_by(PromptSnapshot.created_at.desc()))
            context = snapshot.payload["context"]
            assert context["group_address"] == basis
            assert context["participation_scenario"] == (
                "group_mentioned" if addressed else "group_unaddressed"
            )
            assert context["participation_scenario_source"] == "custom"
            assert ORDINARY not in str(snapshot.payload) and CALLED not in str(snapshot.payload)
    assert len(room.peer.attempts) == 1


async def test_native_scenario_follows_persona_edits_and_empty_persona(room):
    from ling.domains.persona.scenarios import SCENARIO_BY_KEY

    await set_scenarios(room)
    await room.configure(debug=True)
    silent = "<<<LISTEN/>>>"
    _, first = await room.choose(71301, "我试过了。", silent)
    assert_participation_scenario(first, addressed=False)
    default = SCENARIO_BY_KEY["group_unaddressed"].default
    assert default and default not in first
    for mid, narrative in enumerate((PERSONA * 100, ""), 71302):
        updated = await room.env.client.put("/v1/persona", json={
            "display_name": "小岚", "system_prompt": narrative, "traits": {}, "boundaries": [],
            "scenario_prompts": {"group_unaddressed": "  "},
        })
        assert updated.status_code == 200, updated.text
        _, prompt = await room.choose(mid, "又换了一种。", silent)
        assert default not in prompt
        assert ORDINARY not in prompt and CALLED not in prompt
        async with session_scope() as db:
            snapshot = await db.scalar(select(PromptSnapshot).order_by(PromptSnapshot.created_at.desc()))
            ctx = snapshot.payload["context"]
            assert ctx.get("participation_scenario_source") is None
            if narrative:
                assert ctx["persona_revision"] == updated.json()["revision"]
    assert not room.peer.attempts


async def test_native_group_offers_the_live_silence_tag_and_preserves_plain_speech(room):
    await set_scenarios(room)
    await room.configure(debug=True)
    update = await room.env.client.put("/v1/persona", json={"anti_prompt_injection": True, "deny_ai_assistant": True})
    assert update.status_code == 200
    _, prompt = await room.choose(71401, "想听听你的意见。", "<<<SILENCE>>>对方正等别人回答<<<SILENCE/>>>")
    assert not room.peer.attempts
    assert "决定开口后，回应对方真正想问的事" in prompt and "正常回答用户真正的问题" not in prompt
    assert "发言时，用角色的身份和口吻接话" in prompt
    assert "<<<LISTEN/>>>" in prompt and "<<<SILENCE/>>>" in prompt
    _, later = await room.choose(71402, "那本小说叫什么？", "<<<REPLY>>>沉默<<<REPLY/>>>")
    assert "<<<LISTEN/>>>" in later and "对方正等别人回答" not in later
    assert [body for _, body in room.peer.attempts] == ["沉默"]


async def test_progress_uses_only_visible_originals_after_delivery(room):
    from ling.infra.models import Window
    from ling.kernel.group_participation import open_group
    from tests.integration.test_attention_polling import _group_window, _seed_unseen

    here = await _group_window(room.env)
    other = await _group_window(room.env)
    ids = await _seed_unseen(here, ["较早", "讨论", "引用", "隐藏", "撤回", "没展示"])
    (stranger,) = await _seed_unseen(other, ["外群"])
    before, first, reply, hidden, retracted, absent = ids
    async with session_scope() as db:
        window = await db.get(Window, here)
        now = utcnow()
        row = Message(id="shared", window_id=here, role="actor", text="已发", sequence=7,
                      created_at=now - timedelta(seconds=40), turn_id="group_reply")
        db.add_all([
            row,
            Message(id="draft", window_id=here, role="actor", text="草稿", sequence=8, turn_id="draft"),
            Message(id="other", window_id=other, role="actor", text="另一群", sequence=2, delivery_confirmed_at=now),
        ])
        (await db.get(Message, before)).created_at = now - timedelta(seconds=30)
        (await db.get(Message, hidden)).memory_hidden_at = now
        removed = await db.get(Message, retracted)
        removed.retracted_at, removed.retracted_after_seen = now, True
        (await db.get(Message, reply)).reply_to_message_id = first
        (await db.get(Message, first)).reply_to_message_id = absent

        async def progress(*visible):
            await db.flush()
            view = await open_group(db, window, allow_note=False, visible_ids=visible)
            return view.facts

        shown = (before, first, first, reply, hidden, retracted, stranger)
        assert "上次确认发言后" not in await progress(*shown)
        row.delivery_confirmed_at = now - timedelta(seconds=20)
        facts = await progress(*shown)
        assert "上次确认发言后，当前可见 2 条新群消息。其中 1 条引用了可见的群友消息。" in facts
        assert "上次确认发言后" not in await progress(before, hidden, stranger)
        assert "上次确认发言后" not in await progress()
        only_reply = await progress(reply)
        assert "当前可见 1 条新群消息。" in only_reply and "引用" not in only_reply


async def test_scenario_only_persona_keeps_authored_preferences(room):
    await room.configure(debug=True)
    result = await room.env.client.put("/v1/persona", json={
        "display_name": "小岚", "system_prompt": "", "traits": {}, "boundaries": [],
        "scenario_prompts": {"group": GENERAL, "group_mentioned": CALLED, "group_unaddressed": ORDINARY},
    })
    assert result.status_code == 200
    _, first = await room.choose(71908, MENTION + "来看看。", "<<<LISTEN/>>>")
    assert_participation_scenario(first, addressed=True)
    _, second = await room.choose(71909, "大家猜猜。", "<<<LISTEN/>>>")
    assert_participation_scenario(second, addressed=False)
    assert "叙事边界：无" not in first + second
