"""An approved remote write, a local rollback and an independently checked receipt."""

import asyncio
import json
from dataclasses import replace
from datetime import timedelta

import pytest

from ling.infra.db import dispose_engine, init_engine, session_scope
from ling.infra.models import WorkAttempt, utcnow
from ling.kernel.work import calls
from ling.kernel.work.controlled_receipts import settle_mcp_write
from tests.integration.book_catalogue import HOST
from tests.integration.book_catalogue import catalogue as catalogue
from tests.integration.book_shelf import OPERATION, SAVE, Shelf, request_save
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.integration.test_work import Model, advance, command, get
from tests.integration.test_work_tools import invoke

pytestmark = pytest.mark.w0_web


async def read_call(order):
    async with session_scope() as db:
        return await db.get(WorkAttempt, order.call)


@pytest.mark.parametrize("omit", ["account", "list_id", "book_id", "operation_id"])
async def test_incomplete_order_cannot_request_confirmation(logged_in, endpoint, catalogue, omit):
    await request_save(logged_in, endpoint, Shelf(catalogue), omit=omit)


@pytest.mark.parametrize("change", ["none", "refuse", "account", "list_id"])
async def test_approved_list_is_rechecked_before_writing(logged_in, endpoint, catalogue, change):
    env = logged_in
    shelf = Shelf(catalogue)
    order = await request_save(env, endpoint, shelf)
    if change == "refuse":
        await command(env, order.work, "stop_tool", target=order.call)
        assert not await calls.dispatch(env.settings)
        assert not shelf.writes and not shelf.ledger
        return
    await command(env, order.work, "approve_tool", target=order.call)
    if change != "none":
        catalogue.tools[SAVE]["properties"][change]["const"] = "different"
    before = len(catalogue.probes)
    await asyncio.gather(calls.dispatch(env.settings), calls.dispatch(env.settings))
    assert catalogue.probes[before:] == [HOST]
    call = await read_call(order)
    if change != "none":
        assert call.state == "denied" and not call.package.get("sent")
        assert not shelf.writes and not shelf.ledger
    else:
        assert call.state == "succeeded" and call.package["sent"] is True
        assert shelf.writes == [(HOST, SAVE, order.args)]
        assert shelf.ledger[OPERATION]["arguments"] == order.args
        assert json.loads(call.receipt["data"])["receipt_id"] == shelf.ledger[OPERATION]["receipt_id"]


async def lose_local_commit(env, endpoint, shelf, monkeypatch):
    order = await request_save(env, endpoint, shelf)
    await command(env, order.work, "approve_tool", target=order.call)
    settle = calls.settle

    class TransactionLost(Exception):
        pass

    async def rollback(db, work, call, now, state, receipt):
        assert call.id == order.call and state == "succeeded"
        assert json.loads(receipt["data"])["receipt_id"] == shelf.ledger[OPERATION]["receipt_id"]
        await settle(db, work, call, now, state, receipt)
        await db.flush()
        raise TransactionLost

    with monkeypatch.context() as patch:
        patch.setattr(calls, "settle", rollback)
        with pytest.raises(TransactionLost):
            await calls.dispatch(env.settings)
    await dispose_engine()
    init_engine(env.settings)
    call = await read_call(order)
    assert call.state == "active" and call.package["sent"] is True and not call.receipt
    assert shelf.writes == [(HOST, SAVE, order.args)] and len(shelf.ledger) == 1
    assert not [e for e in await get(env, order.work, "/events") if e["kind"] == "tool_result"]
    return order


async def expire_and_check_unknown(env, order, shelf):
    later = utcnow() + timedelta(minutes=5)
    assert await calls.dispatch(env.settings, clock=lambda: later)
    call = await read_call(order)
    assert call.state == call.receipt["outcome"] == "unknown"
    assert not call.receipt.get("data")
    assert not [e for e in await get(env, order.work, "/events") if e["kind"] == "tool_result" and e["activity"]]
    assert shelf.writes == [(HOST, SAVE, order.args)]


async def test_plain_mcp_cannot_infer_or_redo_a_lost_write(logged_in, endpoint, catalogue, monkeypatch):
    env = logged_in
    shelf = Shelf(catalogue)
    order = await lose_local_commit(env, endpoint, shelf, monkeypatch)
    await expire_and_check_unknown(env, order, shelf)
    model = Model(invoke(order.tool, **order.args))
    assert await advance(env.settings, model, clock=lambda: utcnow() + timedelta(minutes=5))
    assert model.inputs[0]["上一步观察"]["outcome"] == "unknown"
    assert not await calls.dispatch(env.settings)
    jobs = [a for a in (await get(env, order.work))["attempts"] if a["runner"] == "tool"]
    assert [a["id"] for a in jobs] == [order.call]
    assert shelf.writes == [(HOST, SAVE, order.args)]


@pytest.mark.parametrize("checkpoint", ["active", "unknown", "withdrawn"])
async def test_reconcile_only_this_written_operation(logged_in, endpoint, catalogue, monkeypatch, checkpoint):
    env = logged_in
    shelf = Shelf(catalogue)
    order = await lose_local_commit(env, endpoint, shelf, monkeypatch)
    if checkpoint == "unknown":
        await expire_and_check_unknown(env, order, shelf)
    if checkpoint == "withdrawn":
        await command(env, order.work, "withdraw")

    async def settle(evidence):
        return await settle_mcp_write(
            env.settings, work_id=order.work, attempt_id=order.call, receipt=evidence,
        )

    proof = shelf.verified_write(OPERATION)
    assert proof is not None
    if checkpoint == "withdrawn":
        assert not await settle(proof)
        assert not (await read_call(order)).receipt.get("data")
        assert len(shelf.writes) == 1
        return

    before = await read_call(order)
    probes = list(catalogue.probes)
    for bad in [
        shelf.verified_write("absent"),
        replace(proof, server_id="other"),
        replace(proof, endpoint=proof.endpoint + "/archive"),
        replace(proof, tool="find_book"),
        replace(proof, operation_id="other"),
        replace(proof, receipt_id=""),
        *(replace(proof, arguments={**proof.arguments, k: "other"}) for k in proof.arguments),
    ]:
        assert not await settle(bad)
        current = await read_call(order)
        assert current.state == before.state and current.receipt == before.receipt

    assert sorted(await asyncio.gather(settle(proof), settle(proof))) == [False, True]
    assert not await settle(proof)
    assert not await calls.dispatch(env.settings)
    after = await read_call(order)
    assert after.state == after.receipt["outcome"] == "succeeded"
    assert after.receipt["untrusted"] is True
    assert json.loads(after.receipt["data"]) == {
        "operation_id": OPERATION, "receipt_id": proof.receipt_id,
    }
    assert after.receipt["call"] == order.call
    results = [e for e in await get(env, order.work, "/events") if e["kind"] == "tool_result"]
    assert len(results) == 1 + int(checkpoint == "unknown")
    assert len([e for e in results if e["activity"]]) == 1
    assert catalogue.probes == probes and shelf.writes == [(HOST, SAVE, order.args)]
