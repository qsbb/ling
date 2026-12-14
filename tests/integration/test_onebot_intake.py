"""Exercise the operator policy, two readers, owner API, and the actual signed event entry."""

import asyncio
from dataclasses import replace

import httpx
import pytest
from sqlalchemy import func, select, update

from ling.infra.db import session_scope
from ling.infra.models import (
    Message,
    OneBotIntakeNode,
    OneBotRecoveryInput,
    OneBotRecoveryReceiver,
    Turn,
    utcnow,
)
from ling.kernel.onebot_intake import LEASE, synchronize, worker_cutover
from tests.integration.test_onebot_recovery import (
    STATUS,
    Probe,
    _bind,
    _connector,
    _message,
    _recall,
    _send,
    _state,
)

pytestmark = pytest.mark.w0_web


async def _change(env, action="resume", revision=0, epoch=1):
    return await env.client.put(STATUS + "/intake", json={
        "action": action, "expected_revision": revision, "expected_epoch": epoch,
    })


async def _both(env):
    settings = env.app.state.settings
    await synchronize(settings, "worker")
    await synchronize(settings, "api", env.app)


async def test_recovery_requires_both_processes_and_fresh_receipt(logged_in):
    env = logged_in
    probe = Probe()
    async with httpx.AsyncClient(transport=httpx.MockTransport(probe.handler)) as adapter:
        _connector(env, adapter)
        assert await _bind(env, 0) == 1
        assert (await _send(env.client, _message(1, "legacy"))).json()["status"] == "saved"
        settings = env.app.state.settings = replace(env.app.state.settings, onebot_recovery_instances=frozenset())
        assert (await _change(env)).status_code == 409
        for event in [_message(2, "paused-private-fixture"), _recall(2)]:
            assert (await _send(env.client, event)).json()["reason"] == "bound_group_intake_paused"
        await _both(env)
        status = (await _state(env))["intake"]
        assert status["state"] == "paused" and status["can_change"]
        assert status["group_reply_enabled"] is True  # 全局允许不覆盖本号暂停
        assert status["paused_count"] == 2 and status["paused_at"]
        assert (await _change(env, epoch=2)).status_code == 409
        duplicates = await asyncio.gather(_change(env), _change(env))
        assert sorted(r.status_code for r in duplicates) == [200, 409]
        await synchronize(settings, "api", env.app)
        status = (await _state(env))["intake"]
        assert status["state"] == "syncing" and status["api_applied"] and not status["worker_applied"]
        assert not status["can_change"] and status["received_at"] is None
        assert not (await _send(env.client, _message(3, "pending"))).json()["accepted"]
        await _both(env)
        snapshot = await _state(env)
        assert snapshot["intake"]["state"] == "waiting" and not snapshot["normal_live_group_ingress"]
        assert not snapshot["intake"]["live"] and snapshot["replies_enabled"] is False
        assert (await _change(env, "participate", 1)).status_code == 409
        assert (await _send(env.client, _message(4, "old replay"))).json()["reason"] == "before_intake"
        async with session_scope() as db:
            current = await db.get(OneBotRecoveryReceiver, (settings.actor_id, "default"))
            boundary = int(current.intake_since.timestamp())
        ambiguous = _message(2, "paused-private-fixture") | {"time": boundary}
        assert (await _send(env.client, ambiguous)).json()["reason"] == "before_intake"
        await asyncio.sleep(max(0, boundary + 1 - utcnow().timestamp()))
        event = _message(5, "new input") | {"time": int(utcnow().timestamp())}
        assert (await _send(env.client, event)).json()["status"] == "saved"
        await _send(env.client, event)
        state = await _state(env)
        assert state["intake"]["state"] == "archived" and state["intake"]["received_at"]
        assert len(state["events"]) == 2
        assert (await _change(env, "pause", 1)).status_code == 200
        assert not (await _send(env.client, event | {"message_id": 6})).json()["accepted"]
        await _both(env)
        assert (await _state(env))["intake"]["state"] == "paused"
        async with session_scope() as db:
            row = await db.get(OneBotRecoveryReceiver, (settings.actor_id, "default"))
            assert row.intake_revision == 2 and row.intake_enabled is False
            assert await db.scalar(select(func.count()).select_from(OneBotRecoveryInput)) == 2
            assert await db.scalar(select(func.count()).select_from(Turn)) == 0
            assert not await db.scalar(select(Message.id).where(Message.text == "paused-private-fixture"))
        assert set(probe.actions) <= {"/get_login_info"}


