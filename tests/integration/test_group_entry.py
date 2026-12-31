"""同一真实签名入口核对群参与、失败重试与确认内容。"""
from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from ling.capabilities import chunking
from ling.infra.db import session_scope
from ling.infra.group_budget import participation_counts, reserve_turn
from ling.infra.group_claims import eligible_for_group_poll
from ling.infra.models import Message, Operation
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_outbound_delivery_hardening import (
    _bind,
    _event_body,
    _FakeOneBot,
    _install,
    _post,
    _TextRouter,
)

pytestmark = pytest.mark.w0_web


async def _setup(env, *, debug=True, fake=None):
    fake = fake or _FakeOneBot()
    _install(env, fake)
    await _bind(env)
    draft = await env.client.put("/v1/settings/draft", json={"dialogue": {
        "direct_inbound_debug": debug,
        "group_attention_deferred": True, "group_reply_delivery_enabled": True, "rest_may_skip": False,
    }})
    assert draft.status_code == 200, draft.text
    published = await env.client.post("/v1/settings/publish", json={"revision": draft.json()["revision"]})
    assert published.status_code == 200, published.text
    return fake


def _group(text, mid=701):
    event = json.loads(_event_body(text, message_id=mid))
    event.update(message_type="group", sub_type="normal", group_id=100200301)
    return json.dumps(event).encode()


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("respond", [False, True])
async def test_direct_mention_and_quote_keep_choice_with_or_without_debug(
    logged_in, monkeypatch, debug, respond,
):
    fake = await _setup(logged_in, debug=debug)
    calls = []

    async def stream(config, *, profile, messages, **kwargs):
        calls.append(profile)
        if profile == "dialogue.group":
            answer = json.dumps({"respond": respond and calls.count("dialogue.group") <= 2, "length": "normal", "reason": "判断参与"})
        else:
            answer = "我在。"
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True), StreamOutcome(text=answer)

    monkeypatch.setattr(logged_in.app.state.router, "stream", stream)
    first = await _post(logged_in, _group("[CQ:at,qq=10001]今天在吗"))
    assert first["delivered"] is respond and bool(fake.sent) is respond
    assert calls.count("dialogue.group") == 1
    if not respond:
        assert first["decision"] == "silence"
        return
    # 模型同意回复本人引用，再拒绝同时点名其他人的消息。
    assert (await _post(logged_in, _group("[CQ:reply,id=9001]还有呢", 702)))["delivered"]
    other = await _post(logged_in, _group("[CQ:reply,id=9001][CQ:at,qq=10002]你也在吗", 703))
    assert not other["delivered"] and len(fake.sent) == 2
    assert other["decision"] == ("silence" if debug else "deferred_attention")
    assert calls.count("dialogue.group") == 2 + int(debug)


@pytest.mark.parametrize("answer", ["我来啦。", "<<<LISTEN/>>>", "<<<QUOTE>>>701<<<QUOTE/>>><<<REPLY>>>在<<<REPLY/>>>"])
async def test_preselected_group_retries_only_the_public_body(logged_in, monkeypatch, answer):
    fake = await _setup(logged_in, debug=False)
    calls = []

    async def stream(config, *, profile, messages, **kwargs):
        calls.append(profile)
        if profile == "dialogue.group":
            text = '{"respond":true,"reason":"想参与","length":"normal"}'
        elif len(calls) == 2:
            text = "<<<REPLY>>>未闭合的内部草稿"
        else:
            assert not kwargs.get("tools")
            assert all("内部草稿" not in m.content for m in messages)
            assert any("你已选择发言" in m.content for m in messages if m.role == "system")
            text = answer
        yield ModelChunk(delta=text), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=text)

    monkeypatch.setattr(logged_in.app.state.router, "stream", stream)
    result = await _post(logged_in, _group("[CQ:at,qq=10001]今天在吗"))
    assert calls == ["dialogue.group", "dialogue.fast", "dialogue.fast"]
    assert fake.texts() == ([answer] if answer == "我来啦。" else [])
    assert result["delivered"] is bool(fake.sent)


