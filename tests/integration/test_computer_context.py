"""Current control lookup, short-lived progress and authorization boundaries."""

import json

import pytest

from ling.domains.desktop import computer_use as cu
from ling.infra.db import session_scope
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk, ToolCall
from tests.integration.test_computer_artifacts import TARGET
from tests.integration.test_computer_artifacts import export as export
from tests.integration.test_computer_changes import change, post
from tests.integration.test_computer_use import operation

FIRST = "a" * 64
NEXT = "b" * 32
OLD = "仅此处可见的按钮"
PRIVATE = "输入框里的临时草稿"
ORIGINAL = dict(TARGET, target_ref=FIRST, name=OLD, value=PRIVATE)
NOW = dict(TARGET, target_ref=NEXT, name="当前操作")


async def read(wire, *targets):
    watch = await wire.watch()
    await wire.send(wire.observation(watch, targets=list(targets)))
    return watch


def activate(ref):
    return {"kind": "invoke", "target_ref": ref}


async def receipt(wire, ref):
    prepared = await wire.recv("prepare")
    assert prepared["action"] == activate(ref)
    issued = await wire.issue(prepared)
    await wire.send(
        {
            **operation(issued),
            "type": "receipt",
            "dispatch": "returned",
            "effect": "observed",
            "proof": "control_changed",
        }
    )
    assert (await wire.recv("unwatch"))["settled_op"] == issued["op_id"]


@pytest.mark.parametrize("native", [False, True])
async def test_current_controls_never_shadow_device_names_or_accept_old_aliases(
    export, monkeypatch, native
):
    wire, _, _, _ = export
    router = wire.env.app.state.router
    router.choices = [activate("t4"), activate("t1"), activate("p1")]
    if native:
        monkeypatch.setattr(router, "native_tools_support", lambda *_: True, raising=False)

        async def stream(cfg, **kwargs):
            await kwargs["recheck_authorization"]()
            router.requests.append(kwargs)
            target = kwargs["pinned_target"]
            event = ToolCall(
                provider_call_id="call_a",
                name="computer_invoke",
                arguments=json.dumps({"target_ref": router.choices.pop(0)["target_ref"]}),
            )
            outcome = StreamOutcome(target=target, tool_call_proposed=True)
            yield (
                ModelChunk(tool_call=event, provider_call_id="call_a", tool_call_complete=True),
                outcome,
            )
            yield ModelChunk(done=True, finish_reason="tool_calls"), outcome

        monkeypatch.setattr(router, "stream", stream)
    run = await wire.start(check="explore", value=None)
    await read(wire, ORIGINAL, dict(TARGET, target_ref="t1"), dict(TARGET, target_ref="p1"))
    await receipt(wire, FIRST)
    first = router.requests[0]["messages"]
    assert FIRST not in str(first) and PRIVATE in str(first)
    refs = [t["target_ref"] for t in json.loads(first[-1].content)["控件"]]
    assert refs == ["t4", "t1", "t3"]
    await read(wire, NOW)
    await receipt(wire, NEXT)
    messages = router.requests[1]["messages"]
    assert [m.role for m in messages] == ["system", "user", "assistant", "user"]
    assert OLD in messages[1].content and OLD not in messages[-1].content
    assert not any(text in str(messages) for text in (PRIVATE, FIRST, NEXT))
    assert json.loads(messages[2].content) == activate("p1")
    assert json.loads(messages[-1].content)["控件"][0]["target_ref"] == "t1"
    await read(wire, dict(ORIGINAL, target_ref="p1", name="另一个控件", value=""))
    await wire.recv("unwatch")
    assert OLD not in str(router.requests[2]["messages"])
    current = await wire.detail(run)
    assert current["state"] == "paused" and current["seq"] == 2
    async with session_scope() as db:
        row = await db.get_one(cu.Run, run["id"])
        assert OLD not in str(row.evidence) and OLD not in str(
            cu.unseal(wire.env.app.state.secret_box, row)
        )


