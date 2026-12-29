"""Only a separate draft leaves a reviewed computer commission. Use an in-memory channel."""

from datetime import timedelta

import pytest
from connectors.desktop.computer_files import Selection
from connectors.desktop.computer_versions import Project
from sqlalchemy import select

from ling.capabilities.delivery import PART_SCOPE
from ling.domains.consent.service import ConsentService
from ling.domains.desktop import computer_use as cu
from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.infra.models import (
    ActorAccount,
    DeliveryReceiptRow,
    IdempotencyKey,
    Window,
    WorkAttempt,
    WorkRow,
)
from ling.kernel.work import delivery
from tests.integration import test_tools_turn_wiring as wiring
from tests.integration.test_computer_artifacts import SAVE
from tests.integration.test_computer_artifacts import export as export
from tests.integration.test_computer_perform import (
    GOAL,
    PRIVATE,
    TASK,
    commission,
    enqueue,
    input_once,
    settle_output,
)
from tests.integration.test_computer_use import Scripted
from tests.integration.test_onebot_loop import QQ_USER
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.integration.test_work import Model, advance, command, get

TEXT = "本机版本库 v2 已标好渡口，原图保留在本机。"


async def channel(e, monkeypatch):
    await wiring._bind_model(e, enabled=True, kind="local")
    peer = wiring.FakeOneBot()
    connector = wiring._install(e, peer)
    await wiring._bind(e)
    assert (await wiring._post(e, wiring._event_body())).is_success
    async with session_scope() as db:
        win = await db.scalar(select(Window.id).where(Window.channel == "onebot"))
        assert win
        await ConsentService(db).grant(subject_id=e.subject_id, scope="proactive_contact")

    async def connect(*args, **kwargs):
        return connector

    monkeypatch.setattr(delivery, "load_window_connector", connect)
    e.app.state.router = Scripted()
    e.app.state.router.choices = [SAVE]
    return win, peer.sent


async def queue(export, win):
    wire, witness, _, output = export
    e = wire.env
    wid = await commission(wire, 2, window_id=win, delivery="deliver")
    run, aid = await enqueue(wire, wid)
    await input_once(wire, witness)
    future = await settle_output(wire, witness, output, run)
    assert await advance(e.settings, Model(dict(action="write", text=TEXT)), clock=lambda: future)
    item = await get(e, wid)
    ref = item["latest"]
    assert ref and item["job_check"]["passed"]
    receipt = next(a["receipt"] for a in item["attempts"] if a["id"] == aid)
    submit = Model(dict(action="submit", ref=ref, note="已核对本机验收和说明"))
    assert await advance(e.settings, submit, clock=lambda: future)
    queued = await get(e, wid)
    assert queued["state"] == "delivering" and queued["delivery"]["state"] == "queued"
    attempt = queued["delivery"]["attempt"]
    async with session_scope() as db:
        send = await db.get_one(WorkAttempt, attempt)
        assert send.package["ref"] == ref
        assert send.package["job"] == {
            "kind": "computer",
            "ref": aid,
            "check": "artifact",
            "operation": receipt["operation"],
            "version": 1,
            "local_version": 2,
        }
    return wid, run["id"], attempt, future


@pytest.mark.parametrize("export", ["project"], indirect=True)
@pytest.mark.parametrize("edited", [False, True])
async def test_queued_text_requires_the_exact_reviewed_local_version(
    export, endpoint, monkeypatch, edited
):
    wire, witness, original, output = export
    e = wire.env
    initial = original.read_bytes()
    win, sent = await channel(e, monkeypatch)
    before = len(sent)
    wid, rid, attempt, due = await queue(export, win)
    assert len(sent) == before
    approved = output.read_bytes()
    if edited:
        # An independent local edit moves the head, not the approved receipt.
        project = Project(witness.project.root)
        output.write_text('{"本机补充":"灯塔"}', encoding="utf-8")
        assert project.record_change(2, Selection(output)) == (3, False)
        assert project.compare(2, Selection(output)) == "changed"
    assert await delivery.dispatch(e.settings, clock=lambda: due)
    assert not await delivery.dispatch(e.settings, clock=lambda: due)
    assert len(sent) == before + 1
    assert sent[-1]["action"] == "send_private_msg"
    assert str(sent[-1]["body"]["user_id"]) == QQ_USER
    assert sent[-1]["body"]["message"] == [{"type": "text", "data": {"text": TEXT}}]
    for private in (GOAL, PRIVATE, TASK, "本机地图", "岸别", attempt, rid):
        assert private not in str(sent[-1])
    item = await get(e, wid)
    assert item["delivery"]["state"] == "delivered"
    assert "灯塔" not in str(item) and original.read_bytes() == initial
    if edited:
        head, versions = project.list_versions()
        assert head == 3 and versions[-1].kind == "change"
        assert project.compare(3, Selection(output)) == "same"
        async with session_scope() as db:
            dispatched = await db.get_one(WorkAttempt, attempt)
            assert dispatched.package["job"]["local_version"] == 2
        recovered = Selection(output.with_name("验收时的副本.json"))
        project.restore(2, recovered)
        assert recovered.path.read_bytes() == approved
        assert "灯塔" in output.read_text(encoding="utf-8")