async def test_failed_choice_keeps_one_unread_direct_source_for_retry(logged_in, monkeypatch):
    fake = await _setup(logged_in)
    invalid = True

    async def stream(config, *, profile, **kwargs):
        assert profile == "dialogue.group"
        answer = json.dumps({"respond": False, "action": "speak" if invalid else "listen",
                             "length": "normal", "reason": "判断"})
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True), StreamOutcome(text=answer)

    monkeypatch.setattr(logged_in.app.state.router, "stream", stream)
    payload = _group("[CQ:at,qq=10001]你会来吗")
    failed = await _post(logged_in, payload)
    assert not failed["accepted"] and failed["handled_as"] == "failed" and not fake.sent
    async with session_scope() as db:
        users = select(Message).where(Message.role == "user")
        source = (await db.scalars(users)).one()
        mid = source.id
        assert source.attention_state == "unseen" and source.handled_as is None
        assert not await db.scalar(users.where(eligible_for_group_poll()))
    invalid = False
    chosen = await _post(logged_in, payload)
    assert chosen["accepted"] and chosen["decision"] == "silence" and not fake.sent
    async with session_scope() as db:
        source = (await db.scalars(users)).one()
        assert source.id == mid and source.attention_state == "seen" and source.handled_as == "ignored"


@pytest.mark.parametrize("failure", [1, 2])
async def test_group_retry_exposes_confirmed_text_only_and_counts_once(logged_in, monkeypatch, failure):
    fake = await _setup(logged_in, fake=_FakeOneBot(fail_sends={failure}))
    reply = "第一句。\n\n第二句。"
    stub = _TextRouter(logged_in.app.state.router, reply)
    monkeypatch.setattr(logged_in.app.state, "router", stub)
    monkeypatch.setattr(chunking, "PART_DELAY_SECONDS", 0.0)
    payload = _group("[CQ:at,qq=10001]分两段说")
    first = await _post(logged_in, payload)
    assert first["parts_sent"] == failure - 1 and first["parts_total"] == 2
    async with session_scope() as db:
        actor = select(Message).where(Message.role == "actor", Message.turn_id == first["turn_id"])
        row = (await db.scalars(actor)).one()
        assert row.text == ("第一句。" if failure == 2 else "")
        assert row.pending_group_delivery and "第二句" not in row.pending_group_delivery
        assert bool(row.delivery_confirmed_at) is (failure == 2)
        counts = await participation_counts(db, row.window_id)
        assert counts.turns == counts.parts == failure - 1 and not counts.pending
    second = await _post(logged_in, payload)
    assert second["delivered"] and second["turn_id"] == first["turn_id"] and stub.generation_calls == 1
    assert fake.texts().count("第一句。") == (2 if failure == 1 else 1)
    async with session_scope() as db:
        row = (await db.scalars(actor)).one()
        assert row.text == reply and row.pending_group_delivery is None and row.delivery_confirmed_at
        counts = await participation_counts(db, row.window_id)
        assert counts.turns == 1 and counts.parts == 2 and not counts.pending
        assert (await db.scalars(select(Message).where(Message.role == "user"))).one().turn_id == first["turn_id"]


@pytest.mark.parametrize("failure", [1, 2])
async def test_group_retry_after_a_correction_distinguishes_zero_and_partial_delivery(logged_in, monkeypatch, failure):
    fake = await _setup(logged_in, debug=False, fake=_FakeOneBot(fail_sends={failure}))
    stub = _TextRouter(logged_in.app.state.router, "周五见。\n\n我带伞。")
    monkeypatch.setattr(logged_in.app.state, "router", stub)
    monkeypatch.setattr(chunking, "PART_DELAY_SECONDS", 0.0)
    payload = _group("[CQ:at,qq=10001]周五见？")
    first = await _post(logged_in, payload)
    assert first["parts_sent"] == failure - 1
    assert (await _post(logged_in, _group("改周六了。", mid=702)))["decision"] == "deferred_attention"
    before = list(fake.texts())
    retried = await _post(logged_in, payload)
    assert stub.generation_calls == 1
    assert fake.texts()[len(before):] == ([] if failure == 1 else ["我带伞。"])
    assert bool(retried.get("delivered")) is (failure == 2)
    async with session_scope() as db:
        row = (await db.scalars(select(Message).where(Message.role == "actor"))).one()
        assert not row.pending_group_delivery
        assert not (await participation_counts(db, row.window_id)).pending


