"""The returned text and a claim about it must survive evidence checks independently."""

from pathlib import Path

import pytest

from ling.capabilities import agent_runners
from ling.infra.db import session_scope
from ling.infra.models import WorkAttempt, WorkEvent
from ling.kernel.work import children
from tests.integration.test_work import Model, advance, command, get
from tests.integration.test_work_branches import decide
from tests.integration.test_work_controls import propose

MATERIAL = "首班电车是五点十八分"
CLAIM = "report"


async def receive(e, monkeypatch, *, file=True):
    wid = await propose(e, monkeypatch)
    spawn = agent_runners.spawn

    async def run(args):
        if file:
            mount = next(value for value in args if value.startswith("--mount=type=bind,"))
            folder = Path(mount.split("src=", 1)[1].split(",dst=")[0])
            (folder / "result.txt").write_text(MATERIAL, encoding="utf-8")
        return await spawn(args)

    monkeypatch.setattr(agent_runners, "spawn", run)
    assert await children.advance(e.settings, Model())
    job = next(a for a in (await get(e, wid))["attempts"] if a["runner"] == "codex")
    assert job["state"] == "returned"
    return wid, job


@pytest.mark.parametrize("kind", ["file", "message", "reject", "withdraw", "forget"])
async def test_the_reviewer_can_distinguish_a_file_from_an_assistants_claim(
    logged_in, monkeypatch, kind
):
    e = logged_in
    file = kind != "message"
    wid, job = await receive(e, monkeypatch, file=file)
    receipt = job["receipt"]
    assert receipt["report"] == (MATERIAL if file else CLAIM)
    assert receipt["output_kind"] == ("file" if file else "message")
    assert receipt.get("assistant_reply") == (CLAIM if file else None)
    view = await decide(e, "review", target=job["id"], accept=kind != "reject", note="已看过原文")
    (shown,) = view["委派"]
    assert shown["交回方式"] == ("文本文件" if file else "助手终答")
    assert shown["报告（待自行核对）"] == receipt["report"]
    assert shown.get("另附说明（未经核实）") == (CLAIM if file else None)
    assert not (await get(e, wid))["latest"]
    if kind in {"withdraw", "forget"}:
        await command(e, wid, kind)
        if kind == "forget":
            await get(e, wid, code=404)
            async with session_scope() as db:
                a = await db.get_one(WorkAttempt, job["id"])
                assert a.receipt == {} and a.package == {}
            return
        detail = await get(e, wid)
        assert MATERIAL not in str(detail)
        assert not any(a["receipt"].get("assistant_reply") for a in detail["attempts"])
    next_view = await decide(e, "write", text="重新核对时刻")
    visible = kind not in {"reject", "withdraw"}
    assert any("助手报告" in x for x in next_view["委派"]) == visible
    assert (MATERIAL in str(next_view)) == (file and visible)
    assert any(x.get("另附说明（未经核实）") == CLAIM for x in next_view["委派"]) == (
        file and visible
    )


@pytest.mark.parametrize(
    "change", ["kind", "drop", "reply", "session", "tokens", "remove_witness", "replace_both"]
)
@pytest.mark.parametrize("moment", ["before", "during", "after"])
async def test_replaced_return_never_becomes_a_reviewed_source(
    logged_in, monkeypatch, change, moment
):
    e = logged_in
    wid, job = await receive(e, monkeypatch)
    target = job["id"]

    async def alter():
        async with session_scope() as db:
            a = await db.get_one(WorkAttempt, target)
            r = dict(a.receipt)
            if change == "kind":
                r.update(file=False, output_kind="message")
            if change == "drop":
                r.pop("assistant_reply", None)
            if change == "reply":
                r["assistant_reply"] = "没有收到的说明"
            if change == "session":
                r["session"] = "other-run"
            if change == "tokens":
                r["tokens"] = 99
            if change in {"remove_witness", "replace_both"}:
                ev = await db.get_one(WorkEvent, (wid, a.package["response_event"]))
                ev.data = {key: value for key, value in ev.data.items() if key != "output_proof"}
            if change == "replace_both":
                r.pop("output_kind", None)
                r.pop("assistant_reply", None)
                r["file"] = False
            a.receipt = r
        return dict(action="review", target=target, accept=True, note="晚到的旧核对")

    if moment == "before":
        await alter()
        model = Model(dict(action="write", text="独立创作"))
        assert await advance(e.settings, model)
        assert MATERIAL not in str(model.inputs) and "没有收到的说明" not in str(model.inputs)
    elif moment == "during":
        model = Model(alter)
        assert await advance(e.settings, model)
        assert MATERIAL in str(model.inputs[0]["委派"])
        assert (await get(e, wid))["state"] == "ready"
    else:
        await decide(e, "review", target=target, accept=True, note="已看过原文")
        await alter()
    detail = await get(e, wid)
    assert MATERIAL not in str(detail) and "没有收到的说明" not in str(detail)
    if moment != "after":
        stale = next(a for a in detail["attempts"] if a["id"] == target)
        assert stale["state"] != "accepted" and stale.get("superseded") and not stale["receipt"]
    else:
        assert detail["sources_changed"]


@pytest.mark.parametrize("older", [True, False])
async def test_a_legacy_report_is_readable_without_claiming_a_new_file_proof(
    logged_in, monkeypatch, older
):
    from ling.domains.work.reviews import export_basis

    e = logged_in
    wid, job = await receive(e, monkeypatch)
    async with session_scope() as db:
        a = await db.get_one(WorkAttempt, job["id"])
        # Reproduce the older proposal and approval together. Merely losing an
        # output witness on a new proposal must not qualify for this exception.
        if older:
            a.package = {k: v for k, v in a.package.items() if k != "return_format"}
            for seq, field in (("offer_event", "basis"), ("grant_event", "grant")):
                ev = await db.get_one(WorkEvent, (wid, a.package[seq]))
                ev.data = {**ev.data, field: export_basis(a)}
        event = await db.get_one(WorkEvent, (wid, a.package["response_event"]))
        event.data = {k: v for k, v in event.data.items() if k != "output_proof"}
        a.receipt = {
            k: v for k, v in a.receipt.items() if k not in {"output_kind", "assistant_reply"}
        }

    before = await get(e, wid)
    assert (MATERIAL in str(before)) == older
    view = await decide(e, "review", target=job["id"], accept=True, note="只看报告")
    assert (MATERIAL in str(view)) == older
    assert "交回方式" not in str(view) and "另附说明" not in str(view)
    detail = await get(e, wid)
    current = next(x for x in detail["attempts"] if x["id"] == job["id"])
    assert (current["state"] == "accepted") == older
