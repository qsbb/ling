"""Members can pull their own verified text without a proactive message or broader work access."""

import json

import pytest

from ling.infra.db import session_scope
from ling.infra.models import WorkRow
from ling.kernel.work import delivery
from tests.integration import test_tools_turn_wiring as wiring
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.integration.test_work import Model, advance
from tests.integration.test_work_approval_access import alter
from tests.integration.test_work_approval_access import member as member
from tests.integration.test_work_chat_terms import call, open_window, turn
from tests.integration.test_work_terms import messages

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("loss", ["withdraw", "account", "forget"])
async def test_original_requester_can_read_one_current_edition(logged_in, member, endpoint, loss):
    owner = logged_in
    await wiring._bind_model(owner, enabled=True, kind="local")
    win = await open_window(member)
    other = await open_window(member)
    (created,) = await turn(member, endpoint, win, "写一封信，只保存", call(0, "start"))
    wid = json.loads(created["data"])["id"]
    url = f"/v1/sessions/{win}/saved-results"
    assert (await member.client.get(url)).json() == []
    assert await advance(owner.settings, Model(dict(action="write", text="紫藤花和青灯")))
    async with session_scope() as db:
        ref = (await db.get_one(WorkRow, wid)).progress["latest"]
    assert (await member.client.get(url)).json() == []
    assert await advance(owner.settings, Model(dict(action="submit", ref=ref, note="已核对")))
    result = await member.client.get(url)
    assert result.status_code == 200 and "紫藤花" not in result.text
    [entry] = result.json()
    assert entry["id"] == wid and entry["ref"] == ref
    path = url + f"/{wid}/{entry['revision']}/{ref}"
    response = await member.client.get(path)
    assert response.json()["body"] == "紫藤花和青灯"
    assert "no-store" in response.headers["cache-control"]
    assert (await member.client.get(f"/v1/work/{wid}")).status_code == 403
    assert (await owner.client.get(path)).status_code == 404
    assert (await member.client.get(path.replace(win, other))).status_code == 404
    assert (await member.client.get(path + "0")).status_code == 404
    assert not await delivery.dispatch(owner.settings)
    assert "紫藤花和青灯" not in await messages(win)
    if loss == "withdraw":
        assert (await member.client.post(path + "/withdraw", json={})).status_code == 200
    elif loss == "account":
        await alter(member, "back")
    else:
        from ling.domains.work import service

        async with session_scope() as db:
            await service.forget_subject(db, member.subject_id, window_id=win)
    assert (await member.client.get(path)).status_code in {401, 404}
