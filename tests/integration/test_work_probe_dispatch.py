"""Real HTTP choices, offline synthetic workers and dispatch follow the same probe."""

import json
import sys
from datetime import timedelta
from types import SimpleNamespace

import pytest

from ling.capabilities import agent_runners as runners
from ling.infra.db import session_scope
from ling.infra.models import WorkRunnerProbe, utcnow
from ling.kernel.work import children, probes
from tests.integration.test_work import Model, advance, command, configure, get, post
from tests.integration.test_work_bound_approval import decide_grant
from tests.integration.test_work_branches import decide
from tests.integration.test_work_runner_probes import MANIFEST, info, probe
from tests.unit.test_agent_runners import PEER


async def start(e, monkeypatch, kind="codex"):
    state = SimpleNamespace(ok=True, calls=[], engine=True, kind=kind)
    name = "dsh" if kind == "headless" else kind
    spec = {**MANIFEST, "headless": kind == "headless", "network": "none"}
    monkeypatch.setenv("LING_WORK_RUNNERS", json.dumps({name: spec}))
    monkeypatch.setattr(
        runners, "shutil", SimpleNamespace(which=lambda _: "/bin/fixture" if state.engine else None)
    )
    original = runners.spawn

    async def spawn(args):
        assert "--network=none" in args and "--env-file" not in args
        mode = "version" if "--version" in args else "completed" if state.executing else "probe"
        state.calls.append(mode)
        peer = PEER if mode != "version" or state.ok else 'print("absent")'
        return await original([sys.executable, "-I", "-c", peer, state.kind, mode])

    run = runners.execute

    async def execute(name, config, emit, request=None):
        state.executing = request is not None
        return await run(name, config, emit, request)

    monkeypatch.setattr(runners, "spawn", spawn)
    monkeypatch.setattr(runners, "execute", execute)
    await configure(e, runners=[name])
    state.wid = (await post(e, dict(objective="核对 sample 的海浪")))["id"]
    state.name = name
    return state


async def check(e, host, ok, *, key="new", revision=1):
    requested = await probe(e, revision=revision, name=host.name, key=key)
    assert requested["state"] == "queued"
    host.ok = ok
    assert await probes.advance(e.settings)
    seen = (await info(e))["probes"][host.name]
    assert seen["id"] == requested["id"]
    assert seen["state"] == ("done" if ok else "failed")
    if ok:
        assert seen["handshake"] == (host.kind != "headless")
    else:
        assert seen["reason"] == "probe_failed"
    return requested["id"]


async def offer(e, host):
    view = await decide(e, "delegate", runner=host.name, text="sample")
    assert view["可用助手"] == [host.name]
    return next(a for a in (await get(e, host.wid))["attempts"] if a["runner"] == host.name)


@pytest.mark.parametrize("kind", ["codex", "pi", "dsh", "headless"])
async def test_failed_worker_is_not_offered_until_a_positive_fresh_check(
    logged_in, monkeypatch, kind
):
    e = logged_in
    host = await start(e, monkeypatch, kind)
    await check(e, host, False)
    menu = await decide(e, "write", text="先独立写下海浪")
    assert not menu["可用助手"] and "delegate" not in menu["动作"]
    assert host.calls == ["version"]
    token = await check(e, host, True, key="renew")
    item = await offer(e, host)
    assert item["proposal"]["ticket"]["probe"]["id"] == token
    await command(e, host.wid, "approve", target=item["id"])
    assert await children.advance(e.settings, Model())
    assert host.calls.count("completed") == 1
    received = next(a for a in (await get(e, host.wid))["attempts"] if a["id"] == item["id"])
    assert received["state"] == "returned" and received["receipt"]["report"] == "report"


@pytest.mark.parametrize(
    "when",
    [
        "pending",
        "failed",
        "recovered",
        "new-settings",
        "binding",
        "missing-engine",
        "old",
        "normal",
    ],
)
@pytest.mark.parametrize("stage", ["offer", "authorized"])
async def test_a_new_probe_cannot_reauthorize_an_old_request(logged_in, monkeypatch, when, stage):
    e = logged_in
    host = await start(e, monkeypatch)
    if when != "old":
        await check(e, host, True, key="first")
    item = await offer(e, host)
    wid, job = host.wid, item["id"]
    if stage == "authorized":
        await decide_grant(e, wid, job, True)
    if when in {"failed", "recovered", "new-settings", "old"}:
        await check(e, host, False, key="second")
        if when == "recovered":
            await check(e, host, True, key="third")
        if when == "new-settings":
            await configure(e, runners=["codex"])
            assert (await info(e))["binding_issues"]["codex"] == "probe_required"
            view = await decide(e, "write", text="本地续写")
            assert not view["可用助手"]
            await check(e, host, True, key="third", revision=2)
    if when == "pending":
        await probe(e, revision=1, key="second")
    if when == "binding":
        monkeypatch.setenv("LING_WORK_RUNNERS", json.dumps({"codex": {**MANIFEST, "model": "new"}}))
        assert (await info(e))["binding_issues"]["codex"] == "probe_required"
    if when == "missing-engine":
        host.engine = False
    ok = when in {"normal", "missing-engine"}
    if stage == "offer":
        # The API service only checks declarations. The worker must also recheck its runtime.
        await decide_grant(e, wid, job, ok)
    dispatched = ok and when != "missing-engine"
    assert await children.advance(e.settings, Model()) == dispatched
    assert host.calls.count("completed") == int(dispatched)


