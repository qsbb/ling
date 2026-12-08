import json

from sqlalchemy import select

from ling.domains.activity.service import ActivityService
from ling.infra.db import session_scope
from ling.infra.models import IdempotencyKey, Message, Window, utcnow
from ling.infra.platform_messages import ONEBOT_VIEW_SOURCE_SCOPE
from ling.kernel.activity_focus import conversation_clues, conversation_focus_tool
from tests.integration.test_independent_activity import _base


async def test_onebot_focus_only_when_same_account_observed_native_input(logged_in,monkeypatch):
    _, wid = await _base(logged_in,monkeypatch)
    actor = logged_in.settings.actor_id
    async with session_scope() as db:
        window = await db.get(Window,wid)
        msg = await db.scalar(select(Message).where(Message.window_id==wid,Message.role=="user").limit(1))
        mapping = await db.scalar(select(IdempotencyKey).where(IdempotencyKey.key==msg.id,
                                                           IdempotencyKey.scope==ONEBOT_VIEW_SOURCE_SCOPE))
        actual = mapping.result_ref
        svc = ActivityService(db,actor_id=actor)
        for visibility in ("actor_private","public"):
            item = await svc.propose(kind="draft",origin="tool_receipt",visibility=visibility)
            await svc.transition(item.activity_id,"running")
            await svc.observe(item.activity_id,receipt_ref="cursor:"+visibility,at=utcnow(),
                              foreground=True,step="第五行",resume_point="第五行")
            clue=await conversation_clues(db,actor=actor,subject=window.subject_id,window_id=wid)
            assert bool(clue) == (visibility=="public")
        _,switch=conversation_focus_tool(actor=actor,subject_id=window.subject_id,window_id=wid,
                                        turn_id=msg.turn_id,current_id=item.activity_id)
        mapping.result_ref="1234567:"+actual.partition(":")[2]
        native = msg.id
    assert "原活动已不在前台" in await switch({})
    async with session_scope() as db:
        svc=ActivityService(db,actor_id=actor)
        assert (await svc.current()).activity_id == item.activity_id
        mapping=await db.scalar(select(IdempotencyKey).where(IdempotencyKey.key==native,
                                                          IdempotencyKey.scope==ONEBOT_VIEW_SOURCE_SCOPE))
        mapping.result_ref=actual
    receipt=json.loads(await switch({}))
    assert receipt=={"切到本对话":True,"打开的消息":native}
    async with session_scope() as db:
        history = await ActivityService(db,actor_id=actor).history()
        old=next(row for row in history if row.activity_id==item.activity_id)
        assert old.checkpoint["interruption"]["resume_point"]=="第五行"
