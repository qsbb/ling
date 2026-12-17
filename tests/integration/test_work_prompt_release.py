"""A CLI may have opened a session without receiving the approved material yet."""

import asyncio
import json
import sys
from types import SimpleNamespace

import pytest

from ling.capabilities import agent_runners as runners
from ling.capabilities.agent_protocol import Stream
from ling.infra.db import session_scope
from ling.infra.models import WorkAttempt, WorkEvent
from ling.kernel.work import children, external
from tests.integration.test_work import Model, command, get
from tests.integration.test_work_branches import decide
from tests.integration.test_work_probe_dispatch import start
from tests.integration.test_work_runner_probes import MANIFEST, probe
from tests.unit.test_agent_runners import PEER

TASK = "sample proofread the lakeside"
MATERIAL = "Lakeside lamp 781"

# The other end of the pipe records the input it actually read. An EOF is a
# positive signal that a live reader did not just miss a slow write.
RECORD = r"""
from pathlib import Path
out = Path(AUDIT_TARGET)
def received(value):
    with out.open("a",encoding="utf-8") as f:
        f.write((value.strip() or "EOF")+"\n")
    if not value:
        sys.exit(0)
    return value

def read():
    return json.loads(received(sys.stdin.readline()))
"""
READER = PEER.replace("def read():\n    return json.loads(input())", RECORD).replace(
    "in sys.stdin.read()", "in received(sys.stdin.read())"
)


@pytest.mark.parametrize(
    "moment,kind",
    [
        (when, cli)
        for when in ["ok", "withdraw", "pause", "revise", "binding", "probe", "after"]
        for cli in ["codex", "dsh", "pi", "headless"]
    ]
    + [("late-stop", "codex"), ("wrong-proof", "codex")],
)
async def test_last_check_before_releasing_the_assignment(
    logged_in, monkeypatch, tmp_path, kind, moment
):
    e = logged_in
    delayed = moment in {"late-stop", "wrong-proof"}
    workdir = tmp_path / "scratch"
    workdir.mkdir(mode=0o700)
    monkeypatch.setenv("LING_WORK_RUNNER_DIR", str(workdir))
    raw_spawn = runners.spawn
    host = await start(e, monkeypatch, kind)
    wid = host.wid
    await decide(e, "write", text=MATERIAL)
    ref = (await get(e, wid))["latest"]
    await decide(e, "delegate", runner=host.name, text=TASK, ref=ref)
    job = next(a for a in (await get(e, wid))["attempts"] if a["runner"] == host.name)
    assert job["proposal"]["input"] == MATERIAL and job["proposal"]["task"] == TASK
    await command(e, wid, "approve", target=job["id"])

    # Place the decision strictly between two watchdog polls, irrespective of
    # database latency. All permission checks and native I/O stay in place.
    reserved = asyncio.Event()
    changed = []
    wire = tmp_path / "received.txt"

    async def wait(tasks, *, timeout):
        reserved.set()
        return await asyncio.wait(tasks, timeout=10)

    monkeypatch.setattr(
        external,
        "asyncio",
        SimpleNamespace(
            wait=wait,
            create_task=asyncio.create_task,
            CancelledError=asyncio.CancelledError,
            current_task=asyncio.current_task,
        ),
    )

    async def change(when):
        changed.append(when)
        if delayed:
            when = "withdraw"
        if when == "probe":
            await probe(e, revision=1, name=host.name)
        if when == "binding":
            monkeypatch.setenv(
                "LING_WORK_RUNNERS", json.dumps({host.name: {**MANIFEST, "model": "another"}})
            )
        if when in {"pause", "withdraw", "after"}:
            await command(e, wid, "withdraw" if when == "after" else when)
        if when == "revise":
            await command(e, wid, "revise", text="另一件事，不再交出旧稿")

    async def spawn(args):
        assert "--network=none" in args and "--env-file" not in args
        assert MATERIAL not in str(args) and TASK not in str(args)
        await asyncio.wait_for(reserved.wait(), 5)
        proc = await raw_spawn(
            [
                sys.executable,
                "-I",
                "-c",
                READER.replace("AUDIT_TARGET", repr(str(wire))),
                kind,
                "completed",
            ]
        )
        if kind == "headless" and moment != "after":
            await change(moment)
        return proc

    call = Stream.call

    async def after_handshake(stream, method, *args, **kwargs):
        response = await call(stream, method, *args, **kwargs)
        if (
            method in {"thread/start", "initialize" if kind == "dsh" else "get_state"}
            and not changed
            and moment != "after"
        ):
            await change(moment)
        return response

    execute = runners.execute

    async def after_output(*args, **kwargs):
        result = await execute(*args, **kwargs)
        if moment == "after":
            await change(moment)
        return result

    if delayed:
        dispose = runners.dispose

        async def unconfirmed(stream, lease):
            # The process has really exited. Only the evidence of local exit is delayed.
            await dispose(stream, lease)
            lease.closed = False
            return False

        monkeypatch.setattr(runners, "dispose", unconfirmed)
    monkeypatch.setattr(runners, "spawn", spawn)
    monkeypatch.setattr(Stream, "call", after_handshake)
    monkeypatch.setattr(runners, "execute", after_output)
    assert await children.advance(e.settings, Model())
    assert changed == [moment]
    actual = wire.read_text()
    sent = moment in {"ok", "after"}
    assert actual.count(TASK) == int(sent)
    assert actual.count(MATERIAL) == int(sent)
    assert ("EOF" in actual.splitlines()) != sent
    async with session_scope() as db:
        attempt = await db.get_one(WorkAttempt, job["id"])
        fallback = "stop_unconfirmed" if delayed else "cancelled"
        assert attempt.state == {"ok": "returned", "after": "discarded"}.get(moment, fallback)
        if delayed:
            proof = await db.get_one(WorkEvent, (wid, attempt.receipt["withheld_event"]))
            assert proof.data["target"] == job["id"] and proof.data["input_withheld"] is True
            if moment == "wrong-proof":
                proof.data = {**proof.data, "target": "another-operation"}
        assert (attempt.receipt.get("report") == "report") == (moment == "ok")
        assert (attempt.receipt.get("input_withheld") is True) != sent
    child = next(a for a in (await get(e, wid))["attempts"] if a["id"] == job["id"])
    assert (child.get("input_withheld") is True) != sent
    if not sent:
        assert child["local_stopped"] is (not delayed)
    if delayed:
        queries = []

        async def local_status(args):
            queries.append(args[1])
            assert args[1] == "ps"
            return await raw_spawn([sys.executable, "-I", "-c", "pass"])

        monkeypatch.setattr(runners, "spawn", local_status)
        assert await external.recover(e.settings) == 1
        assert not await external.recover(e.settings)
        assert queries == ["ps"] and not list(workdir.iterdir()) and actual == wire.read_text()
        child = next(a for a in (await get(e, wid))["attempts"] if a["id"] == job["id"])
        assert child["local_stopped"] is True
        assert child["state"] == ("cancelled" if moment == "late-stop" else "unknown")
        assert (child.get("input_withheld") is True) == (moment == "late-stop")
    if moment == "ok":
        view = await decide(e, "review", target=job["id"], accept=True, note="已核对")
        assert view["委派"][0]["报告（待自行核对）"] == "report"
    else:
        assert "report" not in child["receipt"]
    assert not await children.advance(e.settings, Model())
