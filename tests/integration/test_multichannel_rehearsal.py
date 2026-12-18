"""Multiround QQ/OneBot rehearsal, with real HTTP/SQL/worker and fake protocol/model peers."""
from __future__ import annotations

import json
from dataclasses import replace

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import CommitmentRow, DeliveryReceiptRow, Message, Operation, Turn, Window
from ling.infra.onebot_identity import account_digest
from ling.models.router import StreamOutcome
from ling.ports.channel import delivery_text_digest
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
GROUP_REPLY = "本轮群回复红色皮夹标记"
NEVER_SENT_PART = "第二段黄色羊皮标记"


class GhostDraftLeaked(AssertionError):
    """A model received the draft of a response that was never delivered."""


@pytest.mark.parametrize(("outcome", "check_next_group_turn"), [
    ("sent", True),
    ("platform_rejected", False),
    pytest.param(
        "platform_rejected", True,
        id="do-not-reuse-platform-rejected-draft",
    ),
    ("source_recalled", False),
    pytest.param(
        "after_acceptance", True,
        id="retain-only-acknowledged-first-part",
    ),
    pytest.param(
        "source_recalled", True,
        id="do-not-reuse-never-delivered-draft",
    ),
])
async def test_multichannel_rehearsal(logged_in, monkeypatch, outcome, check_next_group_turn):
    class Peer(ob.FakeOneBot):
        fail_one_group = False
        recall_after_first = False
        focused_dispatch = False
        public_before_receipt = None

        async def handler(self, request):
            import httpx

            if request.url.path.endswith("/send_group_msg") and self.focused_dispatch:
                # Use a second transaction; inspect visibility while the
                # platform send is in flight and before returning an ack.
                self.focused_dispatch = False
                async with session_scope() as s:
                    self.public_before_receipt = bool(await s.scalar(select(Message.id).where(
                        Message.role == "actor", Message.text.contains(GROUP_REPLY),
                    )))
            if request.url.path.endswith("/send_group_msg") and self.fail_one_group:
                self.fail_one_group = False
                body = json.loads(request.content)
                self.sent.append({"action": "failed_send_group_msg", "body": body})
                return httpx.Response(200, json={"status": "failed", "retcode": 100, "data": None})
            response = await super().handler(request)
            if request.url.path.endswith("/send_group_msg") and self.recall_after_first:
                self.recall_after_first = False
                await withdraw()
            return response

    env = logged_in
    peer = Peer()
    connector = ob._install(env, peer)
    # The webhook uses the default managed instance, distinct from its
    # connector namespace. The worker normally receives this key at startup.
    monkeypatch.setattr(connector, "_ling_instance_key", ("onebot", "default"), raising=False)
    await ob._bind(env)
    _, qq_peer = qq._install(env)
    await qq._bind(env)

    calls = []
    after_focus = False
    recalled = False

    async def withdraw():
        nonlocal recalled
        notice = await ob._post(env, ob._event_body(
            post_type="notice", notice_type="group_recall", group_id=int(A),
            message_id=8005, operator_id=int(ob.QQ_USER),
        ))
        assert notice.status_code == 200 and notice.json()["recalled"]
        recalled = True

    async def model(config, *, profile, messages, **kwargs):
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
            if after_focus:
                reply = GROUP_REPLY
            if after_focus and outcome == "source_recalled" and not recalled:
                await withdraw()
            if after_focus and outcome == "after_acceptance":
                reply += "\n\n" + NEVER_SENT_PART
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
        assert window.id in set(windows.values()) and window.trusted_instance_key == connector._ling_instance_key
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
    peer.focused_dispatch = True
    peer.fail_one_group = outcome == "platform_rejected"
    peer.recall_after_first = outcome == "after_acceptance"
    await worker.handle_attention_tick({})
    await worker.handle_attention_tick({})
    outbound = peer.sent[count0:]
    if outcome == "source_recalled":
        assert recalled and not outbound and peer.public_before_receipt is None
    else:
        assert len(outbound) == 1, outbound
        assert peer.public_before_receipt is False
        assert outbound[0]["action"] == (
            "failed_send_group_msg" if outcome == "platform_rejected" else "send_group_msg"
        )
        if outcome == "after_acceptance":
            assert recalled and NEVER_SENT_PART not in str(outbound[0]["body"])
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
        else:
            assert first_a.handled_as != "replied"
        retained = await s.scalar(select(Message).where(Message.turn_id == actor_turn.id, Message.role == "actor"))
        if outcome in {"sent", "after_acceptance"}:
            assert retained and retained.text.strip() == GROUP_REPLY and retained.delivery_confirmed_at
            operation, receipt = (await s.execute(select(Operation, DeliveryReceiptRow).join(
                DeliveryReceiptRow, DeliveryReceiptRow.operation_id == Operation.id,
            ).where(
                Operation.subject_id == first_a.sender_subject_id,
                Operation.payload["source"].as_string() == "attention.tick",
                Operation.payload["group_turn_id"].as_string() == actor_turn.id,
                DeliveryReceiptRow.state.in_(("sent", "delivered")),
            ))).one()
            assert operation.state == "succeeded" and receipt.channel == "onebot"
            data = operation.payload
            assert data["reply_message_id"] == retained.id and data["reply_attempt"] == actor_turn.attempt
            assert data["attention_source_id"] == first_a.id and data["reply_plan"] == f"focus_{first_a.id}"
            assert data["part_ordinal"] == 1 and data["parts_total"] == (2 if outcome == "after_acceptance" else 1)
            assert data["text_digest"] == delivery_text_digest(GROUP_REPLY)
            assert data["target_instance_id"] == "default" and data["onebot_account"] == account_digest("10001")
        else:
            assert retained is None
        assert (first_a.retracted_at is not None) == (outcome in {"source_recalled", "after_acceptance"})
    after_focus = False

    qq_start = len(calls)
    if check_next_group_turn:
        # Probe whether a blocked draft nevertheless survives as a normal group
        # message and reappears in a new, independently addressed turn.
        messages = await env.client.get(f"/v1/sessions/{windows[A]}/messages")
        assert messages.status_code == 200
        retrigger = await group(8010, "[CQ:at,qq=10001] 能说个新话题吗？", A)
        assert retrigger["delivered"] and len(calls) > qq_start
        later_model = "".join(p for _, p in calls[qq_start:])
        later_snapshot = str(await ob._prompt_for(retrigger))
        all_views = messages.text + later_model + later_snapshot
        if outcome == "sent":
            assert all(GROUP_REPLY in view for view in (messages.text, later_model, later_snapshot))
        elif outcome == "after_acceptance":
            assert GROUP_NOTE not in later_model and GROUP_NOTE not in later_snapshot
            if NEVER_SENT_PART in all_views:
                raise GhostDraftLeaked("unacknowledged OneBot remainder entered history or next prompt")
            assert all(GROUP_REPLY in view for view in (messages.text, later_model, later_snapshot))
        else:
            if GROUP_REPLY in all_views:
                raise GhostDraftLeaked("never-delivered OneBot draft entered durable history or next model prompt")
            if outcome == "source_recalled":
                withdrawn = [msg for msg in messages.json()["messages"] if msg["message_id"] == first_a.id]
                assert not withdrawn or withdrawn[0]["retracted_at"]
                # An already-read *user* message has a separate explicit
                # retention policy. It is not the actor's never-delivered draft.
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


