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
    persona = await room.env.client.put(
        "/v1/persona", json={"display_name": "小岚", "system_prompt": PERSONA},
    )
    assert persona.status_code == 200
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
