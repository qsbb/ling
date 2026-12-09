"""OneBot-to-provider proof: only actual long reads are compacted, and originals reopen."""

from __future__ import annotations

import asyncio
import json
from collections import OrderedDict
from functools import partial
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import Message, MessageAttachment, PromptSnapshot, WindowContext, utcnow
from ling.kernel import qq_forward_continuity
from ling.kernel.context import estimate_tokens
from ling.models import openai_compatible
from tests.integration.test_onebot_loop import (
    FakeOneBot,
    _bind,
    _event_body,
    _grant_inbound,
    _install,
    _post,
)
from tests.integration.test_tools_turn_wiring import _bind_model, _model_response
from tests.integration.test_tools_turn_wiring import endpoint as endpoint  # noqa: F401

pytestmark = pytest.mark.w0_web
_GIST = "这份转发讨论周末线下集合。"
_EVIDENCE = "确认会合时间：周六九点"


class _LongCard(FakeOneBot):
    async def handler(self, request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/get_forward_msg"):
            return await super().handler(request)
        body = json.loads(request.content)
        assert body["id"] == "digest-fixture-source"
        self.sent.append({"action": "get_forward_msg", "body": body})
        messages = [
            {"sender": {"nickname": "来源甲"}, "message": [{"type": "text", "data": {
                "text": f"source-line-{i:02d} 这一段是群聊中的具体安排，未经额外核实。"
                + (_EVIDENCE if i == 60 else ""),
            }}]}
            for i in range(1, 96)
        ]
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"messages": messages}})


