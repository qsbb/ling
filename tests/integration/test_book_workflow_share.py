"""Sharing a verified public link has its own choice, audience and delivery receipt."""

from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from ling import worker
from ling.capabilities import chunking
from ling.domains.conversation.service import ConversationService
from ling.domains.goals import delivery_reconcile
from ling.domains.intent.service import IntentService
from ling.domains.knowledge.service import KnowledgeService
from ling.infra.db import session_scope
from ling.infra.models import (
    ActivityRow,
    DeliveryReceiptRow,
    IntentRow,
    Message,
    Operation,
    ProactiveOpportunity,
    Window,
    WorkAttempt,
    utcnow,
)
from ling.kernel import im_share
from ling.kernel.independent_activity import STEP
from ling.kernel.work import calls
from tests.integration.book_catalogue import HOST
from tests.integration.book_catalogue import catalogue as catalogue
from tests.integration.book_shelf import ACCOUNT, LIST, OPERATION, Shelf, request_save
from tests.integration.test_independent_activity import _base, _Platform
from tests.integration.test_independent_onebot import _consent, _qq
from tests.integration.test_onebot_loop import CFG, GROUP, QQ_USER
from tests.integration.test_proactive_dispatch_policy import _publish_dialogue
from tests.integration.test_tool_activity import _window
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.integration.test_work import Model, command

pytestmark = pytest.mark.w0_web


async def consider(env, monkeypatch, target, book, *, choice, verified):
    actor = env.settings.actor_id
    async with session_scope() as db:
        entry = await KnowledgeService(db).add(
            topic=book["title"], claim="图书编号 " + book["book_id"], source_url=book["url"],
            source_kind="verified_source" if verified else "external_observation", visibility="public",
        )
        item = await IntentService(db, actor_id=actor).propose(
            kind="act", goal="了解《" + book["title"] + "》", subject_id=env.subject_id,
            window_id=target, source_kind="event", source_ref="catalogue:" + entry.item_id,
        )
    model = Model(
        {"action": "search", "query": book["title"]},
        {"action": "share_link", "knowledge_id": entry.item_id} if choice else {"action": "stop"},
    )
    with monkeypatch.context() as patch:
        patch.setattr(worker, "refresh_memory_router_if_stale", AsyncMock())
        patch.setattr(worker, "_MEMORY_ROUTER", model)
        await worker.handle_intent_tick({})
        for _ in range(2):
            assert await worker.drain_outbox(only_topic=STEP, limit=1) == 1
    first, second = model.inputs
    assert "share_link" not in first["工具"]
    assert second["上一步真实结果"]["items"][0]["id"] == entry.item_id
    assert ("share_link" in second["工具"]) is verified
    assert all(s not in str(model.inputs) for s in (ACCOUNT, LIST, OPERATION))
    async with session_scope() as db:
        activity = await db.scalar(select(ActivityRow).where(ActivityRow.intent_id == item.intent_id))
        assert activity.checkpoint["step"] >= 1
        return activity, entry.item_id


async def link_history(target, url):
    async with session_scope() as db:
        opportunities = (await db.scalars(
            select(ProactiveOpportunity).where(ProactiveOpportunity.kind == "public_link")
        )).all()
        ids = [o.delivery_operation_id for o in opportunities if o.delivery_operation_id]
        confirmed = (await db.scalars(select(DeliveryReceiptRow).where(
            DeliveryReceiptRow.operation_id.in_(ids),
            DeliveryReceiptRow.state.in_(("sent", "delivered")),
        ))).all()
        transcripts = (await db.scalars(select(Message).where(
            Message.window_id == target, Message.role == "actor", Message.text == url,
        ))).all()
        return opportunities, confirmed, transcripts