async def test_model_wording_cannot_persist_or_move_a_hard_appointment(logged_in, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4
    from zoneinfo import ZoneInfo

    from ling.domains.consent.service import ConsentService
    from ling.infra.models import AgendaPlanRow

    env = logged_in
    peer = ob.FakeOneBot()
    ob._install(env, peer)
    await ob._bind(env)
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)

    async def model(config, *, profile, messages, **kwargs):
        choice = "只输出一个 JSON 对象" in messages[0].content
        text = ('{"respond":true,"reason":"可以接话","length":"normal"}' if choice else
                '好，周日下午四点半。 {"date":"2090-01-01","time":"10:00"}')
        yield ModelChunk(delta=text), StreamOutcome()
        yield ModelChunk(done=True), StreamOutcome(text=text)

    monkeypatch.setattr(env.app.state.router, "stream", model)
    vague = await ob._post(env, ob._event_body(
        message_id=8201, message="周日下午四点半提醒我拿伞", raw_message="周日下午四点半提醒我拿伞",
    ))
    assert vague.json()["delivered"] and "2090-01-01" in str(peer.sent)
    invalid = await ob._post(env, ob._event_body(
        message_id=8202, message="2090-02-30 16:30 提醒我拿伞", raw_message="2090-02-30 16:30 提醒我拿伞",
    ))
    assert invalid.status_code == 200 and invalid.json()["delivered"]
    later = datetime.now(UTC).astimezone(ZoneInfo("Asia/Shanghai")).date() + timedelta(days=3)
    key = str(uuid4())
    hard = {"kind": "appointment", "title": "拿伞", "date_start": later.isoformat(),
            "date_end": later.isoformat(), "request_key": key}
    ambiguous = await env.client.post("/v1/life/calendar", json={**hard, "date_start": "周日"})
    untimed = await env.client.post("/v1/life/calendar", json=hard)
    assert ambiguous.status_code == untimed.status_code == 422
    async with session_scope() as s:
        assert not (await s.scalars(select(CommitmentRow))).all()
        assert not (await s.scalars(select(AgendaPlanRow))).all()
        await ConsentService(s).grant(subject_id=env.subject_id, scope="proactive_contact")

    explicit_text = f"{later.isoformat()} 16:30 提醒我拿伞"
    explicit = await ob._post(env, ob._event_body(message_id=8203, message=explicit_text, raw_message=explicit_text))
    assert explicit.json()["delivered"]
    fixed = await env.client.post("/v1/life/calendar", json={**hard, "start_minute": 990, "end_minute": 1020})
    assert fixed.status_code == 200, fixed.text
    async with session_scope() as s:
        actual = await s.scalar(select(CommitmentRow))
        assert actual is not None and actual.subject_id == env.subject_id
        assert actual.due_at.astimezone(ZoneInfo(actual.timezone)).isoformat().startswith(f"{later.isoformat()}T16:30")
        plan = await s.get(AgendaPlanRow, fixed.json()["id"])
        assert plan is not None and plan.commitment_level == "confirmed"
        assert plan.start_at.astimezone(ZoneInfo(plan.timezone)).date() == later
