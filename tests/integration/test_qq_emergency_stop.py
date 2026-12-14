"""急停后不得以原版本继续发送。普通恢复不影响其他窗口。"""
from __future__ import annotations

import json

import pytest

from ling.infra.db import session_scope
from ling.infra.models import Operation, Window
from ling.kernel import channel_actions as actions
from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry
from tests.integration.test_qq_private_defaults import private_chat
from tests.integration.test_qqbot_loop import CFG, _bare_connector, _c2c_event

SOURCE, TARGET = "qa_web", "qa_local_chat"


@pytest.mark.parametrize("case", ["global", SOURCE, TARGET, "unrelated", "legacy", "during_lookup"])
async def test_pending_qq_action_cannot_outlive_either_windows_permit(logged_in, case):
    settings = logged_in.app.state.settings
    registry = EmergencyStopRegistry(settings.data_dir / EMERGENCY_STOP_FILENAME)
    connector, peer = _bare_connector(CFG)
    await private_chat(logged_in, connector)
    connector.normalize_inbound(json.loads(_c2c_event()))
    async with session_scope() as db:
        db.add(Window(
            id=SOURCE, title="发布申请", channel="web", visibility="subject_private",
            actor_id=settings.actor_id, persona_id=settings.persona_id, subject_id=logged_in.subject_id,
        ))
        await db.flush()
        await actions.set_grants(
            db, actor=settings.actor_id, window_id=SOURCE, target_window_id=TARGET,
            revision=0, tools=["qqbot_c2c_reply"],
        )
    scope = actions.Scope(settings.actor_id, logged_in.subject_id, SOURCE, "turn:qa_pending", 1)
    proposed = await actions.propose(
        settings, scope, lambda _: connector, "qqbot_c2c_reply", {"text": "仅发送一次"},
    )
    assert proposed["state"] == "awaiting_confirmation" and not peer.sends
    if case == "legacy":
        async with session_scope() as db:
            op = await db.get(Operation, proposed["id"])
            op.payload = {k: v for k, v in op.payload.items() if k != "permit"}
    elif case != "during_lookup":
        registry.activate(case)
        registry.clear(case)
    async with session_scope() as db:
        detail = await actions.inspect_operation(db, settings, proposed["id"])
        assert detail["can_confirm"] is (case in {"unrelated", "during_lookup"})

    def resolve(window):
        if case == "during_lookup":
            registry.activate(TARGET)
            registry.clear(TARGET)
        return connector

    result = await actions.dispatch(
        settings, proposed["id"], resolve, decision="confirm",
        expected_digest=proposed["digest"], operator=logged_in.subject_id,
    )
    assert result["status"] == ("succeeded" if case == "unrelated" else "denied")
    assert len(peer.sends) == (1 if case == "unrelated" else 0)


async def test_stop_and_resume_requires_a_fresh_model_decision(logged_in):
    settings = logged_in.app.state.settings
    registry = EmergencyStopRegistry(settings.data_dir / EMERGENCY_STOP_FILENAME)
    connector, peer = _bare_connector(CFG)
    project = await private_chat(logged_in, connector)
    connector.normalize_inbound(json.loads(_c2c_event()))
    stale = (await project())["qqbot_c2c_reply"][1]
    registry.activate(TARGET)
    assert not await project()
    registry.clear(TARGET)
    assert json.loads(await stale({"text": "旧决定"}))["status"] == "denied"
    assert not peer.sends
    current = (await project())["qqbot_c2c_reply"][1]
    assert json.loads(await current({"text": "新决定"}))["status"] == "succeeded"
    assert len(peer.sends) == 1 and peer.sends[0]["body"]["content"] == "新决定"