@pytest.mark.parametrize(
    "scene", ["queued", "expired", "replaced", "same", "host-changed", "other"]
)
async def test_model_choices_depend_on_the_exact_worker_observed(logged_in, monkeypatch, scene):
    e = logged_in
    host = await start(e, monkeypatch)
    await check(e, host, True, key="initial")

    async def thinking():
        if scene in {"queued", "expired"}:
            await probe(e, revision=1, key="again")
            if scene == "expired":
                async with session_scope() as db:
                    req = await db.get_one(WorkRunnerProbe, (e.settings.actor_id, "codex"))
                    req.expires_at = utcnow() - timedelta(seconds=1)
        if scene == "replaced":
            await check(e, host, True, key="replaced")
        if scene == "same":
            await probe(e, revision=1, key="initial")
        if scene == "host-changed":
            monkeypatch.setenv(
                "LING_WORK_RUNNERS", json.dumps({"codex": {**MANIFEST, "model": "new"}})
            )
        if scene == "other":
            async with session_scope() as db:
                await probes.enqueue(db, "other-actor", "codex", 0, "example")
        return dict(action="delegate", runner="codex", text="sample")

    model = Model(thinking)
    assert await advance(e.settings, model)
    assert model.inputs[0]["可用助手"] == ["codex"]
    current = await get(e, host.wid)
    advanced = scene in {"same", "other"}
    assert any(a["runner"] == "codex" for a in current["attempts"]) == advanced
    assert any(x["kind"] == "outdated" for x in await get(e, host.wid, "/events")) != advanced
    if not advanced:
        assert current["state"] == "ready"
        view = await decide(e, "write", text="还是自己写")
        assert view["可用助手"] == (["codex"] if scene == "replaced" else [])


@pytest.mark.parametrize("accepted", [True, False])
async def test_a_probe_does_not_create_or_replace_the_parents_review(
    logged_in, monkeypatch, accepted
):
    e = logged_in
    host = await start(e, monkeypatch)
    await check(e, host, True, key="first")
    item = await offer(e, host)
    await command(e, host.wid, "approve", target=item["id"])
    assert await children.advance(e.settings, Model())
    if accepted:
        await decide(e, "review", target=item["id"], accept=True, note="我看过回报了")
    await check(e, host, False, key="failed")
    result = await get(e, host.wid)
    child = next(a for a in result["attempts"] if a["id"] == item["id"])
    assert (child["receipt"].get("report") == "report") == accepted
    view = await decide(e, "write", text="自行补充潮汐")
    assert not view["可用助手"]
    assert any("助手报告" in row for row in view["委派"]) == accepted
    assert host.calls.count("completed") == 1


@pytest.mark.parametrize(
    "problem",
    ["version", "wrong-cli", "protocol", "flag", "interface", "late", "no-time", "restore", "none"],
)
async def test_only_the_same_completed_worker_probe_is_reusable(logged_in, monkeypatch, problem):
    from ling.domains.work import restore

    e = logged_in
    host = await start(e, monkeypatch)
    await check(e, host, True)
    async with session_scope() as db:
        req = await db.get_one(WorkRunnerProbe, (e.settings.actor_id, "codex"))
        if problem == "late":
            req.checked_at = req.expires_at
        elif problem == "no-time":
            req.checked_at = None
        elif problem == "restore":
            await restore.quarantine(db, {})
        else:
            update = {
                "version": {"version": "not a version"},
                "wrong-cli": {"version": "pi 1.0.0"},
                "protocol": {"protocol": "pi"},
                "flag": {"available": 1},
                "interface": {"interface": "get_state"},
                "none": {},
            }
            req.result = {**req.result, **update[problem]}
            if problem == "flag":
                # Python dict comparison equates 1 and True. Ensure PostgreSQL
                # really persisted a number before testing the reader.
                from sqlalchemy.orm.attributes import flag_modified

                flag_modified(req, "result")
                await db.flush()
                await db.refresh(req)
                assert type(req.result["available"]) is int
    if problem == "restore":
        await configure(e, runners=["codex"])
        host.wid = (await post(e, dict(objective="恢复后自己核对"), key="after"))["id"]
    data = await info(e)
    current = problem == "none"
    assert any(p["available"] for p in data["probes"].values()) == current
    assert "not a version" not in str(data)
    view = await decide(e, "write", text="单独记下")
    assert ("codex" in view["可用助手"]) == current
    assert "not a version" not in str(view)


@pytest.mark.parametrize("first", [True, False])
async def test_first_use_and_a_worker_observation_are_different_capabilities(
    logged_in, monkeypatch, first
):
    e = logged_in
    host = await start(e, monkeypatch)
    if not first:
        await check(e, host, True)
    view = await decide(e, "write", text="把时间改到傍晚")
    assert view["可用助手"] == ["codex"]
    channel = view["外部助手能力"]["codex"]
    assert channel["协议"] == "codex"
    assert channel["工作进程"] == ("尚未探测" if first else "握手成功")
    assert channel.get("版本") == (None if first else "1.2.3")
    assert "凭据" not in channel and MANIFEST["image"] not in str(view)
    assert host.calls == ([] if first else ["version", "probe"])