@pytest.mark.parametrize("change", ["none", "budget", "persona"])
async def test_group_restart_after_reservation_before_first_send(logged_in, monkeypatch, change):
    from ling.kernel.bridge import InboundBridge
    from tests.integration.test_instance_policy_runtime import _create_persona, _save_session_policy

    fake = await _setup(logged_in)
    reply = "晚上一起看吧。"
    calls = []

    async def stream(config, *, profile, **kwargs):
        calls.append(profile)
        answer = (json.dumps({"respond": True, "reason": "想参与", "length": "normal"})
                  if profile == "dialogue.group" else reply)
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True), StreamOutcome(text=answer)

    monkeypatch.setattr(logged_in.app.state.router, "stream", stream)
    payload = _group("有人看过最新一集吗")
    with monkeypatch.context() as crash:
        interrupt = AsyncMock(side_effect=RuntimeError("首段尚未提交"))
        crash.setattr(InboundBridge, "_deliver", interrupt)
        failed = await _post(logged_in, payload)
        assert not failed["accepted"] and not fake.sent and interrupt.await_count == 1
    assert calls.count("dialogue.group") == 1
    before = list(calls)
    actor = select(Message).where(Message.role == "actor")
    async with session_scope() as db:
        row = (await db.scalars(actor)).one()
        window, turn = row.window_id, row.turn_id
        assert row.pending_group_delivery and not row.text and not row.delivery_confirmed_at
        assert (await participation_counts(db, window)).pending == 1
        assert not await db.scalar(select(Operation.id).where(Operation.kind == "delivery"))
        if change == "budget":
            assert await reserve_turn(db, window, "other-turn", limit=2)
    if change == "budget":
        await _save_session_policy(logged_in, window, {"group_turn_budget": 1})
    if change == "persona":
        other = await _create_persona(logged_in, "新角色", "这一轮换人了")
        await _save_session_policy(logged_in, window, {"persona_id": other})

    retried = await _post(logged_in, payload)
    assert retried["turn_id"] == turn and calls == before
    assert retried["delivered"] is (change == "none"), retried
    assert fake.texts() == ([reply] if change == "none" else [])
    async with session_scope() as db:
        row = (await db.scalars(actor)).one()
        assert row.text == (reply if change == "none" else "")
        assert not row.pending_group_delivery
        counts = await participation_counts(db, window)
        assert counts.turns == counts.parts == int(change == "none")
        assert counts.pending == int(change == "budget")


@pytest.mark.parametrize("failure", [1, 2])
async def test_unknown_group_part_retains_sealed_plan_only_until_reconciled(logged_in, monkeypatch, failure):
    fake = await _setup(logged_in, fake=_FakeOneBot(fail_sends={failure}, retcode=1200))
    reply = "第一句。\n\n第二句。"
    stub = _TextRouter(logged_in.app.state.router, reply)
    monkeypatch.setattr(logged_in.app.state, "router", stub)
    monkeypatch.setattr(chunking, "PART_DELAY_SECONDS", 0.0)
    payload = _group("[CQ:at,qq=10001]分两段说")
    first = await _post(logged_in, payload)
    assert not first["delivered"] and first["parts_sent"] == failure - 1, first
    await _post(logged_in, payload)
    assert len(fake.sent) == failure and stub.generation_calls == 1
    async with session_scope() as db:
        row = (await db.scalars(select(Message).where(Message.role == "actor"))).one()
        assert row.text == ("第一句。" if failure == 2 else "")
        assert row.pending_group_delivery and "第二句" not in row.pending_group_delivery
        uncertain = (await db.scalars(select(Operation).where(
            Operation.kind == "delivery", Operation.state == "uncertain",
        ))).one()
        assert uncertain.payload["reply_plan"] == f"plan_{row.turn_id}"
        assert uncertain.payload["part_ordinal"] == failure
        assert "group_part_max_chars" in uncertain.payload
        counts = await participation_counts(db, row.window_id)
        assert counts.turns == counts.parts == failure - 1 and counts.occupied == 1


