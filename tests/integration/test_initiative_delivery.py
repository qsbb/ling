"""Conversation-level regressions. Observe private platform writes and the next actual context."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from ling import worker
from ling.capabilities.onebot_ipc_effects import Source
from ling.domains.conversation.service import ConversationService
from ling.infra.db import session_scope
from ling.infra.models import (
    DeliveryReceiptRow,
    IdempotencyKey,
    Message,
    Operation,
    ProactiveDraftBinding,
    ProactiveOpportunity,
    Window,
)
from ling.infra.proactive_quota import ProactiveQuotaReservation
from ling.kernel import bridge
from ling.kernel import onebot_ipc_actions as ipc
from ling.kernel.proactive import dispatch
from ling.ports.channel import OutboundMessage
from tests.integration.test_action_tests import URL, run
from tests.integration.test_independent_activity import _Platform
from tests.integration.test_independent_onebot import _consent
from tests.integration.test_memory_gist_retrieval import render
from tests.integration.test_message_recall import SELF_ID, _bind, _install, _message_body, _post
from tests.integration.test_proactive_dispatch_policy import _publish_dialogue
from tests.integration.test_tools_turn_wiring import _bind_model
from tests.integration.test_tools_turn_wiring import endpoint as endpoint

pytestmark = pytest.mark.w0_web
FIRST, SECOND = "醒了没呀？", "今天记得吃饭呀。"
BODY = FIRST + "\n" + SECOND
REPORT = "发过去啦，等着看对方醒没醒。"


class Peer(_Platform):
    async def handler(self, request):
        if request.url.path == "/get_login_info":
            data = {"user_id": SELF_ID}
        elif request.url.path == "/get_version_info":
            data = {
                "app_name": "NapCat.Onebot",
                "protocol_version": "v11",
                "app_version": "4.18.28",
            }
        else:
            return await super().handler(request)
        return httpx.Response(200, json={"retcode": 0, "status": "ok", "data": data})


async def prepare(env, monkeypatch, endpoint):
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    monkeypatch.setattr(bridge, "_part_interval_base", lambda: 0)
    peer = Peer()
    connector = _install(env, peer)
    env.app.state.connector_runtime._publish("onebot", "default", {"onebot_connector": connector})
    await _bind(env)
    await _consent(env, "proactive_contact")
    await _bind_model(env, enabled=True)
    await _publish_dialogue(
        env,
        {
            "direct_inbound_debug": True,
            "quiet_start_minute": 0,
            "quiet_end_minute": 0,
            "proactive_daily_limit": 5,
        },
    )
    endpoint.script = [({"content": "还好。"}, "stop")]
    result = await _post(env, _message_body(message_id=3101, text="早上好。"))
    assert result.json()["delivered"]
    async with session_scope() as db:
        wid = (await db.scalars(select(Window.id).where(Window.channel == "onebot"))).one()
    choices = (await env.client.get(URL)).json()["items"][0]["choices"]
    target = next(t["id"] for t in choices if t["platform"] == "QQ" and wid[-8:] in t["label"])
    peer.sent.clear()
    endpoint.requests.clear()
    return peer, wid, target


async def check_ipc(env, wid):
    async with session_scope() as db:
        window = await db.get_one(Window, wid)
        oid = (
            await db.scalars(
                select(ProactiveOpportunity.id).where(
                    ProactiveOpportunity.reason_code == "action_test",
                )
            )
        ).one()
        origin = Source(window.actor_id, window.subject_id, "proactive", oid, 2)
        msg = OutboundMessage("test", window.platform_reference, SECOND)
        await ipc._proactive(db, env.settings, origin, window, msg, 0)
        for part, text in ((1, FIRST), (2, FIRST), (2, BODY), (3, SECOND)):
            with pytest.raises(ipc.Rejected):
                await ipc._proactive(
                    db, env.settings, replace(origin, part=part), window, replace(msg, text=text), 0
                )


@pytest.mark.parametrize(
    "mode",
    ["tool", "normal", "refused", "timeout", "revoked", "interrupted", "repair", "partial_repair"],
)
async def test_contact_only_projects_accepted_parts(logged_in, monkeypatch, endpoint, mode):
    env = logged_in
    peer, wid, target = await prepare(env, monkeypatch, endpoint)
    if mode in {"repair", "partial_repair"}:
        append = dispatch._append_conversation_message

        async def broken(*args, **kwargs):
            if kwargs["text"] == (BODY if mode == "repair" else FIRST):
                raise RuntimeError("storage offline")
            await append(*args, **kwargs)

        monkeypatch.setattr(dispatch, "_append_conversation_message", broken)
    calls = []
    send = bridge.deliver_text

    async def observed(*args, **kwargs):
        calls.append(kwargs["turn_id"])
        return await send(*args, **kwargs)

    monkeypatch.setattr(bridge, "deliver_text", observed)
    waits = []

    async def wait(seconds):
        if waits or not any(m["action"] == "send_private_msg" for m in peer.sent):
            return
        waits.append(seconds)
        if mode == "normal":
            await check_ipc(env, wid)
        if mode == "timeout":
            peer.result = "timeout"
        elif mode in {"refused", "partial_repair"}:
            peer.result = "failure"
        elif mode == "revoked":
            await _consent(env, "proactive_contact", granted=False)
        elif mode == "interrupted":
            async with session_scope() as db:
                await ConversationService(db).add_message(wid, role="user", text="我已经醒了。")

    monkeypatch.setattr(bridge, "_sleep", wait)
    monkeypatch.setattr(bridge, "_part_interval_base", lambda: 0.1)
    if mode == "tool":
        call = {
            "index": 0,
            "id": "say",
            "type": "function",
            "function": {"name": "qq_send_msg", "arguments": json.dumps({"text": BODY})},
        }
        endpoint.script = [({"tool_calls": [call]}, "tool_calls"), ({"content": REPORT}, "stop")]
    else:
        endpoint.script = [({"content": BODY}, "stop")]

    result = await run(env, "contact", target=target)
    ok = mode in {"tool", "normal", "repair"}
    expected = "ok" if ok else "unknown" if mode == "timeout" else "failed"
    assert result["status"] == expected, result
    assert len(calls) == 1 and waits and waits[0] > 0, (result, peer.sent, len(endpoint.requests))
    assert len(endpoint.requests) == 1
    if mode == "tool":
        assert "qq_send_msg" in {t["function"]["name"] for t in endpoint.requests[0]["tools"]}
    assert REPORT not in str(peer.sent)
    writes = [m for m in peer.sent if m["action"] in {"send_private_msg", "send_msg"}]
    assert len(writes) == (1 if mode in {"revoked", "interrupted"} else 2)
    assert FIRST in str(writes[0]) and SECOND not in str(writes[0])
    if len(writes) == 2:
        assert SECOND in str(writes[1])
    assert ("2/2" if ok else "1/2") in result["summary"]
    if mode == "interrupted":
        assert "新来信" in result["summary"]
    if mode == "revoked":
        assert "关闭主动联系" in result["summary"] or "授权失效" in result["summary"]

    if mode in {"repair", "partial_repair"}:
        async with session_scope() as db:
            assert (
                await db.scalars(select(Message.text).where(Message.turn_id == calls[0]))
            ).one_or_none() == (FIRST if mode == "repair" else None)
            monkeypatch.setattr(dispatch, "_append_conversation_message", append)
            await dispatch._repair_transcripts(db, env.settings.actor_id)
            await dispatch._repair_transcripts(db, env.settings.actor_id)
    replay = (await env.client.get(URL + f"/results/{1:032x}")).json()
    if mode == "repair":
        assert "待补记" in result["summary"] and "待补记" not in replay["summary"]
    if mode not in {"revoked", "interrupted"}:
        assert (await run(env, "contact", target=target))["status"] == expected
    assert replay["status"] == expected and len(calls) == 1
    async with session_scope() as db:
        row = (
            await db.scalars(
                select(ProactiveOpportunity).where(
                    ProactiveOpportunity.reason_code == "action_test",
                )
            )
        ).one()
        binding = await db.get_one(ProactiveDraftBinding, row.id)
        assert calls == [binding.snapshot["turn_id"]]
        assert (await db.get_one(ProactiveQuotaReservation, row.id)).state == "sent"
        messages = list(await db.scalars(select(Message).where(Message.turn_id == calls[0])))
        assert len(messages) == 1 and messages[0].role == "actor"
        assert messages[0].delivery_confirmed_at and messages[0].text == (BODY if ok else FIRST)
        ops = list(
            await db.scalars(
                select(Operation)
                .where(
                    Operation.payload["opportunity_id"].as_string() == row.id,
                )
                .order_by(Operation.created_at)
            )
        )
        assert [op.payload["part_ordinal"] for op in ops] == list(range(1, len(writes) + 1))
        assert all(op.payload["reply_plan"] == "plan_" + calls[0] for op in ops)
        assert len(
            list(
                await db.scalars(
                    select(DeliveryReceiptRow).where(
                        DeliveryReceiptRow.operation_id.in_([op.id for op in ops]),
                    )
                )
            )
        ) >= len(writes)
    _, prompt = await render(env, wid, "你刚才说了什么？")
    assert FIRST in prompt and (SECOND in prompt) == ok and REPORT not in prompt

    if mode in {"normal", "tool"}:
        # Crash after receipt commit but before finishing the original request.
        # A mismatched part is not proof even if both platform receipts exist.
        async with session_scope() as db:
            stale = await db.get_one(ProactiveOpportunity, row.id)
            stale.state = "dispatching"
            record = await db.get_one(Operation, row.id)
            record.state = "running"
            claim = (
                await db.scalars(
                    select(IdempotencyKey).where(
                        IdempotencyKey.scope == dispatch.PROACTIVE_DISPATCH_SCOPE,
                        IdempotencyKey.key == row.id,
                    )
                )
            ).one()
            claim.result_ref = "v1:in_progress"
            claim.created_at = datetime.now(UTC) - timedelta(days=1)
            if mode == "tool":
                mismatch = await db.get_one(Operation, ops[0].id)
                mismatch.payload = {**mismatch.payload, "text_digest": "stale"}
        async with session_scope() as db:
            for _ in range(2):
                await dispatch._recover_abandoned_claims(
                    db, actor_id=env.settings.actor_id, now=datetime.now(UTC)
                )
        recovered = (await env.client.get(URL + f"/results/{1:032x}")).json()
        assert recovered["status"] == ("ok" if mode == "normal" else "unknown")
    if mode == "timeout":
        from ling.domains.goals import delivery_reconcile

        peer.confirmed = [
            {
                "message_id": 91001,
                "sender": {"user_id": int(SELF_ID)},
                "message": writes[1]["body"]["message"],
                "time": int(datetime.now(UTC).timestamp()),
            }
        ]
        monkeypatch.setattr(delivery_reconcile, "RECONCILE_PAUSE_SECONDS", 0)
        async with session_scope() as db:
            op = await db.get_one(Operation, ops[-1].id)
            op.payload = {**op.payload, "reconcile_next_at": None}

        async def resolve(channel, ref, *, instance_key=None):
            assert channel == "onebot" and instance_key == ("onebot", "default")
            assert ref == op.payload["window_ref"]
            return env.app.state.onebot_connector

        monkeypatch.setattr(worker, "_group_reply_connector", resolve)
        await worker.handle_delivery_reconcile({})
        await worker.handle_delivery_reconcile({})
        late = (await env.client.get(URL + f"/results/{1:032x}")).json()
        assert late["status"] == "ok" and "2/2" in late["summary"], late
        async with session_scope() as db:
            assert (
                await db.scalars(select(Message.text).where(Message.turn_id == calls[0]))
            ).one() == BODY
    assert [m for m in peer.sent if m["action"] == "send_private_msg"] == writes


@pytest.mark.parametrize("operation,reply", [(False, REPORT), (True, "看见了吗？"), (True, "")])
async def test_inbound_current_speech_or_separate_operation(
    logged_in, monkeypatch, endpoint, operation, reply
):
    env = logged_in
    peer, wid, _ = await prepare(env, monkeypatch, endpoint)
    request = "试试发一条蓝灯再撤回" if operation else "早呀，今天有什么安排？"
    args = {"text": "蓝灯", "recall_after_send": True} if operation else {"text": BODY}
    call = {
        "index": 0,
        "id": "one",
        "type": "function",
        "function": {"name": "qq_send_msg", "arguments": json.dumps(args)},
    }
    endpoint.script = [
        ({"content": '{"action":"continue"}'}, "stop"),
        ({"tool_calls": [call]}, "tool_calls"),
        *(
            [({"content": json.dumps({"action": "send_recall", "quote": request})}, "stop")]
            if operation
            else []
        ),
        ({"content": reply}, "stop"),
    ]
    await _post(env, _message_body(message_id=3102, text=request))
    writes = [m for m in peer.sent if m["action"].startswith(("send", "delete"))]
    assert len(endpoint.requests) == (4 if operation else 2), (writes, len(endpoint.requests))
    if operation:
        assert "蓝灯" in str(writes[0])
        assert writes[1]["action"] == "delete_msg"
        assert len(writes) == (3 if reply else 2)
        if reply:
            assert reply in str(writes[-1])
    else:
        assert len(writes) == 2 and REPORT not in str(writes)
        assert FIRST in str(writes[0]) and SECOND in str(writes[1])
    async with session_scope() as db:
        inbound = (
            await db.scalars(
                select(Message).where(Message.window_id == wid, Message.text == request)
            )
        ).one()
        assert inbound.handled_as in {"replied", "ignored"}, inbound.handled_reason
        assert not (await db.scalars(select(ProactiveQuotaReservation))).all()


async def test_initiative_recall_uses_current_activity_and_visible_topic_only(
    logged_in, monkeypatch, endpoint
):
    from ling.contracts.v1 import Origin, Visibility
    from ling.domains.memory.service import MemoryService
    from ling.kernel.self_view import SelfFragment, SelfView, SelfViewBuilder

    env = logged_in
    _, wid, target = await prepare(env, monkeypatch, endpoint)
    async with session_scope() as db:
        await ConversationService(db).add_message(
            wid, role="user", text="那家山茶花书店搬去了江边的小巷"
        )
    queries = []
    original = MemoryService.recall

    async def observe(service, **kwargs):
        queries.append((kwargs["subject_id"], kwargs["query"]))
        return await original(service, **kwargs)

    async def state(builder):
        return SelfView(
            [
                SelfFragment(
                    "正在给白山茶换花盆",
                    "simulated_activity",
                    Origin.simulated,
                    Visibility.subject_private,
                ),
                SelfFragment(
                    "私下安排的标记", "agenda", Origin.simulated, Visibility.actor_private
                ),
            ]
        )

    monkeypatch.setattr(MemoryService, "recall", observe)
    monkeypatch.setattr(SelfViewBuilder, "build", state)
    endpoint.script = [({"content": "你上次说的书店，还开着吗？"}, "stop")]
    result = await run(env, "contact", target=target)
    assert result["status"] == "ok", result
    assert any(
        subject == env.subject_id and "换花盆" in q and "山茶花书店" in q for subject, q in queries
    )
    assert "私下安排的标记" not in str(queries)
    messages = endpoint.requests[0]["messages"]
    assert all("私下安排的标记" not in str(m) for m in messages)
    assert any("换花盆" in str(m) and m["role"] == "system" for m in messages)
    assert all("自己想现在" not in str(m) for m in messages if m["role"] == "user")


@pytest.mark.parametrize("extra", [{"independent": True}, {"recall_after_send": True}])
async def test_initiative_cannot_claim_an_independent_send(logged_in, monkeypatch, endpoint, extra):
    peer, _, target = await prepare(logged_in, monkeypatch, endpoint)
    call = {
        "index": 0,
        "id": "op",
        "type": "function",
        "function": {"name": "qq_send_msg", "arguments": json.dumps({"text": BODY, **extra})},
    }
    endpoint.script = [({"tool_calls": [call]}, "tool_calls"), ({"content": REPORT}, "stop")]
    result = await run(logged_in, "contact", target=target)
    assert result["status"] in {"failed", "blocked", "missed"}
    assert len(endpoint.requests) == 1
    assert not [m for m in peer.sent if m["action"].startswith(("send", "delete"))]


@pytest.mark.parametrize(
    "flag,incoming,answer,accepted",
    [
        ("independent", "早，外面下雨了。", {"action": "none", "quote": ""}, False),
        (
            "recall_after_send",
            "早，外面下雨了。",
            {"action": "send_recall", "quote": "试发再撤回"},
            False,
        ),
        ("recall_after_send", "另发蓝灯", {"action": "send", "quote": "另发蓝灯"}, False),
        ("independent", "另发蓝灯", {"action": "send", "quote": "另发蓝灯"}, True),
        ("independent", "早，外面下雨了。", {"action": "dialogue", "quote": "不在本轮的问题"}, False),
        ("recall_after_send", "另发蓝灯", {"action": "dialogue", "quote": ""}, False),
        ("independent", "另发蓝灯", '{"action":"none","action":"send","quote":"另发蓝灯"}', False),
        ("independent", "另发蓝灯", {"action": "send", "quote": "另发蓝灯", "deny": True}, False),
    ],
)
async def test_operation_needs_current_request(
    logged_in, monkeypatch, endpoint, flag, incoming, answer, accepted
):
    peer, wid, _ = await prepare(logged_in, monkeypatch, endpoint)
    call = {
        "index": 0,
        "id": "one",
        "type": "function",
        "function": {"name": "qq_send_msg", "arguments": json.dumps({"text": "蓝灯", flag: True})},
    }
    endpoint.script = [
        ({"content": '{"action":"continue"}'}, "stop"),
        ({"tool_calls": [call]}, "tool_calls"),
        ({"content": answer if isinstance(answer, str) else json.dumps(answer)}, "stop"),
        ({"content": "下一站是哪？"}, "stop"),
    ]
    await _post(logged_in, _message_body(message_id=3102, text=incoming))
    assert len(endpoint.requests) == (4 if accepted else 3)
    verify = endpoint.requests[2]
    assert not verify.get("tools")
    assert json.loads(verify["messages"][-1]["content"]) == {"来信": incoming, "拟发正文": "蓝灯"}
    assert "还好。" not in str(verify["messages"])
    writes = [m for m in peer.sent if m["action"].startswith(("send", "delete"))]
    if accepted:
        assert len(writes) == 2 and "蓝灯" in str(writes[0]) and "下一站" in str(writes[1])
    else:
        assert writes == []
        async with session_scope() as db:
            inbound = (
                await db.scalars(
                    select(Message).where(
                        Message.window_id == wid,
                        Message.role == "user",
                        Message.text == incoming,
                    )
                )
            ).one()
            assert not (
                await db.scalars(
                    select(Message.id).where(
                        Message.turn_id == inbound.turn_id,
                        Message.role == "actor",
                    )
                )
            ).all()
            assert inbound.handled_as == "ignored" and "独立消息" in inbound.handled_reason
            message_id = inbound.id
        response = await logged_in.client.get("/v1/logs/inbound", params={"message_id": message_id})
        (entry,) = response.json()["items"]
        current = entry["current"]
        assert current["status"] == "rule_skip" and current["reason"] == "operation_unconfirmed"
        assert "未能核实本轮独立消息请求" in current["reason_label"]


@pytest.mark.parametrize("flag", ["independent", "recall_after_send"])
@pytest.mark.parametrize("choice", ["answer", "silent", "withdrawn"])
async def test_unrequested_private_operation_does_not_swallow_an_independent_question(
    logged_in, monkeypatch, endpoint, flag, choice,
):
    from ling.kernel import channel_actions

    peer, wid, _ = await prepare(logged_in, monkeypatch, endpoint)
    if choice == "silent":
        await _publish_dialogue(logged_in, {
            "direct_inbound_debug": False, "private_may_stay_silent": True, "inbound_merge_enabled": False,
            "quiet_start_minute": 0, "quiet_end_minute": 0,
        })
    if choice == "withdrawn":
        current = channel_actions.current_operation_request
        checked = False

        async def revoke_between_checks(*args):
            nonlocal checked
            if checked:
                return None
            checked = True
            return await current(*args)

        monkeypatch.setattr(channel_actions, "current_operation_request", revoke_between_checks)
    question = "你觉得画夜里的河用什么颜色好？"
    incoming = "朋友说‘另发蓝灯再撤回’，我只是在引用他。" + question
    reply = "<<动作 {code} 沉默>>" if choice == "silent" else "想用一点靛青。"
    call = {
        "index": 0, "id": "one", "type": "function",
        "function": {"name": "qq_send_msg", "arguments": json.dumps({"text": "蓝灯", flag: True})},
    }
    endpoint.script = [
        ({"content": '{"action":"continue"}'}, "stop"),
        ({"tool_calls": [call]}, "tool_calls"),
        ({"content": json.dumps({"action": "dialogue", "quote": question})}, "stop"),
        ({"content": reply}, "stop"),
    ]
    event = _message_body(message_id=3102, text=incoming)
    await _post(logged_in, event)
    await _post(logged_in, event)
    writes = [m for m in peer.sent if m["action"].startswith(("send", "delete"))]
    if choice == "answer":
        assert len(writes) == 1 and reply in str(writes[0]) and "蓝灯" not in str(writes)
    else:
        assert not writes
    if choice == "withdrawn":
        assert len(endpoint.requests) == 3
        return
    verification, resumed = endpoint.requests[-2:]
    assert "dialogue" in verification["messages"][0]["content"] and not verification.get("tools")
    assert question in str(resumed["messages"])
    outcome = json.loads(resumed["messages"][-1]["content"])
    assert outcome["outcome"] == "rejected" and outcome["error"]["code"] == "operation_not_requested"
    async with session_scope() as db:
        inbound = (await db.scalars(select(Message).filter_by(window_id=wid, text=incoming))).one()
        assert inbound.handled_as == ("replied" if choice == "answer" else "ignored")
        sent = (await db.scalars(select(Message.text).filter_by(turn_id=inbound.turn_id, role="actor"))).all()
        assert sent == ([reply] if choice == "answer" else [])
