"""有依据的关系回顾独立于自动投影与短时情绪。"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import AffectState, OutboxEvent, RelationshipEvent
from ling.worker import handle_relationship_update
from tests.integration.conftest import TestEnv, read_sse

pytestmark = pytest.mark.w0_web


async def _send(client, session_id: str, text: str):
    body = {"client_turn_id": str(uuid.uuid4()), "text": text}
    response = await client.post(f"/v1/sessions/{session_id}/turns", json=body)
    return await read_sse(response)


async def test_completed_turn_enqueues_relationship_update(logged_in: TestEnv) -> None:
    session_id = (
        await logged_in.client.post("/v1/sessions", json={"title": "关系链路"})
    ).json()["session_id"]
    await _send(logged_in.client, session_id, "谢谢你陪我聊天")

    async with session_scope() as session:
        rows = list(
            (
                await session.execute(
                    select(OutboxEvent).where(OutboxEvent.topic == "relationship.update")
                )
            ).scalars()
        )
    assert rows, "完成的轮次应登记 relationship.update"
    assert dict(rows[-1].payload or {}).get("user_text") == "谢谢你陪我聊天"


@pytest.mark.parametrize("text", [
    "谢谢你，今天聊得很开心", "你错了，周三才开会。", "真是谢谢你，又把事情搞砸了。",
    "我按约定完成了任务吗？", "我喜欢的书今天绝版了。", "你错了，我很失望，别再这样了",
])
async def test_user_words_do_not_assign_scores_or_emotions(logged_in: TestEnv, text: str) -> None:
    from ling.domains.relationship.service import RelationshipService

    session_id = (
        await logged_in.client.post("/v1/sessions", json={"title": "一次互动"})
    ).json()["session_id"]
    async with session_scope() as db:
        row = await RelationshipService(db).state(logged_in.subject_id)
        row.familiarity, row.trust = 0.8, -0.25
    await _send(logged_in.client, session_id, text)
    async with session_scope() as db:
        job = (await db.scalars(select(OutboxEvent).where(OutboxEvent.topic == "relationship.update"))).one()
        payload = dict(job.payload)
    await handle_relationship_update(payload)
    async with session_scope() as db:
        row = await RelationshipService(db).state(logged_in.subject_id)
        assert (row.familiarity, row.trust) == (0.8, -0.25)
        assert not await db.scalar(select(AffectState))
        assert not await db.scalar(select(RelationshipEvent).where(RelationshipEvent.turn_id == payload["turn_id"]))


async def test_neutral_text_changes_nothing(logged_in: TestEnv) -> None:
    """中性闲聊不改变关系投影——避免"说一句话关系就变"的假拟人。"""
    await handle_relationship_update(
        {
            "subject_id": logged_in.subject_id,
            "turn_id": "turn_neutral",
            "user_text": "今天天气不错",
        }
    )
    async with session_scope() as session:
        events = list(
            (
                await session.execute(
                    select(RelationshipEvent).where(
                        RelationshipEvent.subject_id == logged_in.subject_id
                    )
                )
            ).scalars()
        )
    assert events == []


async def test_conflict_does_not_grant_anything(logged_in: TestEnv) -> None:
    """情绪与关系只影响措辞，不能放宽权限（设计文档 §6.3）。"""
    from ling.contracts.v1 import ActionIntent, Visibility
    from ling.domains.affect.service import AffectService
    from ling.kernel.policy import PolicyContext, PolicyGate

    await handle_relationship_update(
        {
            "subject_id": logged_in.subject_id,
            "turn_id": "turn_conflict",
            "user_text": "你错了，我很生气",
        }
    )
    async with session_scope() as session:
        affect = await AffectService(session).current()
    assert affect.emotion in {"uneasy", "calm"}

    # 无论情绪如何，未授权的相机仍然被拒
    decision = PolicyGate().evaluate(
        ActionIntent(intent_id="i", kind="perception.camera"),
        PolicyContext(
            subject_id=logged_in.subject_id,
            window_id="win",
            visibility=Visibility.subject_private,
            is_group=False,
        ),
    )
    assert decision.allowed is False


async def test_handler_ignores_empty_payload() -> None:
    await handle_relationship_update({})
    await handle_relationship_update({"subject_id": "s"})



def test_a_question_or_quotation_is_not_a_correction() -> None:
    from ling.domains.relationship.continuity import interaction_kind

    assert interaction_kind("我不是说过我在等你吗？") is None
    assert interaction_kind("我不是在难过，只是累了。") == "clarification"
    assert interaction_kind("他说“我不是在难过，只是累了”。") is None
