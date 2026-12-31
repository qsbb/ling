"""The in-process registration catalogue must be safe to inspect without starting anything."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ling import worker
from ling.kernel.connector_runtime import ConnectorRuntime, SwapPlan


async def test_registration_conflict_preserves_first_owner(monkeypatch):
    monkeypatch.setattr(worker, "HANDLERS", {})
    first, second = AsyncMock(), AsyncMock()
    worker.handler("example.event")(first)
    worker.handler("example.event")(first)
    with pytest.raises(ValueError, match="example.event"):
        worker.handler("example.event")(second)
    await worker.HANDLERS["example.event"]({})
    first.assert_awaited_once()
    second.assert_not_called()


async def test_factory_conflict_and_config_replacement():
    runtime = ConnectorRuntime(SimpleNamespace(state=SimpleNamespace()))
    started = AsyncMock(return_value={})
    original = AsyncMock(return_value=SwapPlan(stops=(), start=started))
    other = AsyncMock()
    runtime.register_factory("qqbot", original)
    runtime.register_factory("qqbot", original)
    with pytest.raises(ValueError, match="qqbot"):
        runtime.register_factory("qqbot", other)
    runtime.register("onebot", other, instance_id="another")
    with pytest.raises(ValueError, match="onebot.*another"):
        runtime.register("onebot", original, instance_id="another")
    assert not original.called and not other.called
    for revision in ("first", "next"):
        outcome = await runtime.apply("qqbot", values={"revision": revision}, operation_id=revision)
        assert outcome.ok
    assert runtime.snapshot("qqbot") == {"revision": "next"}
    assert started.await_count == 2 and not other.called


async def test_settings_only_and_missing_connection_factory_are_distinct():
    runtime = ConnectorRuntime(SimpleNamespace(state=SimpleNamespace()))
    for scope in ("onebot", "qqbot", "new_protocol"):
        outcome = await runtime.apply(scope, values={}, operation_id="update")
        assert not outcome.ok and outcome.error_code == "missing_factory"
    assert (await runtime.apply("access", values={"private": "hidden"}, operation_id="update")).ok
    assert runtime.snapshot("access") == {"private": "hidden"}
    factory = AsyncMock()
    runtime.register_factory("onebot", factory)
    assert runtime.registration_status() == {
        "access": "settings", "onebot": "factory", "qqbot": "missing",
    }
    factory.assert_not_called()
    assert "hidden" not in str(runtime.registration_status())


def test_worker_manifest_reports_actual_bindings_and_guards_miswiring(monkeypatch):
    snapshot = worker.dispatch_manifest()
    assert snapshot["life.plan"] == ("manual",)
    assert snapshot["life.wake_reflection"] == ("outbox",)
    assert worker.HANDLERS["life.wake_reflection"] is worker.handle_wake_reflection
    assert snapshot["desktop.activity.decide"] == ("legacy",)
    assert snapshot["schedule.observation-replan"] == ("periodic", "outbox")
    assert snapshot["media.video.read"] == ("media",)
    snapshot.clear()
    assert worker.dispatch_manifest()
    with monkeypatch.context() as patch:
        patch.delitem(worker.HANDLERS, "memory.extract")
        with pytest.raises(ValueError, match="memory.extract"):
            worker.dispatch_manifest()
    with monkeypatch.context() as patch:
        patch.setitem(worker.HANDLERS, "missing.trigger", AsyncMock())
        with pytest.raises(ValueError, match="missing.trigger"):
            worker.dispatch_manifest()
    job = worker.PERIODIC_JOBS[0]
    with monkeypatch.context() as patch:
        patch.setattr(worker, "PERIODIC_JOBS", [*worker.PERIODIC_JOBS, job])
        with pytest.raises(ValueError, match=job.topic):
            worker.dispatch_manifest()
    with monkeypatch.context() as patch:
        patch.setitem(worker.HANDLERS, job.topic, AsyncMock())
        with pytest.raises(ValueError, match=job.topic):
            worker.dispatch_manifest()
    with monkeypatch.context() as patch:
        patch.setattr(worker, "MEDIA_EXCLUDED_FROM_MAIN_WORKER", frozenset())
        with pytest.raises(ValueError, match="media.video.read"):
            worker.dispatch_manifest()
    with monkeypatch.context() as patch:
        patch.setattr(worker, "LEGACY_MANUAL_TOPICS", worker.LEGACY_MANUAL_TOPICS | {"memory.archive"})
        with pytest.raises(ValueError, match="memory.archive"):
            worker.dispatch_manifest()
    assert snapshot == {}
    assert worker.dispatch_manifest()["proactive.scheduled"] == ("periodic", "outbox")