async def select_book(env, endpoint, catalogue, monkeypatch, mode):
    monkeypatch.setattr(chunking, "PART_DELAY_SECONDS", 0)
    platform, target = await _base(env, monkeypatch)
    start = len(platform.sent)
    shelf = Shelf(catalogue)
    order = await request_save(env, endpoint, shelf)
    await command(env, order.work, "approve_tool", target=order.call)
    assert await calls.dispatch(env.settings)
    book = order.book
    url = book["url"]
    assert book == catalogue.find(HOST, book["title"])
    async with session_scope() as db:
        assert (await db.get(WorkAttempt, order.call)).state == "succeeded"
        assert not await db.scalar(select(IntentRow.id).where(IntentRow.kind == "reach_out"))
    assert len(shelf.writes) == 1 and len(platform.sent) == start
    await _publish_dialogue(env, {"proactive_daily_limit": 5})
    selected = mode not in {"keep", "unverified"}
    activity, kid = await consider(
        env, monkeypatch, target, book, choice=selected, verified=mode != "unverified",
    )
    assert bool(activity.checkpoint.get("share_intent_id")) is selected
    return platform, start, target, shelf, url, activity, kid


@pytest.mark.parametrize("mode", [
    "keep", "unverified", "revoked", "regranted", "after_handoff", "account", "sent",
])
async def test_collection_does_not_grant_sharing(logged_in, endpoint, catalogue, monkeypatch, mode):
    env = logged_in
    platform, start, target, shelf, url, activity, kid = await select_book(
        env, endpoint, catalogue, monkeypatch, mode,
    )
    if mode == "sent":
        other = await _window(env)
        async with session_scope() as db:
            intent = await db.get(IntentRow, activity.checkpoint["share_intent_id"])
            assert intent.source_ref == f"share_act:{activity.id}:{kid}"
            result, _ = await im_share.choose(
                db, actor=env.settings.actor_id, target=await db.get(Window, other), ref=intent.source_ref,
                key="same-source-different-window", may_send=True, origin="model_inference",
            )
            assert result == "draft"
    if mode == "account":
        async with session_scope() as db:
            (await db.get(Window, target)).platform_account_ref = "another-account"
    if mode in {"revoked", "regranted"}:
        await _consent(env, "proactive_contact", granted=False)
        if mode == "regranted":
            await _consent(env, "proactive_contact")
    if mode == "after_handoff":
        await worker.handle_intent_tick({})
        pending, = (await link_history(target, url))[0]
        assert pending.target_window_id == target and pending.draft_text == url
        await _consent(env, "proactive_contact", granted=False)
    await worker.handle_activity_intent_step({"activity_id": activity.id, "step": 1})
    for _ in range(2):
        await worker.handle_intent_tick({})
        await worker.handle_proactive_draft({})
        await worker.handle_proactive_dispatch({})
    sends = [c for c in platform.sent[start:] if c["action"] == "send_private_msg"]
    rows, receipts, history = await link_history(target, url)
    if mode != "sent":
        assert not sends and not receipts and not history
        assert not any(o.sent_at or o.delivery_operation_id for o in rows)
        return
    request, = sends
    assert str(request["body"]["user_id"]) == QQ_USER
    assert request["body"]["message"] == [{"type": "text", "data": {"text": url}}]
    opportunity, = rows
    assert opportunity.target_window_id == target and opportunity.draft_text == url
    assert opportunity.state == "sent" and opportunity.sent_at
    assert len(receipts) == len(history) == 1
    assert receipts[0].operation_id == opportunity.delivery_operation_id
    assert platform.sent[start:] == [request] and len(shelf.writes) == 1


