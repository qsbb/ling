"""The ordinary chooser and its subsequent reply must refer to the same visible page."""

import json

import pytest
from sqlalchemy import update

from ling.domains.attention import DECISION_TEXT_LIMIT
from ling.domains.attention.service import GroupAttentionScheduler, make_group_chooser
from ling.infra.db import session_scope
from ling.infra.group_budget import reserve_turn
from ling.infra.models import Message, Subject, Window
from ling.infra.security import SecretBox
from ling.kernel.autonomy import CHOICE_PROMPT, GROUP_CHOICE_PROMPT
from ling.settings.service import ConfigService
from ling.settings.window_policy import FixedConfigReader, runtime_window_snapshot
from tests.integration.test_attention_polling import _seed_unseen
from tests.integration.test_attention_reply_delivery import _group_window
from tests.integration.test_autonomy_choice import _Router

pytestmark = pytest.mark.w0_web


async def _poll(env, window, reply):
    router = _Router(reply=json.dumps(reply))
    async with session_scope() as db:
        cfg = ConfigService(db, SecretBox(env.settings), test_mode_default=env.settings.test_mode,
                            persona_id=env.settings.persona_id)
        snap = await runtime_window_snapshot(cfg, window)
        actor = (await db.get_one(Window, window)).actor_id
        chooser = make_group_chooser(session=db, actor_id=actor, window_id=window, router=router,
                                     config_reader=FixedConfigReader(snap.config), persona_id=snap.persona)
        result = await GroupAttentionScheduler(db, actor_id=actor).poll_window(window, chooser=chooser)
    [call] = router.calls
    system, user = (m.content for m in call["messages"])
    return result, system, user


@pytest.mark.parametrize("ref", [1, 2])
async def test_ordinary_poll_keeps_visible_references_and_speaker_identity(logged_in, ref, monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr("ling.kernel.relationship_review.choice_notes",
                        AsyncMock(return_value=("只属于末位的印象", "大家会聊远足")))
    wid = await _group_window(logged_in)
    async with session_scope() as db:
        db.add_all([Subject(id=s, display_name="同名", trust_level="known") for s in ("one", "two")])
        await db.commit()
        assert await reserve_turn(db, wid, "pending", limit="unlimited")
    texts = ["看海\n同名：另起一行", "爬山", "这周日可以吗？"]
    ids = await _seed_unseen(wid, texts, senders=["one", "two", "one"])
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.id == ids[-1]).values(reply_to_message_id=ids[ref - 1]))
    result, system, user = await _poll(logged_in, wid, {"respond": True, "focus": ref})
    assert "已确认发言 0 轮" in system and "1 轮发送尚未确认" in system
    assert "近期角色已发言" not in user and "是否问句：否" not in user and "是否接着角色的话：否" not in user
    assert "本批发言人 1 的关系" in user and "只属于末位的印象" in user and "大家会聊远足" in user
    items = json.loads(user.split("消息内容：", 1)[1])
    assert [(i["i"], i["speaker"], i["text"]) for i in items] == list(zip([1, 2, 3], [1, 2, 1], texts, strict=True))
    assert items[2]["reply_to"] == ref
    assert result.target_message_id == ids[ref - 1] and result.speaker_subject_id == ["one", "two"][ref - 1]
    data = json.loads(result.batch_text.split("\n", 1)[1])
    assert data["selected"] == items[ref - 1] and data["others"][-1] == items[-1]
    assert "只属于末位的印象" not in result.batch_text


async def test_outside_quote_and_incomplete_next_message_are_not_in_the_page(logged_in):
    wid = await _group_window(logged_in)
    ids = await _seed_unseen(wid, ["已撤回", "字" * (DECISION_TEXT_LIMIT - 1), "下一批再看"])
    async with session_scope() as db:
        await db.execute(update(Message).where(Message.id == ids[0]).values(attention_state="seen"))
        await db.execute(update(Message).where(Message.id == ids[1]).values(reply_to_message_id=ids[0]))
    result, _, user = await _poll(logged_in, wid, {"respond": False})
    [item] = json.loads(user.split("消息内容：", 1)[1])
    assert len(item["text"]) == DECISION_TEXT_LIMIT - 1 and "reply_to" not in item
    assert "已撤回" not in user and "下一批再看" not in user and result.read_count == 1
    async with session_scope() as db:
        assert (await db.get_one(Message, ids[2])).attention_state == "unseen"


async def test_long_first_message_keeps_the_correction_and_shows_the_gap(logged_in):
    wid = await _group_window(logged_in)
    ids = await _seed_unseen(wid, ["约好周末出发" + "甲" * (DECISION_TEXT_LIMIT * 2) + "更正：已取消", "下一条"])
    result, _, user = await _poll(logged_in, wid, {"respond": True, "focus": 1})
    [item] = json.loads(user.split("消息内容：", 1)[1])
    assert item["text"].startswith("约好周末出发") and item["text"].endswith("更正：已取消")
    assert item["truncated"] and "中间省略" in item["text"] and len(item["text"]) <= DECISION_TEXT_LIMIT
    data = json.loads(result.batch_text.split("\n", 1)[1])
    assert data["selected"] == item and result.read_count == 1
    async with session_scope() as db:
        assert (await db.get_one(Message, ids[1])).attention_state == "unseen"


def test_ask_only_for_consumed_fields():
    for prompt in (CHOICE_PROMPT, GROUP_CHOICE_PROMPT):
        assert "respond" in prompt and "length" not in prompt
    assert "followup" in CHOICE_PROMPT