async def test_restart_with_unknown_group_part_stops_before_reserving_again(logged_in, monkeypatch):
    from ling.kernel.bridge import InboundBridge

    fake = await _setup(logged_in, fake=_FakeOneBot(fail_sends={1}, retcode=1200))
    stub = _TextRouter(logged_in.app.state.router, "第一句。\n\n第二句。")
    monkeypatch.setattr(logged_in.app.state, "router", stub)
    payload = _group("[CQ:at,qq=10001]分两段说")
    with monkeypatch.context() as crash:
        interrupt = AsyncMock(side_effect=RuntimeError("中断于回执入库之后"))
        crash.setattr(InboundBridge, "_settle_group_delivery", interrupt)
        failed = await _post(logged_in, payload)
        assert not failed["accepted"] and interrupt.await_args.args[2].uncertain
    reserve = AsyncMock(wraps=reserve_turn)
    monkeypatch.setattr("ling.kernel.bridge.reserve_turn", reserve)
    again = await _post(logged_in, payload)
    assert again["handled_as"] == "failed" and not again["delivered"], again
    assert reserve.await_count == 0 and stub.generation_calls == len(fake.sent) == 1
    async with session_scope() as db:
        row = (await db.scalars(select(Message).where(Message.role == "actor"))).one()
        assert row.pending_group_delivery and not row.text
        assert (await participation_counts(db, row.window_id)).pending == 1


@pytest.mark.parametrize("outcome", ["missing", "failed", "uncertain", "succeeded"])
async def test_group_voice_reservation_matches_the_platform_outcome(logged_in, monkeypatch, outcome):
    from connectors.onebot import voice as onebot_voice
    from connectors.onebot.silk import SilkPayload

    from ling.capabilities.voice_reply import VoiceReplyService
    from ling.domains.media.assets import AssetNotFound
    from tests.integration.test_voice_reply_acceptance import (
        _install_voice_runtime,
        _publish_voice_settings,
        _VoiceModelEndpoint,
        _VoiceTtsEndpoint,
    )

    class FixtureCodec:
        def to_silk(self, _source):
            return SilkPayload(
                data=b"\x02#!SILK_V3" + b"fixture", duration_seconds=0.1, source_duration_seconds=0.1,
            )

    canonical = "群里用语音回这一句。"
    tts = _VoiceTtsEndpoint()
    model = _VoiceModelEndpoint("<<<VOICE/>>><<<REPLY>>>" + canonical + "<<<REPLY/>>>")
    _install_voice_runtime(logged_in, monkeypatch, model, tts)
    await _publish_voice_settings(logged_in)
    monkeypatch.setattr(onebot_voice, "default_codec", FixtureCodec)
    platform = _FakeOneBot(
        fail_sends={1} if outcome in {"failed", "uncertain"} else set(),
        retcode=1200 if outcome == "uncertain" else 100,
    )
    await _setup(logged_in, fake=platform)
    if outcome == "missing":
        monkeypatch.setattr(VoiceReplyService, "deliver", AsyncMock(side_effect=AssetNotFound()))
    result = await _post(logged_in, _group("[CQ:at,qq=10001]语音说吧，示例 <<<VOICE/>>>"))
    assert result["delivered"] is (outcome == "succeeded"), result
    assert len(tts.calls) == 1 and len(platform.sent) == int(outcome != "missing")
    async with session_scope() as db:
        row = (await db.scalars(select(Message).where(Message.role == "actor"))).one()
        assert row.output_modality == "voice"
        assert row.text == (canonical if outcome == "succeeded" else "")
        assert bool(row.pending_group_delivery) is (outcome != "succeeded")
        counts = await participation_counts(db, row.window_id)
        assert counts.turns == counts.parts == int(outcome == "succeeded")
        assert counts.pending == int(outcome == "uncertain")
        if outcome != "missing":
            op = (await db.scalars(select(Operation).where(Operation.kind == "delivery"))).one()
            assert op.state == outcome
            assert op.payload["reply_plan"] == f"plan_{row.turn_id}"
            assert op.payload["part_ordinal"] == 0
            assert op.payload["message_id"] == row.id and op.payload["speech"]["digest"]


async def test_budget_is_rechecked_after_choice_and_discards_draft(logged_in, monkeypatch):
    fake = await _setup(logged_in)
    reserve = AsyncMock(return_value=False)
    monkeypatch.setattr("ling.kernel.bridge.reserve_turn", reserve)
    stub = _TextRouter(logged_in.app.state.router, "不应被看到")
    monkeypatch.setattr(logged_in.app.state, "router", stub)
    denied = await _post(logged_in, _group("[CQ:at,qq=10001]在吗"))
    assert denied["handled_as"] == "ignored" and not denied["delivered"] and not fake.sent
    assert stub.generation_calls == reserve.await_count == 1 and reserve.await_args.kwargs["exempt"]
    async with session_scope() as db:
        row = (await db.scalars(select(Message).where(Message.role == "actor"))).one()
        assert not row.text and not row.pending_group_delivery and not row.delivery_confirmed_at