async def test_mismatch_offline_or_locked_never_expand_access(logged_in):
    env = logged_in
    async with httpx.AsyncClient(transport=httpx.MockTransport(Probe().handler)) as adapter:
        _connector(env, adapter)
        assert await _bind(env, 0) == 1
        legacy = env.app.state.settings
        settings = env.app.state.settings = replace(legacy, onebot_recovery_instances=frozenset())
        await synchronize(settings, "api", env.app)
        for issue, worker in [
            ("service_unavailable", None), ("deployment_mismatch", legacy),
            ("locked", replace(settings, onebot_intake_locked=frozenset({"default"}))),
        ]:
            if worker:
                await synchronize(worker, "worker")
            status = (await _state(env))["intake"]
            assert status["issue"] == issue and not status["can_change"]
            assert (await _change(env)).status_code == 409
        await _both(env)
        assert (await _change(env)).status_code == 200
        await synchronize(settings, "worker")
        status = (await _state(env))["intake"]
        assert status["state"] == "syncing" and status["worker_applied"] and not status["api_applied"]
        await _both(env)
        assert (await _state(env))["intake"]["state"] == "waiting"
        async with session_scope() as db:
            row = await db.get(OneBotRecoveryReceiver, (settings.actor_id, "default"))
            assert row.intake_since is not None
            assert await worker_cutover(db, row, settings) is None
        env.app.state.settings = replace(settings, onebot_intake_locked=frozenset({"default"}))
        await _both(env)
        assert (await _state(env))["intake"]["state"] == "locked"
        assert not (await _send(env.client, _message(10, "locked"))).json()["accepted"]
        assert (await _change(env, "pause", 1)).status_code == 409
        async with session_scope() as db:
            row = await db.get(OneBotRecoveryReceiver, (settings.actor_id, "default"))
            assert row.intake_since is None
        env.app.state.settings = settings
        await _both(env)
        assert (await _state(env))["intake"]["state"] == "waiting"


async def test_worker_loss_before_api_poll_fences_signed_archive_and_replay(logged_in):
    env = logged_in
    async with httpx.AsyncClient(transport=httpx.MockTransport(Probe().handler)) as adapter:
        _connector(env, adapter)
        assert await _bind(env, 0) == 1
        settings = env.app.state.settings = replace(env.app.state.settings, onebot_recovery_instances=frozenset())
        await _both(env)
        assert (await _change(env)).status_code == 200
        await _both(env)
        first = int(utcnow().timestamp())
        await asyncio.sleep(max(0, first + 1 - utcnow().timestamp()))
        assert (await _send(env.client, _message(8, "before") | {"time": first + 1})).json()["accepted"]
        async with session_scope() as db:
            await db.execute(update(OneBotIntakeNode).where(
                OneBotIntakeNode.actor_id == settings.actor_id, OneBotIntakeNode.role == "worker",
            ).values(seen_at=utcnow() - LEASE * 2))
        # No API synchronize call here. The process cache still allows this instance.
        state = await _state(env)
        stale = _message(9, "during outage") | {"time": int(utcnow().timestamp())}
        response = (await _send(env.client, stale)).json()
        assert (state["intake"]["issue"], state["enabled"], response["accepted"]) == (
            "service_unavailable", False, False,
        )
        assert len((await _state(env))["events"]) == 1
        await synchronize(settings, "worker")
        assert not (await _send(env.client, stale)).json()["accepted"]
        await _both(env)
        assert (await _send(env.client, stale)).json()["reason"] == "before_intake"
        second = int(utcnow().timestamp())
        await asyncio.sleep(max(0, second + 1 - utcnow().timestamp()))
        assert (await _send(env.client, _message(10, "after") | {"time": second + 1})).json()["accepted"]
        assert len((await _state(env))["events"]) == 2


async def test_background_archive_picks_up_a_receiver_enabled_after_startup(logged_in):
    """The live API loop must work without the explicit drain used by crash tests."""
    env = logged_in
    assert not env.settings.onebot_recovery_instances
    async with httpx.AsyncClient(transport=httpx.MockTransport(Probe().handler)) as adapter:
        _connector(env, adapter)
        assert await _bind(env, 0) == 1
        env.app.state.settings = replace(env.app.state.settings, onebot_recovery_instances=frozenset())
        await _both(env)
        assert (await _change(env)).status_code == 200
        await _both(env)
        start = int(utcnow().timestamp())
        await asyncio.sleep(max(0, start + 1 - utcnow().timestamp()))
        new = _message(91, "new after resume") | {"time": int(utcnow().timestamp())}
        result = (await _send(env.client, new)).json()
        assert result["status"] == "saved"
        async with asyncio.timeout(6):
            while (await _state(env))["events"][0]["state"] != "projected":
                await asyncio.sleep(0.1)
        async with session_scope() as db:
            message = (await db.scalars(select(Message))).one()
            assert message.recovery_record_only and message.text == "new after resume"
            assert await db.scalar(select(func.count()).select_from(Turn)) == 0


