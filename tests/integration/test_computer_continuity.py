"""The device asks for a fresh lease. Waiting for an app must not starve another run."""

import asyncio

import pytest

from ling.kernel import computer_link
from tests.integration.test_computer_artifacts import SAVE, observe
from tests.integration.test_computer_artifacts import export as export
from tests.integration.test_computer_use import operation
from tests.integration.test_computer_use import wire as wire


@pytest.mark.parametrize("event", ["pause", "takeover", "stop"])
async def test_slow_decision_renews_only_the_current_session(export, monkeypatch, event):
    wire, witness, _, _ = export
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def undecided():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        return SAVE

    clock = [1.0]
    monkeypatch.setattr(computer_link, "monotonic", lambda: clock[0])
    wire.env.app.state.router.choices = [undecided]
    run = await wire.start(check="artifact", value=None)
    watch = await observe(wire, witness)
    await asyncio.wait_for(entered.wait(), 3)
    clock[0] += watch["remaining_ms"] / 2000 + 0.1
    await wire.send(
        dict(
            type="pulse", epoch=wire.epoch, request_ref="second", ready=True, idle=True, taken=False
        )
    )
    lease = await wire.recv("renew")
    assert lease["watch_id"] == watch["watch_id"] and lease["run_revision"] == watch["run_revision"]
    assert lease["goal_rev"] == watch["goal_rev"] and lease["request_ref"] == "second"
    clock[0] += 6
    if event == "takeover":
        await wire.pulse(taken=True)
    else:
        await wire.command(run, event)
        await wire.pulse()
    assert (await wire.recv("unwatch"))["run_id"] == run["id"]
    await asyncio.wait_for(cancelled.wait(), 2)
    latest = await wire.detail(run)
    assert latest["state"] == ("ended" if event == "stop" else "paused") and not latest["seq"]


async def test_resent_v2_receipt_repeats_ack_without_disturbing_the_next_observation(export):
    wire, witness, _, _ = export
    run = await wire.start(check="artifact", value=None)
    await observe(wire, witness)
    prepared = await wire.recv("prepare")
    permit = await wire.issue(prepared)
    result = {
        **operation(permit),
        "type": "receipt",
        "dispatch": "returned",
        "effect": "observed",
        "proof": "scene_changed",
    }
    await wire.send(result)
    assert (await wire.recv("unwatch"))["settled_op"] == result["op_id"]
    watch = await wire.watch()
    await wire.send(result)
    assert (await wire.recv("ack"))["settled_op"] == result["op_id"]
    assert (await wire.detail(run))["seq"] == 1
    await wire.command(run, "stop")
    await wire.pulse()
    assert (await wire.recv("unwatch"))["run_revision"] == watch["run_revision"]
