"""Private work through the actual turn, followed by independent worker decisions."""

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import Message, WorkRow
from ling.kernel.work import delivery
from tests.integration import test_tools_turn_wiring as wiring
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.integration.test_work import Model, advance, command, get


@pytest.mark.parametrize("mode", ["deliver", "notify"])
async def test_promised_delivery_requires_grant_then_receipt(logged_in, endpoint, mode):
    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    endpoint.tool_name = "work_manage"
    endpoint.arguments = {"action": "start", "delivery": mode}
    await wiring._web_turn(e, text="请写完夜班电车，交稿或通知我")
    async with session_scope() as db:
        row = (await db.scalars(select(WorkRow))).one()
        wid = row.id
    assert await advance(e.settings, Model(dict(action="write", text="第一站夜空")))
    ref = (await get(e, wid))["latest"]
    assert await advance(e.settings, Model(dict(action="submit", ref=ref, note="核对题目")))
    before = await get(e, wid)
    assert before["state"] == ("permission" if mode == "deliver" else "completed")
    assert before["delivery"]["state"] == "permission"
    assert not await delivery.dispatch(e.settings)
    await command(e, wid, "allow_delivery", text=mode)
    queued = await get(e, wid)
    assert queued["state"] == ("delivering" if mode == "deliver" else "completed")
    assert await delivery.dispatch(e.settings)
    assert not await delivery.dispatch(e.settings)
    after = await get(e, wid)
    assert after["state"] == "completed" and after["delivery"]["state"] == "delivered"
    async with session_scope() as db:
        msg = await db.get(Message, after["delivery"]["message"])
        assert msg.window_id == row.window_id
        assert msg.text == (
            "第一站夜空" if mode == "deliver" else "已完成「" + row.objective + "」"
        )