@pytest.mark.parametrize("change", ["budget", "persona"])
async def test_group_revalidates_policy_after_generation(logged_in, monkeypatch, change):
    from ling.kernel.bridge import InboundBridge
    from tests.integration.test_instance_policy_runtime import _create_persona, _save_session_policy

    fake = await _setup(logged_in)
    first = await _post(logged_in, _group("[CQ:at,qq=10001]在吗"))
    initial_parts = fake.texts()
    assert first["delivered"] and len(initial_parts) == first["parts_sent"] > 0
    values = {"group_turn_budget": 1} if change == "budget" else {
        "persona_id": await _create_persona(logged_in, "新角色", "这一轮换人了"),
    }
    original = InboundBridge._run_turn
    applied = []

    async def generate(self, **kwargs):
        result = await original(self, **kwargs)
        assert result.text
        applied.append(await _save_session_policy(logged_in, kwargs["window_id"], values))
        return result

    async def stream(config, *, profile, **kwargs):
        answer = (json.dumps({"respond": True, "reason": "想参与", "length": "normal"})
                  if profile == "dialogue.group" else "这段文字属于旧配置。")
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True), StreamOutcome(text=answer)

    monkeypatch.setattr(InboundBridge, "_run_turn", generate)
    monkeypatch.setattr(logged_in.app.state.router, "stream", stream)
    result = await _post(logged_in, _group("有人看过最新一集吗", 705))
    assert applied and not result["delivered"] and result["handled_as"] == "ignored", result
    assert fake.texts() == initial_parts
    async with session_scope() as db:
        row = (await db.scalars(select(Message).where(
            Message.role == "actor", Message.turn_id == result["turn_id"],
        ))).one()
        assert not row.text and not row.pending_group_delivery and not row.delivery_confirmed_at


@pytest.mark.parametrize("polling", [True, False])
async def test_reverse_wake_cannot_take_an_input_already_under_review(logged_in, polling):
    from datetime import timedelta

    from ling.domains.attention.service import LEASE_SECONDS, GroupAttentionScheduler
    from ling.infra.models import utcnow

    fake = await _setup(logged_in, debug=False)
    first = await _post(logged_in, _group("今天排练几点开始"))
    assert first["decision"] == "deferred_attention"
    async with session_scope() as db:
        source = (await db.scalars(select(Message).where(Message.role == "user"))).one()
        mid = source.id
        cursor = await GroupAttentionScheduler(db, actor_id="actor_ling").ensure_cursor(source.window_id)
        cursor.lease_until = utcnow() + timedelta(seconds=LEASE_SECONDS) if polling else None
    trigger = await _post(logged_in, _group("[CQ:at,qq=10001]", 702))
    assert trigger["decision"] == ("deferred_attention" if polling else "reply")
    assert bool(fake.sent) is not polling
    async with session_scope() as db:
        source = await db.get(Message, mid)
        assert source.attention_state == ("unseen" if polling else "seen")
        assert source.turn_id == (None if polling else trigger["turn_id"])


@pytest.mark.parametrize("action", ["listen", "wait", "leave"])
async def test_unsent_choices_are_not_reported_as_a_rule_skip(logged_in, monkeypatch, action):
    fake = await _setup(logged_in)
    capture = AsyncMock()
    monkeypatch.setattr("ling.inbound_diagnostics.publish_inbound", capture)

    async def stream(config, *, profile, **kwargs):
        assert profile == "dialogue.group"
        answer = json.dumps({"respond": False, "action": action, "length": "normal", "reason": "先看看"})
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True), StreamOutcome(text=answer)

    monkeypatch.setattr(logged_in.app.state.router, "stream", stream)
    choice = await _post(logged_in, _group("[CQ:at,qq=10001]在看球吗"))
    assert choice["decision"] == "silence" and not fake.sent
    observed = capture.await_args.kwargs
    assert observed["status"] == "model_silence" and observed["reason"] == f"group_{action}"
    assert observed["hard_rule"] is False
