"""Multiround QQ/OneBot rehearsal, with real HTTP/SQL/worker and fake protocol/model peers."""
from __future__ import annotations

import json
from dataclasses import replace

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import CommitmentRow, Message, Operation, Turn, Window
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration import test_onebot_loop as ob
from tests.integration import test_qqbot_loop as qq
from tests.integration.test_attention_reply_delivery import _set_group_reply_delivery
from tests.integration.test_commitments import _post_commitment

pytestmark = pytest.mark.w0_web

A = ob.GROUP
B = "88889"
SAME_NAME = "同名小禾"
B_ACCOUNT = "20003"
PRIVATE = "纸鸢箱里的蓝钥匙"
GROUP_NOTE = "青桐街的旧书局今天关门"
GROUP_OTHER_TOPIC = "今晚开黑四缺一"
OTHER_GROUP = "银砂公园周日有市集"


class GhostDraftLeaked(AssertionError):
    """A model received the draft of a response that was never delivered."""


@pytest.mark.parametrize(("outcome", "check_next_group_turn"), [
    ("sent", False),
    ("platform_rejected", False),
    ("source_recalled", False),
    pytest.param(
        "source_recalled", True,
        marks=pytest.mark.xfail(strict=True, raises=GhostDraftLeaked,
                                reason="e3c525d: blocked group draft leaks into next addressed turn"),
        id="do-not-reuse-never-delivered-draft",
    ),
])
async def test_multichannel_rehearsal(logged_in, monkeypatch, outcome, check_next_group_turn):
    class Peer(ob.FakeOneBot):
        fail_one_group = False

        async def handler(self, request):
            import httpx

            if request.url.path.endswith("/send_group_msg") and self.fail_one_group:
                self.fail_one_group = False
                body = json.loads(request.content)
                self.sent.append({"action": "failed_send_group_msg", "body": body})
                return httpx.Response(200, json={"status": "failed", "retcode": 100, "data": None})
            return await super().handler(request)

    env = logged_in
    peer = Peer()
    connector = ob._install(env, peer)
    await ob._bind(env)
    _, qq_peer = qq._install(env)
    await qq._bind(env)

    calls = []
    after_focus = False
    recalled = False

    async def model(config, *, profile, messages, **kwargs):
        nonlocal recalled
        system = messages[0].content
        prompt = "\n".join(m.content for m in messages)
        if "在 QQ 群里挑一条你想接的话" in system:
            entries = json.loads(messages[-1].content)["messages"]
            wanted = next((item for item in entries if item["text"] == GROUP_NOTE), None)
            reply = json.dumps({"action": "speak", "focus": wanted["i"]}) if wanted else '{"action":"pass"}'
            calls.append(("focus", prompt))
        elif "只输出一个 JSON 对象" in system:
            calls.append(("choice", prompt))
            reply = '{"respond":true,"reason":"可以接话","length":"normal"}'
        else:
            calls.append(("reply", prompt))
            reply = "听见了，回头接着聊。"
            if after_focus and outcome == "source_recalled" and not recalled:
                notice = await ob._post(env, ob._event_body(
                    post_type="notice", notice_type="group_recall", group_id=int(A),
                    message_id=8005, operator_id=int(ob.QQ_USER),
                ))
                assert notice.status_code == 200 and notice.json()["recalled"]
                recalled = True
                reply = "已撤回红色皮夹标记"
        yield ModelChunk(delta=reply), StreamOutcome()
        yield ModelChunk(done=True), StreamOutcome(text=reply)

    # The real ModelRouter and coordinator do ordinary replies. Replace only the
    # provider stream; worker must still pick, claim, gate and record the sends.
    monkeypatch.setattr(env.app.state.router, "stream", model)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", env.app.state.router)

    async def group(n, text, group_id, account=ob.QQ_USER):
        response = await ob._post(env, ob._event_body(
            message_type="group", message_id=n, group_id=int(group_id), user_id=int(account),
            sender={"nickname": SAME_NAME}, message=text, raw_message=text,
        ))
        assert response.status_code == 200, response.text
        return response.json()

    async def dm(n, text, account=ob.QQ_USER):
        response = await ob._post(env, ob._event_body(
            message_id=n, user_id=int(account), message=text, raw_message=text,
        ))
        assert response.status_code == 200, response.text
        return response.json()

    await group(8001, "预热甲组", A)
    await group(8002, "预热乙组", B)
    async with session_scope() as s:
        windows = {w.platform_reference.rsplit(":", 1)[-1]: w.id
                   for w in await s.scalars(select(Window).where(Window.channel == "onebot"))}
        for row in await s.scalars(select(Message).where(Message.role == "user")):
            row.attention_state, row.handled_as = "seen", "ignored"
    assert set(windows) == {A, B}
    await _set_group_reply_delivery(env, enabled=True)
    settings = replace(env.settings, onebot_focused_group_windows=frozenset(windows.values()),
                       onebot_focused_group_mode="on")
    monkeypatch.setattr(env.app.state, "settings", settings)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)

    async def local_connector(window):
        assert window.id in set(windows.values()) and window.trusted_instance_key
        return connector

    monkeypatch.setattr(worker, "_connector_for_window", local_connector)

    private = await dm(8003, "私下约好：明天去拿" + PRIVATE)
    assert private["delivered"]
    amended = await dm(8004, "刚才那件事改成后天，还是我们两个人知道。")
    assert amended["delivered"]
    assert any(PRIVATE in prompt for kind, prompt in calls if kind == "reply")
    async with session_scope() as s:
        private_window = await s.scalar(select(Window.id).where(
            Window.channel == "onebot", Window.visibility == "subject_private",
        ))
        # Conversational phrasing is not proof of a persisted promise by either person.
        assert not (await s.scalars(select(CommitmentRow))).all()
    commitment = await _post_commitment(env, text="到期只提醒约定本人", window_id=private_window)
    assert commitment.status_code == 201 or commitment.status_code == 200, commitment.text

    first = await group(8005, GROUP_NOTE, A)
    second = await group(8006, GROUP_OTHER_TOPIC, A, B_ACCOUNT)
    third = await group(8007, OTHER_GROUP, B, B_ACCOUNT)
    assert first["decision"] == second["decision"] == third["decision"] == "deferred_attention"
    count0 = len(peer.sent)
    focus_start = len(calls)
    after_focus = True
    peer.fail_one_group = outcome == "platform_rejected"
    await worker.handle_attention_tick({})
    await worker.handle_attention_tick({})
    outbound = peer.sent[count0:]
    if outcome == "source_recalled":
        assert recalled and not outbound
    else:
        assert len(outbound) == 1, outbound
        assert outbound[0]["action"] == ("send_group_msg" if outcome == "sent" else "failed_send_group_msg")
        assert str(outbound[0]["body"]["group_id"]) == A
    foci = [text for kind, text in calls[focus_start:] if kind == "focus"]
    assert len(foci) == 2, foci
    assert any(GROUP_NOTE in p and GROUP_OTHER_TOPIC in p and OTHER_GROUP not in p for p in foci)
    assert any(OTHER_GROUP in p and GROUP_NOTE not in p for p in foci)
    assert PRIVATE not in "".join(p for _, p in calls[focus_start:])
    assert (await group(8005, GROUP_NOTE, A))["duplicate"]  # gateway retry
    assert len(peer.sent) == count0 + len(outbound)
    async with session_scope() as s:
        first_a = await s.scalar(select(Message).where(Message.text == GROUP_NOTE))
        second_a = await s.scalar(select(Message).where(Message.text == GROUP_OTHER_TOPIC))
        assert first_a.sender_subject_id == env.subject_id
        assert first_a.sender_subject_id != second_a.sender_subject_id
        actor_turn = await s.scalar(select(Turn).where(Turn.client_turn_id.like("focus_%")))
        assert actor_turn is not None and actor_turn.window_id == windows[A]
        if outcome == "sent":
            assert first_a.handled_as == "replied" and second_a.handled_as != "replied"
            assert await s.scalar(select(Operation.id).where(Operation.subject_id == first_a.sender_subject_id))
        else:
            assert first_a.handled_as != "replied"
        assert (first_a.retracted_at is not None) == (outcome == "source_recalled")
    after_focus = False

    qq_start = len(calls)
    if check_next_group_turn:
        # Probe whether a blocked draft nevertheless survives as a normal group
        # message and reappears in a new, independently addressed turn.
        await group(8010, "[CQ:at,qq=10001] 能说个新话题吗？", A)
        assert len(calls) > qq_start
        if "已撤回红色皮夹标记" in "".join(p for _, p in calls[qq_start:]):
            raise GhostDraftLeaked("never-delivered OneBot draft entered a later group model prompt")
        qq_start = len(calls)
    qa = await qq._post(env, qq._c2c_event("官方私聊问候", msg_id="qa-c2c"))
    qb = await qq._post(env, qq._group_event("<@!bot-openid> 问群里的事", msg_id="qa-group"))
    assert qa.json()["delivered"] and qb.json()["delivered"]
    unaddressed = json.loads(qq._group_event("普通群聊并未@这个机器人", msg_id="qa-plain"))
    unaddressed["t"] = "GROUP_MESSAGE_CREATE"
    qc = await qq._post(env, json.dumps(unaddressed).encode())
    assert not qc.json()["accepted"]
    assert [entry["path"] for entry in qq_peer.sends] == [
        f"/v2/users/{qq.OPENID}/messages", f"/v2/groups/{qq.GROUP_OPENID}/messages",
    ]
    assert all(secret not in prompt for _, prompt in calls[qq_start:]
               for secret in (GROUP_NOTE, PRIVATE, OTHER_GROUP))
    async with session_scope() as s:
        official = {row.visibility: row for row in await s.scalars(
            select(Window).where(Window.channel == "qqbot")
        )}
        assert official["subject_private"].id != private_window
        assert official["subject_private"].subject_id == env.subject_id
        assert official["group_scope"].id not in set(windows.values())
