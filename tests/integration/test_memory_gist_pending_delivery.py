"""A delayed send needs a current draft and fresh authorization for the same sources."""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from ling import worker
from ling.capabilities.delivery import DeliveryService
from ling.infra.db import session_scope
from ling.infra.models import (
    DeliveryReceiptRow,
    MemoryGist,
    MemoryGistBatch,
    Message,
    Operation,
    Turn,
    Window,
)
from ling.ports.channel import OutboundMessage
from tests.integration.conftest import TestEnv
from tests.integration.test_independent_activity import _base
from tests.integration.test_memory_gist_library import BASE
from tests.integration.test_memory_gists import Router, latest
from tests.integration.test_memory_policy import _publish
from tests.integration.test_outbound_delivery_hardening import WINDOW_REF, _FakeOneBot, _install

pytestmark = pytest.mark.w0_web


async def test_part_replay_requires_same_message_attempt_and_content(logged_in: TestEnv) -> None:
    fake = _FakeOneBot()
    connector = _install(logged_in, fake)

    async def send(
        key: str, attempt: int, body: str, *, allowed: bool = True,
        window: str = WINDOW_REF, group: bool = False, subject: str = logged_in.subject_id,
    ):
        async def current() -> bool:
            return allowed

        async with session_scope() as db:
            return await DeliveryService(db, before_send=current).deliver(
                connector=connector, message=OutboundMessage(
                    operation_id="probe", window_ref=window, text=body, is_group=group,
                ), actor_id=logged_in.settings.actor_id, subject_id=subject,
                plan_id="plan_prepared", part_ordinal=1,
                payload_extra={"reply_message_id": key, "reply_attempt": attempt},
            )

    body = "晚上一起挑照片吧。"
    first = await send("sent", 1, body)
    assert first.delivered and not first.skipped
    again = await send("sent", 1, body)
    assert again.delivered and again.skipped and again.operation_id == first.operation_id
    for case in (("other", 1, body), ("sent", 2, body), ("sent", 1, "我拍好照片了。")):
        mismatch = await send(*case)
        assert mismatch.skipped and not mismatch.delivered and mismatch.receipt is None
    for other in ({"window": WINDOW_REF + "1"}, {"group": True}, {"subject": "other"}):
        changed = await send("sent", 1, body, **other)
        assert changed.skipped and not changed.delivered and changed.receipt is None
    no_longer_valid = await send("sent", 1, body, allowed=False)
    assert no_longer_valid.skipped and not no_longer_valid.delivered and no_longer_valid.receipt is None
    assert (await send("sent", 1, body)).delivered
    async with session_scope() as db:
        await db.delete(await db.get_one(DeliveryReceiptRow, first.receipt.id))
    lost = await send("sent", 1, body)
    assert lost.skipped and not lost.delivered and lost.state.value == "uncertain"
    assert fake.texts() == [body]


