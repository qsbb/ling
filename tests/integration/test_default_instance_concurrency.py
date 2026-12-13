"""Exercise default-instance creation with two database transactions."""

import asyncio

import pytest
from sqlalchemy import text

from ling.infra.db import get_session_factory, session_scope
from ling.infra.models import ConnectorInstance, InstanceDialogueOverride
from ling.settings.connector_instances import ConnectorInstanceError, ConnectorInstanceService

pytestmark = pytest.mark.usefixtures("logged_in")


@pytest.mark.parametrize("commit_first", [True, False], ids=["winner-commits", "winner-rolls-back"])
async def test_default_creator_waits_for_competing_transaction(commit_first: bool) -> None:
    factory = get_session_factory()
    key = ("qqbot", "default")
    async with factory() as first, factory() as second:
        assert await first.get(ConnectorInstance, key) is None
        winner = await ConnectorInstanceService(first).ensure_default(scope="qqbot")
        winner.display_name = "自定义名称"
        winner.enabled = False
        await first.flush()

        # In a caller's transaction an earlier write must survive a lost creation race.
        service = ConnectorInstanceService(second)
        await service.create(scope="qqbot", instance_id="other", display_name="保留项")
        pid = await second.scalar(text("SELECT pg_backend_pid()"))
        waiter = asyncio.create_task(service.ensure_default(scope="qqbot"))
        try:
            async with asyncio.timeout(10):
                while not await first.scalar(
                    text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": pid}
                ):
                    assert not waiter.done(), "未观察到第二个事务等待第一个事务"
                    await asyncio.sleep(0.01)
                if commit_first:
                    await first.commit()
                else:
                    await first.rollback()
                resolved = await waiter
        finally:
            if not waiter.done():
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)

        assert (resolved.scope, resolved.instance_id) == key
        assert resolved.display_name == ("自定义名称" if commit_first else "default")
        assert resolved.enabled is (not commit_first)
        assert await service.ensure_default(scope="qqbot") is resolved
        assert await second.get(ConnectorInstance, ("qqbot", "other")) is not None
        async with factory() as observer:
            assert await observer.get(ConnectorInstance, ("qqbot", "other")) is None
            assert (await observer.get(ConnectorInstance, key) is not None) is commit_first
        await second.rollback()

    async with factory() as observer:
        assert await observer.get(ConnectorInstance, ("qqbot", "other")) is None
        assert (await observer.get(ConnectorInstance, key) is not None) is commit_first


async def test_default_display_name_conflict_does_not_adopt_another_instance() -> None:
    async with get_session_factory()() as db:
        service = ConnectorInstanceService(db)
        other = await service.create(scope="qqbot", instance_id="other", display_name="default")
        with pytest.raises(ConnectorInstanceError) as error:
            await service.ensure_default(scope="qqbot")
        assert error.value.code == "duplicate_display_name"
        assert error.value.status_code == 409 and error.value.name == "display_name"
        assert await db.get(ConnectorInstance, ("qqbot", "default")) is None
        assert await db.get(ConnectorInstance, ("qqbot", "other")) is other
        assert (await service.ensure_default(scope="onebot")).scope == "onebot"


async def test_default_policy_save_reports_duplicate_name_and_keeps_existing_instance(logged_in):
    async with session_scope() as db:
        await ConnectorInstanceService(db).create(
            scope="onebot", instance_id="other", display_name="default",
        )
    url = "/v1/settings/connectors/onebot/instances/default/dialogue-policy"
    headers = {"Origin": "http://testserver"}
    body = {"set": {"private_may_stay_silent": False}, "clear": []}
    preview = await logged_in.client.post(f"{url}/preview", json=body, headers=headers)
    assert preview.status_code == 200, preview.text
    response = await logged_in.client.put(
        url, json={**body, "preview_token": preview.json()["preview_token"]}, headers=headers,
    )
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "conflict" and error["detail"] == "duplicate_display_name"
    assert error["field"] == "display_name"
    async with session_scope() as db:
        assert await db.get(ConnectorInstance, ("onebot", "default")) is None
        other = await db.get_one(ConnectorInstance, ("onebot", "other"))
        assert other.display_name == "default"
        assert await db.get(InstanceDialogueOverride, ("onebot", "default")) is None
        assert await db.get(InstanceDialogueOverride, ("onebot", "other")) is None