async def test_ordinary_account_choice_and_deployment_lock_apply_to_api_and_worker(logged_in, monkeypatch):
    from ling import config
    from ling.infra.models import Window
    from ling.kernel.onebot_group_pilot import current_worker_source
    from tests.integration.conftest import publish_group_reply_delivery
    from tests.integration.test_onebot_loop import (
        GROUP,
        FakeOneBot,
        _bind,
        _event_body,
        _install,
        _post,
    )

    env = logged_in
    _install(env, FakeOneBot())
    await _bind(env)
    initial = (await _state(env))["participation"]
    assert initial == {"mode": "choice", "last": None}
    body = _event_body(message_type="group", group_id=int(GROUP), message_id=900,
                       message="今晚聊聊吗", raw_message="今晚聊聊吗")
    assert (await _post(env, body)).json()["decision"] == "deferred_attention"
    status = (await _state(env))["participation"]
    assert status["last"]["status"] == "waiting", status
    await publish_group_reply_delivery(env, enabled=False)
    assert (await _state(env))["participation"]["mode"] == "muted"
    async with session_scope() as db:
        window = await db.scalar(select(Window).where(Window.channel == "onebot"))
        assert window.origin_instance_id == "default"
        for instance in ("other", "default"):
            env.app.state.settings = replace(env.settings, onebot_intake_locked=frozenset({instance}))
            monkeypatch.setattr(config, "get_settings", lambda: env.app.state.settings)
            assert await current_worker_source(db, window, None) is (instance == "other")
    assert (await _state(env))["participation"]["mode"] == "locked"
    assert (await _post(env, body)).json()["reason"] == "bound_group_intake_paused"


@pytest.mark.parametrize("original,current", [(True, True), (False, True), (True, False), (False, False)])
async def test_poll_respects_admission_and_latest_group_access(logged_in, monkeypatch, original, current):
    from ling import config, worker
    from tests.integration.test_attention_reply_delivery import _TwinProfileRouter
    from tests.integration.test_onebot_loop import (
        GROUP,
        QQ_USER,
        FakeOneBot,
        _bind,
        _event_body,
        _install,
        _post,
    )

    env = logged_in
    fake = FakeOneBot()
    connector = _install(env, fake)
    await _bind(env)

    async def resolve(_window):
        return connector

    monkeypatch.setattr(worker, "_connector_for_window", resolve)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", _TwinProfileRouter())
    monkeypatch.setattr(worker, "get_settings", lambda: env.app.state.settings)
    monkeypatch.setattr(config, "get_settings", lambda: env.app.state.settings)

    def access(enabled):
        env.app.state.settings = replace(
            env.settings, access_mode="whitelist", access_groups=frozenset(),
            access_list=frozenset([QQ_USER]) if enabled else frozenset(),
        )

    access(original)
    event = _event_body(message_type="group", group_id=int(GROUP), message="继续看书吧", raw_message="继续看书吧")
    assert (await _post(env, event)).json()["decision"] == "deferred_attention"
    access(current)
    await worker.handle_attention_tick({})
    assert bool(fake.sent) == (original and current)


@pytest.mark.parametrize("reverse,prior,expected", [
    (True, None, True), (False, None, False), (True, False, False), (True, True, True),
])
async def test_paused_account_previews_actual_resume_policy(logged_in, monkeypatch, reverse, prior, expected):
    env = logged_in
    async with httpx.AsyncClient(transport=httpx.MockTransport(Probe().handler)) as adapter:
        _connector(env, adapter)
        await _bind(env, 0)
        env.app.state.settings = replace(env.app.state.settings, onebot_recovery_instances=frozenset())
        if prior is not None:
            async with session_scope() as db:
                await db.execute(update(OneBotRecoveryReceiver).values(intake_enabled=False, intake_live=prior))
        await _both(env)
        status = {"normal_group_verified": False, "current_binding": {"clients": 0}} if reverse else None
        for module in ("onebot", "onebot_intake"):
            monkeypatch.setattr(f"ling.api.routes.{module}.reverse_status", lambda *args: status)
        snapshot = await _state(env)
        assert snapshot["participation"]["mode"] == "paused"
        assert snapshot["intake"]["wants_live"] is expected
        assert (await _change(env)).status_code == 200
        await _both(env)
        current = await _state(env)
        assert current["intake"]["live"] is expected
        assert current["participation"]["mode"] in {"reconnect", "archive"}
