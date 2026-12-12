"""Foreground ownership, witnessed context and the stage-one activity entry."""
import json
from datetime import UTC, datetime, timedelta

import pytest

from ling.domains.activity.service import ActivityService
from ling.infra.db import session_scope
from tests.integration.test_tools_turn_wiring import endpoint as endpoint

pytestmark = pytest.mark.w0_web
NOW = datetime(2026, 6, 8, 10, tzinfo=UTC)


async def test_background_work_does_not_choose_foreground(logged_in):
    async with session_scope() as session:
        svc = ActivityService(session)
        editor = await svc.propose(kind="editor", origin="tool_receipt")
        build = await svc.propose(kind="build", origin="tool_receipt")
        for item in (editor, build):
            await svc.transition(item.activity_id, "running", now=NOW)
        assert await svc.current() is None
        await svc.observe(editor.activity_id, receipt_ref="editor:open", at=NOW, foreground=True,
                          focus="稿件", step="写到第二段", last_operation="输入", resume_point="第2段第3行",
                          waiting_environment=False)
        await svc.observe(build.activity_id, receipt_ref="build:started", at=NOW+timedelta(seconds=1),
                          last_operation="启动编译", waiting_environment=True)
        current = await svc.current()
        assert current.activity_id == editor.activity_id
        assert current.attention.waiting_environment is False
        assert current.attention.stopping_place is None
        assert "interruption" not in current.checkpoint
        await svc.observe(build.activity_id, receipt_ref="build:open", at=NOW+timedelta(seconds=2),
                          foreground=True, focus="编译日志")
        assert (await svc.current()).activity_id == build.activity_id
        old = next(row for row in await svc.history() if row.activity_id == editor.activity_id)
        assert old.checkpoint["interruption"]["resume_point"] == "第2段第3行"
        assert old.state == "running"


async def test_old_focus_receipt_cannot_undo_later_switch(logged_in):
    async with session_scope() as session:
        svc = ActivityService(session)
        first, second = [await svc.propose(kind=name, origin="tool_receipt", visibility="public")
                         for name in ("editor", "console")]
        for item in (first, second):
            await svc.transition(item.activity_id, "running", now=NOW)
        await svc.observe(second.activity_id, receipt_ref="console:2", at=NOW+timedelta(seconds=2),
                          foreground=True, focus="终端")
        await svc.observe(first.activity_id, receipt_ref="editor:1", at=NOW+timedelta(seconds=1),
                          foreground=True, focus="编辑器")
        assert (await svc.current()).activity_id == second.activity_id
        await svc.observe(first.activity_id, receipt_ref="editor:3", at=NOW+timedelta(seconds=3),
                          foreground=True, focus="编辑器")
        assert (await svc.current()).activity_id == first.activity_id


async def test_own_private_clues_stay_on_personal_lane(logged_in):
    from ling.infra.models import Window
    from ling.kernel.activity_focus import current_view, own_clues
    from tests.integration.test_w0_web import _new_session

    win = await _new_session(logged_in.client, "隔离测试")
    async with session_scope() as session:
        actor = logged_in.settings.actor_id
        svc = ActivityService(session, actor_id=actor)
        window = await session.get(Window, win)
        for visibility in ("actor_private", "public"):
            item = await svc.propose(kind="编辑器", origin="tool_receipt", visibility=visibility)
            await svc.transition(item.activity_id, "running", now=NOW)
            await svc.observe(item.activity_id, receipt_ref=f"editor:{visibility}", at=NOW,
                              foreground=True, focus="草稿", last_operation="读取缓冲区")
            assert (await own_clues(session, actor))["眼前"]["上次实际操作"] == "读取缓冲区"
            visible = await current_view(session, actor=actor, window=window)
            if visibility == "public":
                assert visible.activity_id == item.activity_id
            else:
                assert visible is None


@pytest.mark.parametrize("visibility", ["actor_private", "public"])
@pytest.mark.parametrize("low_energy", [False, True])
async def test_web_decides_whether_to_reply_with_visible_focus(logged_in, endpoint, visibility, low_energy):
    from ling.domains.presence.service import PresenceService
    from ling.kernel.autonomy import CHOICE_PROMPT, SILENCE_MARKER
    from ling.kernel.private_interaction import PRIVATE_CHOICE_PROMPT
    from tests.integration.test_tools_turn_wiring import _bind_model, _draft, _publish
    from tests.integration.test_w0_web import _new_session, _send

    await _bind_model(logged_in, enabled=False)
    await _publish(logged_in, await _draft(logged_in, {"dialogue": {"private_may_stay_silent": True}}))
    window = await _new_session(logged_in.client, "聊天")
    async with session_scope() as session:
        svc = ActivityService(session, actor_id=logged_in.settings.actor_id)
        if low_energy:
            state = await PresenceService(session, actor_id=logged_in.settings.actor_id).settle()
            state.energy = 45
        item = await svc.propose(kind="editor", origin="tool_receipt", visibility=visibility)
        await svc.transition(item.activity_id, "running", now=NOW)
        await svc.observe(item.activity_id, receipt_ref="editor:cursor", at=NOW, foreground=True,
                          step="写到红砖窗台", resume_point="继续画第八块砖")
    answer = json.dumps({"respond": False, "reason": "先忙", "length": "brief"}) if low_energy else SILENCE_MARKER
    endpoint.script.append(({"content": answer}, "stop"))
    events = await _send(logged_in.client, window, "有空聊两句吗？")
    assert events[0][1]["decision"] == ("silence" if low_energy else "pending")
    assert events[-1][1]["decision"] == "silence"
    assert not any(name == "delta" for name, _ in events)
    request, = endpoint.requests
    body = " ".join(str(x.get("content", "")) for x in request["messages"])
    assert (CHOICE_PROMPT in body) is low_energy
    assert (PRIVATE_CHOICE_PROMPT in body) is not low_energy
    assert ("写到红砖窗台" in body) == (visibility == "public")
    assert ("继续画第八块砖" in body) == (visibility == "public")