@pytest.mark.parametrize("export", ["project"], indirect=True)
@pytest.mark.parametrize(
    "change", ["target", "withdraw", "grant", "address", "unbound", "pending", "copy", "version", "prepare"]
)
async def test_changed_terms_block_the_queued_text(export, endpoint, monkeypatch, change):
    wire = export[0]
    e = wire.env
    win, sent = await channel(e, monkeypatch)
    before = len(sent)
    wid, rid, attempt, due = await queue(export, win)

    async def change_version():
        async with session_scope() as db:
            row = await db.get_one(cu.Run, rid)
            saved = {**row.evidence["saved"], "number": 3}
            row.evidence = {**row.evidence, "saved": saved}

    if change == "target":
        await command(e, wid, "revise", text="改为东岸，不能发原来的文字")
    elif change == "withdraw":
        await command(e, wid, "revoke_delivery")
    elif change == "grant":
        await wire.grant(mode="operate", purposes=["work"], expected_revision=2)
    elif change == "address":
        async with session_scope() as db:
            window = await db.get_one(Window, win)
            assert QQ_USER in window.platform_reference
            window.connector_window_ref = window.platform_reference.replace(QQ_USER, "900099")
    elif change in {"unbound", "pending"}:
        async with session_scope() as db:
            account = (await db.scalars(select(ActorAccount).filter_by(
                subject_id=e.subject_id, external_account_id=QQ_USER,
            ))).one()
            if change == "unbound":
                await IdentityService(db).revoke_account(account.id)
            else:
                account.proof = "pending"
    elif change == "copy":
        async with session_scope() as db:
            a = await db.get_one(WorkAttempt, attempt)
            job = {**a.package["job"], "operation": "another-review"}
            a.package = {**a.package, "job": job}
    elif change == "version":
        await change_version()
    else:
        # The operation is prepared, but the connector has not emitted a message yet.
        original = delivery.DeliveryService

        def between(session, *, before_send):
            async def recheck():
                await change_version()
                return await before_send()

            return original(session, before_send=recheck)

        monkeypatch.setattr(delivery, "DeliveryService", between)
    await delivery.dispatch(e.settings, clock=lambda: due)
    assert not await delivery.dispatch(e.settings, clock=lambda: due)
    assert len(sent) == before
    if change in {"address", "unbound"}:
        await get(e, wid, code=404)
    async with session_scope() as db:
        result = await db.get_one(WorkRow, wid)
    assert result.delivery["state"] == (
        "permission" if change in {"target", "withdraw"} else "blocked"
    )


@pytest.mark.parametrize("export", ["project"], indirect=True)
async def test_reconcile_only_the_original_attempt_after_a_missing_channel_receipt(
    export, endpoint, monkeypatch
):
    e = export[0].env
    win, sent = await channel(e, monkeypatch)
    before = len(sent)
    wid, _, attempt, due = await queue(export, win)

    def crash(*args, **kwargs):
        raise RuntimeError("lost acknowledgment")

    with monkeypatch.context() as patch:
        patch.setattr(delivery, "settle", crash)
        with pytest.raises(RuntimeError, match="lost acknowledgment"):
            await delivery.dispatch(e.settings, clock=lambda: due)
    assert (await get(e, wid))["delivery"]["state"] == "sending"
    assert len(sent) == before + 1 and TEXT in str(sent[-1])
    async with session_scope() as db:
        op = await db.scalar(
            select(IdempotencyKey.result_ref).where(
                IdempotencyKey.scope == PART_SCOPE, IdempotencyKey.key == attempt + ":0"
            )
        )
        receipt = await db.scalar(
            select(DeliveryReceiptRow).where(DeliveryReceiptRow.operation_id == op)
        )
        assert op and receipt and receipt.state == "delivered"
        receipt_id = receipt.id
        receipt.state = "unknown"
    later = due + timedelta(minutes=8)
    assert await delivery.dispatch(e.settings, clock=lambda: later)
    current = await get(e, wid)
    assert current["state"] == "receipt" and current["delivery"]["state"] == "unknown"
    await command(e, wid, "revoke_delivery")
    await command(e, wid, "reconcile")
    assert await delivery.dispatch(e.settings, clock=lambda: later)
    assert (await get(e, wid))["delivery"]["state"] == "unknown"
    async with session_scope() as db:
        (await db.get_one(DeliveryReceiptRow, receipt_id)).state = "delivered"
    await command(e, wid, "reconcile")
    assert await delivery.dispatch(e.settings, clock=lambda: later)
    done = await get(e, wid)
    assert done["delivery"]["state"] == "delivered"
    assert done["delivery"]["operation"] == op and done["delivery"]["attempt"] == attempt
    assert len(sent) == before + 1
