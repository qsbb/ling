"""Existing paired-host API + a local Android wire substitute; no personal device."""

from __future__ import annotations

import asyncio

import pytest
from connectors.desktop import qq_actions
from connectors.desktop.qq_android import host_binding
from connectors.onebot.connector import OneBotV11Connector
from connectors.onebot.settings import OneBotConfig
from connectors.sdk.qq_host import QQCompanion
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import DesktopDeviceRow, Operation, Window
from ling.kernel.channel_actions import KIND, _permit, binding, digest, set_grants
from tests.integration.test_desktop_tasks import linked as linked
from tests.integration.test_qq_client_capability_bridge import (
    ACCOUNT,
    APPLY,
    GRANT,
    GROUP,
    NAMESPACE,
    URL,
    seed,
)
from tests.integration.test_tools_turn_wiring import _bind_model
from tests.unit.test_qq_client_capability_android import synthetic_host

pytestmark = pytest.mark.w0_web


async def test_old_windows_permission_is_not_a_new_phone_permission_and_only_matching_phone_can_claim(
    linked, logged_in, monkeypatch
):
    owner, companion = linked
    win = await seed(logged_in.settings)
    await _bind_model(logged_in, enabled=True)
    connector = OneBotV11Connector(OneBotConfig(instance_id=NAMESPACE, self_id=ACCOUNT))
    monkeypatch.setattr(qq_actions, "get_settings", lambda: logged_in.settings)
    async with session_scope() as db:
        await set_grants(
            db,
            actor=win.actor_id,
            window_id=win.id,
            revision=0,
            tools=["qq_membership_apply"],
            target_window_id=win.id,
        )
        win = await db.get(Window, win.id)
        db.add(
            Operation(
                id="op_android",
                actor_id=win.actor_id,
                subject_id=win.subject_id,
                kind=KIND,
                state="dispatching",
                payload={
                    "tool": "qq_membership_apply",
                    "source": win.id,
                    "target": win.id,
                    "binding": binding(win),
                    "permit": _permit(logged_in.settings, win.id, win.id),
                    "revision": 1,
                    "digest": digest(
                        ["qq_membership_apply", binding(win), {"group_number": GROUP}]
                    ),
                },
            )
        )
    context = dict(window=win, connector=connector, subject_id=win.subject_id, receiver=ACCOUNT)
    assert (await owner.put(URL + "/grant", json=GRANT)).status_code == 200
    async with session_scope() as db:
        device = await db.scalar(
            select(DesktopDeviceRow).where(DesktopDeviceRow.actor_id == win.actor_id)
        )
        device.qq_grant = {
            k: v for k, v in device.qq_grant.items() if k not in {"client_kind", "host_binding"}
        }
    assert (await owner.get(URL + "/grant")).json()["grant"]["client_kind"] == "windows_uia"
    with synthetic_host() as (dev, native):
        dev.group = GROUP  # the authorized synthetic card (the unit fixture uses a different group)
        sdk = QQCompanion(companion, native)
        assert not await sdk.tick() and not await qq_actions.available_client_actions(**context)
        correct = host_binding(native.p)
        assert (
            await owner.put(
                URL + "/grant",
                json={**GRANT, "client_kind": "android_uiautomator2", "host_binding": correct},
            )
        ).status_code == 200
        assert not await sdk.tick()
        assert await qq_actions.available_client_actions(**context) == {APPLY}
        run = asyncio.create_task(
            qq_actions.apply_to_group(**context, group_number=GROUP, operation_id="op_android")
        )
        for _ in range(30):
            async with session_scope() as db:
                device = await db.get(DesktopDeviceRow, win.actor_id)
                if (device.qq_grant.get("job") or {}).get("state") == "offered":
                    break
            await asyncio.sleep(0.03)
        for wrong in [
            {"receiver": ACCOUNT, "capabilities": [APPLY]},
            {
                "receiver": ACCOUNT,
                "capabilities": [APPLY],
                "client_kind": "android_uiautomator2",
                "host_binding": "b" * 64,
            },
        ]:
            assert (await companion.post(URL + "/companion/poll", json=wrong)).json() == {
                "task": None
            }
        assert await sdk.tick()
        out = await run
        assert (
            out["status"] == "submitted"
            and dev.clicks == 1
            and out["evidence_ref"].startswith("qqr_")
        )
        assert not await sdk.tick()