@pytest.mark.parametrize("late", [False, True])
async def test_owner_selected_group_link_stays_bound_to_that_group(logged_in, monkeypatch, catalogue, late):
    if late:
        original = _Platform.handler

        async def group_timeout(self, request):
            if request.url.path == "/get_group_msg_history":
                self.receipt_requested += 1
                return httpx.Response(200, json={
                    "status": "ok", "retcode": 0, "data": {"messages": self.confirmed},
                })
            response = await original(self, request)
            if request.url.path == "/send_group_msg":
                raise httpx.ReadTimeout("synthetic group timeout", request=request)
            return response

        monkeypatch.setattr(_Platform, "handler", group_timeout)
    env = logged_in
    monkeypatch.setattr(chunking, "PART_DELAY_SECONDS", 0)
    platform, private = await _base(env, monkeypatch)
    group = await _qq(env, 682002, "一起读书吧", group=True)
    await _consent(env, "proactive_contact", granted=False)
    source = await _window(env)
    book = catalogue.find(HOST, "湖边的风筝")
    url = book["url"]
    async with session_scope() as db:
        target = (await db.get(Message, group["message_id"])).window_id
        message = await ConversationService(db, actor_id=env.settings.actor_id).add_message(
            source, role="user", text="不发我的批注 " + url, sender_subject_id=env.subject_id,
        )
        await KnowledgeService(db).add(topic=book["title"], claim=book["book_id"], source_url=url, visibility="public")
    choice = {
        "source_window_id": source, "source_message_id": message.message_id,
        "format": "public_link", "public_url": url, "client_message_id": "one-group",
    }
    start = len(platform.sent)
    path = f"/v1/sessions/{target}/share"
    queued = await env.client.post(path, json=choice)
    assert queued.status_code == 200 and queued.json()["state"] == "queued", queued.text
    assert (await env.client.post(f"/v1/sessions/{private}/share", json=choice)).status_code == 409
    for _ in range(2):
        assert (await env.client.post(path, json=choice)).json() == queued.json()
        await worker.handle_intent_tick({})
        await worker.handle_proactive_dispatch({})
    sent, = platform.sent[start:]
    assert sent["action"] == "send_group_msg" and str(sent["body"]["group_id"]) == GROUP
    assert sent["body"]["message"] == [{"type": "text", "data": {"text": url}}]
    rows, receipts, history = await link_history(target, url)
    if late:
        assert len(rows) == 1 and rows[0].state == "uncertain" and not receipts and not history
        await confirm_late(platform, sent, monkeypatch)
        rows, receipts, history = await link_history(target, url)
    assert len(rows) == len(receipts) == len(history) == 1
    assert platform.sent[start:] == [sent]


@pytest.mark.parametrize("mode", ["late", "moved", "legacy", "content"])
async def test_late_receipt_projects_only_the_original_account_and_link(
    logged_in, endpoint, catalogue, monkeypatch, mode,
):
    env = logged_in
    platform, start, target, shelf, url, *_ = await select_book(env, endpoint, catalogue, monkeypatch, mode)
    platform.result = "timeout"
    await worker.handle_intent_tick({})
    await worker.handle_proactive_draft({})
    await worker.handle_proactive_dispatch({})
    await worker.handle_proactive_dispatch({})
    request, = platform.sent[start:]
    assert request["action"] == "send_private_msg" and str(request["body"]["user_id"]) == QQ_USER
    assert request["body"]["message"] == [{"type": "text", "data": {"text": url}}]
    rows, receipts, history = await link_history(target, url)
    opportunity, = rows
    assert opportunity.state == "uncertain" and opportunity.sent_at is None
    assert not receipts and not history
    async with session_scope() as db:
        operation = await db.get(Operation, opportunity.delivery_operation_id)
        assert operation.state == "uncertain"
        if mode == "moved":
            (await db.get(Window, target)).platform_account_ref = "another-account"
        elif mode == "legacy":
            # A historical operation cannot establish which platform account chose the link.
            operation.payload = {k: v for k, v in operation.payload.items() if k != "link_binding"}
        elif mode == "content":
            (await db.get(ProactiveOpportunity, opportunity.id)).draft_text = url + "-different"
    await confirm_late(platform, request, monkeypatch)
    rows, receipts, history = await link_history(target, url)
    final, = rows
    assert final.id == opportunity.id and final.state == "sent" and final.sent_at
    assert len(receipts) == 1 and len(history) == int(mode == "late")
    assert receipts[0].operation_id == opportunity.delivery_operation_id
    assert receipts[0].platform_message_id == "810012"
    if mode == "content":
        assert not (await link_history(target, url + "-different"))[2]
    assert platform.sent[start:] == [request] and len(shelf.writes) == 1


async def confirm_late(platform, request, monkeypatch):
    platform.confirmed = [{
        "message_id": 810012, "sender": {"user_id": int(CFG.self_id)},
        "message": request["body"]["message"], "time": int(utcnow().timestamp()),
    }]
    monkeypatch.setattr(delivery_reconcile, "RECONCILE_PAUSE_SECONDS", 0)
    await worker.handle_delivery_reconcile({})
    await worker.handle_delivery_reconcile({})
    await worker.handle_proactive_dispatch({})
    assert platform.receipt_requested == 1
