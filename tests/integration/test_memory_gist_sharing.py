"""An outing may bring a conversation to mind without turning it into a like."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.conversation.context_sources import context_sources_available
from ling.infra.db import session_scope
from ling.infra.models import MemoryGist, MemoryRow, Message, Window
from ling.kernel.continuity_sharing import share_context
from tests.integration.conftest import TestEnv
from tests.integration.test_independent_activity import _activity, _base, _candidates, _SharingModel
from tests.integration.test_independent_onebot import _consent
from tests.integration.test_memory_gists import Router, latest, proposal
from tests.integration.test_memory_policy import _publish

pytestmark = pytest.mark.w0_web

RAW = "那晚我从青桐街回来，在雨里数了一排路灯，正好十盏。"
GIST = "曾聊到青桐街雨中的灯光。"
DETAIL = "还记得那一排亮着的灯。"


async def _recall_outing(env: TestEnv, patch: pytest.MonkeyPatch):
    transport, window = await _base(env, patch, fact=RAW)
    await _publish(env, {"memory": {"gist_mode": "active"}})
    refresh = await env.client.post("/v1/memory/gists/refresh", json={"action": "history"})
    assert refresh.status_code == 200 and refresh.json()["queued"] == 1, refresh.text
    model = Router()
    model.result = proposal(GIST)
    event = model.result["events"][0]
    event["title"]["text"] = "青桐街的灯"
    event["detail"] = {"text": DETAIL, "refs": ["a"]}
    patch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_memory_gist(await latest())
    async with session_scope() as db:
        gist = (await db.scalars(select(MemoryGist))).one()
        assert not await db.scalar(select(MemoryRow.id).where(MemoryRow.slot == "likes"))
    await _activity(env, place_id="qa-room", state="completed", evidence_kind="simulated_outcome")
    await worker.handle_proactive_collect({})
    assert not await _candidates()
    await _activity(env, place_id="qa-qingtong", state="completed", evidence_kind="simulated_outcome")
    await worker.handle_proactive_collect({})
    candidate, = await _candidates()
    assert candidate.related_memory_id == gist.id and candidate.target_window_id == window
    return transport, window, gist


@pytest.mark.parametrize("mode", ["share", "mute", "forget", "revoke", "keep", "chat", "timeout", "failure"])
async def test_private_outing_from_event(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    transport, window, gist = await _recall_outing(logged_in, monkeypatch)
    model = _SharingModel(mode if mode in {"keep", "chat"} else "share")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    prompt, = model.prompts
    assert json.loads(prompt)["当时聊过"] == GIST
    assert RAW not in prompt and DETAIL not in prompt and "十盏" not in prompt
    row, = await _candidates()
    if mode in {"keep", "chat"}:
        assert not model.expressions
        assert not row.draft_text and row.state == ("candidate" if mode == "chat" else "rejected")
    else:
        expression, = model.expressions
        assert GIST in expression
        assert RAW not in expression and DETAIL not in expression and "十盏" not in expression
        assert row.draft_text and "青桐街" in row.draft_text
    path = f"/v1/memory/gists/{gist.id}"
    if mode in {"mute", "forget"}:
        update = {"revision": 1, "action": mode, "position": 0}
        if mode == "forget":
            preview = (await logged_in.client.post(path + "/impact", json=update)).json()
            assert preview["shares"] == 1
            update["ticket"] = preview["ticket"]
        response = await logged_in.client.post(path, json=update)
        assert response.status_code == 200, response.text
        stopped, = await _candidates()
        assert not stopped.draft_text and stopped.state == "rejected"
    if mode == "revoke":
        await _consent(logged_in, "proactive_contact", granted=False)
    if mode in {"timeout", "failure"}:
        transport.result = mode
    before = len(transport.sent)
    await worker.handle_proactive_dispatch({})
    await worker.handle_proactive_dispatch({})
    final, = await _candidates()
    assert len(transport.sent) - before == int(mode in {"share", "timeout", "failure"})
    assert bool(final.sent_at) == (mode == "share")
    refs: list[str] = []
    async with session_scope() as db:
        text = await share_context(
            db, window=await db.get_one(Window, window), subject_id=logged_in.subject_id,
            text="聊聊青桐街", dependencies=refs,
        )
    if mode in {"mute", "forget", "revoke", "keep"}:
        assert not refs and not text
        return
    expected = [f"gist:{gist.batch_id}:1"]
    assert refs == expected
    assert {"share": "已确认发出", "chat": "刚在模拟活动", "timeout": "结果未知", "failure": "未送达"}[mode] in text
    if mode == "share":
        assert "是否阅读、理解或认可仍未知" in text
        visible = select(Message).where(
            Message.window_id == window, Message.text == row.draft_text, context_sources_available(Message),
        )
        async with session_scope() as db:
            assert (await db.scalars(visible)).one().context_sources == expected
        assert (await logged_in.client.post(path, json={"revision": 1, "action": "mute"})).status_code == 200
        async with session_scope() as db:
            assert not await db.scalar(visible)
