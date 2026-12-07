from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from ling.domains.conversation.platform_window import resolve_platform_window
from ling.domains.conversation.service import ConversationService
from ling.domains.memory.astrbot_import import _ensure_group_window
from ling.infra.db import session_scope
from ling.infra.models import ConnectorInstance, IdempotencyKey, Message, Window
from ling.infra.security import new_id
from tests.integration.test_onebot_loop import CFG, FakeOneBot, _install

pytestmark = pytest.mark.w0_web


def _common(env):
    return dict(actor_id=env.settings.actor_id, persona_id=env.settings.persona_id, subject_id=env.subject_id)


async def _route(env, *, account, namespaces=("onebot-loop", "default"), group="97888"):
    ref, instance = namespaces
    async with session_scope() as db:
        window, created = await resolve_platform_window(
            db, **_common(env), channel="onebot", reference=f"{ref}:group:{group}",
            account=account, instance_key=("onebot", instance),
        )
        return window.id, created


async def _install_slots():
    async with session_scope() as db:
        for name in ("default", "other"):
            if await db.get(ConnectorInstance, ("onebot", name)) is None:
                db.add(ConnectorInstance(scope="onebot", instance_id=name,
                                         display_name=f"fixture-{name}", enabled=True))


async def test_confirmed_import_and_live_ingress_converge_under_concurrency(logged_in):
    await _install_slots()
    env = logged_in
    bot = str(CFG.self_id)
    target = SimpleNamespace(
        actor_id=env.settings.actor_id, persona_id=env.settings.persona_id, instance_id=CFG.instance_id,
        destination=SimpleNamespace(subject_id=env.subject_id, bot_qq=bot),
    )

    async def imported():
        async with session_scope() as db:
            return await _ensure_group_window(db, target=target, record=SimpleNamespace(group_id="97888"))

    imported_id, (live_id, _) = await asyncio.gather(imported(), _route(env, account=bot))
    assert imported_id == live_id
    same_id, created = await _route(env, account=bot, namespaces=("new-socket", "other"))
    assert same_id == live_id and not created
    another_id, created = await _route(env, account="10002")
    assert another_id != live_id and created
    async with session_scope() as db:
        records = list(await db.scalars(select(Window).where(Window.platform_identity.is_not(None))))
        assert len(records) == 2
        current = await db.get(Window, live_id)
        assert current.connector_window_ref == "new-socket:group:97888"
        assert current.origin_instance_id == "other"


async def test_verified_legacy_history_groups_without_moving_rows(logged_in):
    await _install_slots()
    env = logged_in
    _install(env, FakeOneBot())
    bot = str(CFG.self_id)
    async with session_scope() as db:
        windows = []
        for number, proof in enumerate((bot, bot, None, "10002"), 1):
            window = Window(
                id=new_id("win"), **_common(env), channel="onebot",
                visibility="group_scope", connector_window_ref=f"old-{number}:group:97888",
                title=f"同一个名称-{number}", origin_status="unknown",
            )
            db.add(window)
            await db.flush()
            msg = await ConversationService(db, actor_id=env.settings.actor_id).add_message(
                window.id, role="user", text=f"旧 {number}",
            )
            if proof:
                db.add(IdempotencyKey(
                    id=new_id("idem"), scope="onebot_view_source", key=msg.message_id,
                    result_ref=f"{proof}:{number}::1005000",
                ))
            windows.append((window.id, msg.message_id))
    current_id, created = await _route(env, account=bot)
    assert current_id == windows[0][0] and not created
    async with session_scope() as db:
        for index, (sid, mid) in enumerate(windows):
            message = await db.get(Message, mid)
            assert message.window_id == sid
            window = await db.get(Window, sid)
            assert window.historical_parent_id == (current_id if index == 1 else None)
    listed = (await env.client.get("/v1/sessions")).json()["sessions"]
    group = {record["session_id"]: record for record in listed}
    assert group[current_id]["historical_session_ids"] == [windows[1][0]]
    assert windows[1][0] not in group and windows[2][0] in group and windows[3][0] in group
    old_id = windows[1][0]
    detail = (await env.client.get(f"/v1/sessions/{old_id}")).json()
    assert detail["current_session_id"] == current_id
    messages = (await env.client.get(f"/v1/sessions/{old_id}/messages")).json()["messages"]
    assert [message["message_id"] for message in messages] == [windows[1][1]]