@pytest.mark.parametrize("change", [
    "none", "mute", "new_attempt", "second_row", "withdraw", "between", "at_claim",
    "other_instance", "other_account", "other_audience", "other_plan", "other_window", "other_message",
    "voice", "failed_generation",
])
async def test_late_completion_rechecks_the_original_experience(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    from ling.domains.goals import delivery_reconcile

    subject = logged_in.subject_id
    transport, origin = await _base(logged_in, monkeypatch, fact="我喜欢青桐街那家旧书店，尤其是下雨时门前的那排路灯。")
    await _publish(logged_in, {"memory": {"gist_mode": "active"}})
    assert (await logged_in.client.post(BASE + "/refresh", json={"action": "history"})).json()["queued"] == 1
    router = Router()
    router.result["events"][0]["gist"][0]["text"] = "雨中书店外的灯光很有印象。"
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await worker.handle_memory_gist(await latest())
    before = len(transport.sent)
    async with session_scope() as db:
        item = (await db.scalars(select(MemoryGist))).one()
        batch = await db.get_one(MemoryGistBatch, item.batch_id)
        window = await db.get_one(Window, origin)
        next_seq = (await db.scalar(select(func.max(Message.sequence)).where(Message.window_id == origin))) + 1
        turn = Turn(id="pending_turn", window_id=origin, client_turn_id="pending_client", state="completed")
        db.add(turn)
        await db.flush()
        pending = await DeliveryService(db).record_pending(
            connector_id=window.channel, actor_id=window.actor_id, subject_id=subject,
            window_ref=window.platform_reference, is_group=False, plan_id=f"plan_{turn.id}", turn_id=turn.id,
            reason="generation_timeout", detail="等待生成完成",
        )
        pending.payload = {**pending.payload, "reply_attempt": turn.attempt, "reply_window_id": origin}
        if change == "other_window":
            pending.payload = {**pending.payload, "reply_window_id": "not-this-window"}
        if change == "other_message":
            pending.payload = {**pending.payload, "reply_message_id": "other-draft"}
        if change == "new_attempt":
            turn.attempt += 1
        if change == "failed_generation":
            turn.state = "failed"
        if change in {"other_instance", "other_account"}:
            from dataclasses import replace

            sender = await worker._group_reply_connector(window.channel, window.platform_reference)
            assert window.trusted_instance_key and sender._ling_instance_key == window.trusted_instance_key
            assert window.platform_account_ref and sender.configured_account_id == window.platform_account_ref
            if change == "other_instance":
                monkeypatch.setattr(sender, "_ling_instance_key", (window.channel, "other"))
            else:
                monkeypatch.setattr(sender, "_config", replace(sender._config, self_id="100200300"))
        if change == "other_audience":
            pending.payload = {**pending.payload, "is_group": True}
        if change == "other_plan":
            pending.payload = {**pending.payload, "reply_plan": "plan_another"}
        body = "好呀。\n\n书店门口那盏灯我还记得。" if change == "between" else "书店门口那盏灯我还记得。"
        for index in range(2 if change == "second_row" else 1):
            db.add(Message(
                id=f"draft_{index}", window_id=origin, turn_id=turn.id, attempt=turn.attempt,
                role="actor", text=body if not index else "那我去看个展。", sequence=next_seq + index,
                state="completed", origin="model_inference", output_modality="voice" if change == "voice" else "text",
                context_sources=[f"gist:{batch.id}:{batch.version}"],
            ))
        key, revision, op = item.id, batch.version, pending.id
        if change == "withdraw":
            (await db.get_one(Message, batch.message_ids[0])).retracted_at = batch.last_at

    async def mute() -> None:
        response = await logged_in.client.post(f"{BASE}/{key}", json={"revision": revision, "action": "mute"})
        assert response.status_code == 200

    if change == "mute":
        await mute()
    if change == "at_claim":
        original = DeliveryService._claim_part

        async def mute_after_claim(self, *args, **kwargs):
            result = await original(self, *args, **kwargs)
            await mute()
            return result

        monkeypatch.setattr(DeliveryService, "_claim_part", mute_after_claim)
    interrupted = False

    async def between(seconds: float) -> None:
        nonlocal interrupted
        if change == "between" and not interrupted and len(transport.sent) > before:
            interrupted = True
            await mute()

    monkeypatch.setattr(delivery_reconcile, "_pause", between)
    await worker.handle_delivery_reconcile({})
    if change == "between":
        assert interrupted
    assert len(transport.sent) - before == int(change in {"none", "between"})
    async with session_scope() as db:
        current = await db.get_one(Message, "draft_0")
        operation = await db.get_one(Operation, op)
        assert (current.delivery_confirmed_at is not None) is (change in {"none", "between"})
        if change == "between":
            assert current.text == "好呀。"
        assert (operation.state == "succeeded") is (change == "none")
        if change == "second_row":
            assert (await db.get_one(Message, "draft_1")).delivery_confirmed_at is None
    await worker.handle_delivery_reconcile({})
    assert len(transport.sent) - before == int(change in {"none", "between"})
