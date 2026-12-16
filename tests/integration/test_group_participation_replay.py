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
    menu = next((s for s in systems if "附加动作只在第一行写" in s), "")
    instructions = [s for s in systems if "附加动作只在第一行写" not in s]
    system = "\n".join(instructions)
    flags = [x for x in FORCE if x in system]
    return {
        "force": flags,
        "persona": PERSONA in system,
        "option": "沉默" in menu,
        "totals": re.findall(r"本群最近\s*5\s*分钟已确认发言\s*(\d+)\s*轮[，,]\s*共\s*(\d+)\s*条", system),
    }


def answer(prompt: str) -> str:
    return TEXT if observe(prompt)["force"] else "<<动作 {code} 沉默>>"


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
        assert bool(flags["force"]) is required
        assert flags["totals"] == [(str(confirmed), str(confirmed))]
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
    room.answer = "我那台换过风扇。"
    assert (await room.offer(71201, "机器有点响。"))["delivered"]
    assert room.peer.attempts
    room.answer = "<<动作 {code} 旁听>>"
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
    from ling.domains.persona.scenarios import render

    await set_scenarios(room)
    await room.configure(debug=True)
    silent = "<<动作 {code} 旁听>>"
    _, first = await room.choose(71301, "我试过了。", silent)
    assert_participation_scenario(first, addressed=False)
    default = render({}, "group_unaddressed")
    assert default and default not in first
    for mid, narrative in enumerate((PERSONA * 100, ""), 71302):
        updated = await room.env.client.put("/v1/persona", json={
            "display_name": "小岚", "system_prompt": narrative, "traits": {}, "boundaries": [],
            "scenario_prompts": {"group_unaddressed": "  "},
        })
        assert updated.status_code == 200, updated.text
        _, prompt = await room.choose(mid, "又换了一种。", silent)
        assert prompt.count(default) == int(bool(narrative))
        assert ORDINARY not in prompt and CALLED not in prompt
        async with session_scope() as db:
            snapshot = await db.scalar(select(PromptSnapshot).order_by(PromptSnapshot.created_at.desc()))
            ctx = snapshot.payload["context"]
            assert ctx.get("participation_scenario_source") == ("default" if narrative else None)
            if narrative:
                assert ctx["persona_revision"] == updated.json()["revision"]
    assert not room.peer.attempts