@pytest.mark.parametrize("scenario", ["grounded", "ungrounded", "retracted_while_summarizing", "revoked_while_summarizing"])
async def test_actual_read_digest_and_original_reopen(logged_in, monkeypatch, endpoint, scenario, record_property):
    grounded = scenario != "ungrounded"
    withdrawn = scenario.endswith("_while_summarizing")
    source = _LongCard()
    _install(logged_in, source)
    await _bind(logged_in)
    await _grant_inbound(logged_in)
    await _bind_model(logged_in, enabled=False, native_tools=False)
    monkeypatch.setattr(qq_forward_continuity, "_staged", OrderedDict())
    dialogue: list[str] = []
    digests: list[dict] = []
    summarize = asyncio.Event()
    summarizer_started = asyncio.Event()

    async def model(request: httpx.Request) -> httpx.Response:
        obj = json.loads(request.content)
        body = "\n".join(m["content"] for m in obj["messages"])
        if "阅读摘要任务（不是对话回复）" in body:
            digests.append(obj)
            assert _EVIDENCE in body and "source-line-95" in body
            assert not obj.get("tools")
            summarizer_started.set()
            await summarize.wait()
            return _model_response({"content": json.dumps({
                "gist": _GIST,
                "key_points": [{"point": "约在周六九点见面。", "evidence": (
                    _EVIDENCE if grounded else "不存在于任何节点的凭据"
                )}],
            }, ensure_ascii=False)}, "stop")
        dialogue.append(body)
        return _model_response({"content": "知道了。"}, "stop")

    client = partial(httpx.AsyncClient, transport=httpx.MockTransport(model))
    monkeypatch.setattr(openai_compatible, "httpx", SimpleNamespace(**(vars(httpx) | {"AsyncClient": client})))

    async def send(mid, segments):
        response = await _post(logged_in, _event_body(message_id=mid, message=segments, raw_message=""))
        assert response.is_success and response.json()["delivered"], response.text

    async def settle():
        pending = tuple(getattr(qq_forward_continuity, "_pending", ()))
        if pending:
            await asyncio.wait_for(asyncio.gather(*pending), 5)

    def quote(words):
        return [
            {"type": "reply", "data": {"id": "32901"}},
            {"type": "text", "data": {"text": words}},
        ]

    await send(32901, [{"type": "forward", "data": {"id": "digest-fixture-source"}}])
    await settle()
    assert "source-line-20" in dialogue[-1] and "source-line-95" not in dialogue[-1]
    assert not digests

    try:
        # The opening turn must deliver its original while the summary provider is
        # deliberately blocked. The DB note exists, but has no summary yet.
        await asyncio.wait_for(send(32902, quote("打开这份聊天记录")), 10)
        opened = dialogue[-1]
        assert "source-line-95" in opened
        async with session_scope() as db:
            waiting = await db.scalar(select(WindowContext).where(WindowContext.read_observations.is_not(None)))
            assert waiting and len(waiting.read_observations) == 1 and waiting.read_observations[0]["digest"] is None
        if withdrawn:
            await asyncio.wait_for(summarizer_started.wait(), 5)
            if scenario == "revoked_while_summarizing":
                await _grant_inbound(logged_in, granted=False)
            else:
                async with session_scope() as db:
                    att = await db.scalar(select(MessageAttachment).where(MessageAttachment.kind == "forward"))
                    assert att is not None
                    msg = await db.get_one(Message, att.message_id)
                    msg.retracted_at = utcnow()
    finally:
        summarize.set()
        await settle()
    assert len(digests) == 1

    async with session_scope() as db:
        att = await db.scalar(select(MessageAttachment).where(MessageAttachment.kind == "forward"))
        assert att is not None
        ctx = await db.scalar(select(WindowContext).where(WindowContext.window_id == att.window_id))
        assert ctx and len(ctx.read_observations) == 1
        note = ctx.read_observations[0]
        assert (note["message_id"], note["attachment_id"], note["platform_id"]) == (att.message_id, att.id, "32901")
        assert note["coverage"]["offset"] == 0 and note["coverage"]["length"] > 2600
        assert "source-line-95" not in json.dumps(note) and "body" not in note
        assert (_GIST in (note.get("digest") or "")) is (grounded and not withdrawn)
        source_message_id, window_id = att.message_id, att.window_id
    if grounded:
        # A worker/process with no raw staging still gets the correct digest from PG.
        qq_forward_continuity._staged.clear()

    await send(32903, [{"type": "text", "data": {"text": "大概聊了什么"}}])
    followup = dialogue[-1]
    async with session_scope() as db:
        snapshots = (await db.scalars(select(PromptSnapshot).where(PromptSnapshot.window_id == window_id))).all()
        payload = json.dumps([snap.payload for snap in snapshots], ensure_ascii=False)
        assert snapshots and "source-line-95" not in payload
    if withdrawn:
        assert _GIST not in followup and "source-line-95" not in followup
        return
    if not grounded:
        assert _GIST not in followup and "source-line-95" in followup
        record_property("followup_without_digest_estimated_tokens", estimate_tokens(followup))
        return
    assert _GIST in followup and "约在周六九点见面。" in followup
    assert "source-line-95" not in followup and "source-line-01" not in followup
    opened_tokens, followup_tokens = estimate_tokens(opened), estimate_tokens(followup)
    record_property("open_estimated_tokens", opened_tokens)
    record_property("followup_estimated_tokens", followup_tokens)
    assert followup_tokens < opened_tokens * 0.7

    await send(32904, quote("重新打开，核对原文第九十五条"))
    assert "source-line-95" in dialogue[-1]
    await settle()
    assert len(digests) == 1
    assert len([r for r in source.sent if r["action"] == "get_forward_msg"]) == 3

    async with session_scope() as db:
        entry = await db.scalar(select(WindowContext).where(WindowContext.window_id == window_id))
        assert entry is not None and len(entry.read_observations) == 1
        msg = await db.get_one(Message, source_message_id)
        msg.retracted_at = utcnow()
    await send(32905, [{"type": "text", "data": {"text": "刚才那一份大概说什么"}}])
    assert _GIST not in dialogue[-1] and "source-line-95" not in dialogue[-1]