@pytest.mark.parametrize("event", ["revise", "pause", "takeover", "restart"])
async def test_only_uninterrupted_run_gets_previous_controls(export, event):
    wire, _, _, _ = export
    router = wire.env.app.state.router
    router.choices = [activate("t1"), {"kind": "finish"}]
    run = await wire.start(check="explore", value=None)
    await read(wire, ORIGINAL)
    await receipt(wire, FIRST)
    current = await wire.detail(run)
    if event == "revise":
        assert (await post(wire, current, change(current, goal="重新看一次现状"))).is_success
    elif event == "restart":
        assert (await wire.command(current, "stop")).is_success
        run = await wire.start(check="explore", value=None)
    else:
        if event == "takeover":
            await wire.pulse(taken=True)
            await wire.until(lambda s: s["taken"])
            await wire.pulse()
            await wire.until(lambda s: not s["taken"])
        else:
            assert (await wire.command(current, "pause")).is_success
        assert (await wire.command(await wire.detail(run), "resume")).is_success
    await read(wire, NOW)
    await wire.recv("unwatch")
    second = router.requests[1]["messages"]
    assert OLD not in str(second) and PRIVATE not in str(second)
    assert [m.role for m in second] == ["system", "user"]
    assert (await wire.detail(run))["outcome"] == "explored"


@pytest.mark.parametrize("changed", [False, True])
async def test_preflight_does_not_add_unseen_labels_to_future_requests(export, changed):
    wire, _, _, _ = export
    router = wire.env.app.state.router
    router.choices = [activate("t2"), {"kind": "finish"}]
    await wire.grant(mode="operate", expected_revision=1, confirm_input=True)
    run = await wire.start(check="explore", value=None, grant_revision=2)
    label = "在批准前也看得到"
    await read(wire, dict(TARGET, name=label), ORIGINAL)
    await wire.recv("unwatch")
    pending = await wire.detail(run)
    assert (
        await wire.command(pending, "approve", decision_id=pending["decision"]["id"])
    ).is_success
    await read(wire, dict(TARGET, name="仅在批准后闪现的内容" if changed else label), ORIGINAL)
    await receipt(wire, FIRST)
    await read(wire, NOW)
    await wire.recv("unwatch")
    current = router.requests[-1]["messages"]
    assert OLD in str(current) and "仅在批准后闪现的内容" not in str(current)
    assert PRIVATE not in str(current)
    assert (label in str(current)) is (not changed)


@pytest.mark.parametrize("bad", [FIRST, "t2", "p1", "T1"])
async def test_only_exact_current_reference_is_accepted(export, bad):
    wire, _, _, _ = export
    wire.env.app.state.router.choices = [activate(bad)]
    run = await wire.start(check="explore", value=None)
    await read(wire, ORIGINAL)
    await wire.recv("unwatch")
    assert (await wire.detail(run))["seq"] == 0


async def test_first_choice_names_only_current_actionable_targets_and_can_ask(export):
    wire, _, _, _ = export
    router = wire.env.app.state.router
    router.choices = [
        {"kind": "ask", "question": "选哪一座桥？"},
        activate("t2"),
        {"kind": "finish"},
    ]
    run = await wire.start(goal="标一座桥", check="explore", value=None)
    background = dict(TARGET, actions=[], target_ref="side", name="无关的说明")
    await read(wire, ORIGINAL, NOW, background)
    await wire.recv("unwatch")
    proposed = json.loads(router.requests[0]["messages"][-1].content)
    assert proposed["可操作对象"] == {"t1": OLD, "t2": "当前操作"}
    assert PRIVATE not in str(proposed["可操作对象"])
    pending = await wire.detail(run)
    decision = pending["decision"]
    assert decision["kind"] == "question" and pending["seq"] == 0
    result = await post(
        wire, pending, change(pending, decision_id=decision["id"], answer="第二座桥")
    )
    assert result.is_success
    await read(wire, dict(ORIGINAL, name="第一座桥", value=""), dict(NOW, name="第二座桥"))
    await receipt(wire, NEXT)
    answered = router.requests[1]["messages"]
    assert OLD not in str(answered) and "第二座桥" in str(answered)
    await read(wire, NOW)
    await wire.recv("unwatch")
    continued = router.requests[2]["messages"]
    assert "可操作对象" not in json.loads(continued[-1].content)
    assert "选哪一座桥" in continued[1].content and "选哪一座桥" not in continued[-1].content
    assert "第二座桥" in continued[1].content and continued[2].role == "assistant"
    assert (await wire.detail(run))["seq"] == 1
