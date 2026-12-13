"""Same instance and group number can have two receiving accounts after a change."""

from dataclasses import replace

import pytest
from connectors.onebot.connector import OneBotV11Connector

from ling.domains.conversation.service import PLATFORM_MESSAGE_ID_SCOPE
from ling.infra.db import session_scope
from ling.infra.models import IdempotencyKey, Message, Window
from ling.infra.platform_messages import platform_message_retracted
from ling.kernel.inbound_intake import process_inbound_payload
from ling.settings.connector_instances import ConnectorInstanceService
from tests.integration.test_session_contact_availability import CFG, GROUP, _decrease

pytestmark = pytest.mark.w0_web
FIRST = "10001"
SECOND = "10002"


@pytest.mark.parametrize("kind", ["group_recall", "group_decrease"])
async def test_receiver_bound_notices_are_independent_and_cannot_be_redirected(logged_in, kind):
    async def receive(bot, asserted, mid=9876):
        peer = OneBotV11Connector(replace(CFG, self_id=bot))
        data = _decrease(sub_type="kick_me", user_id=asserted)
        data.update(self_id=int(asserted), notice_type=kind, message_id=mid)
        if kind == "group_recall":
            data.update(user_id=100200300)
        return await process_inbound_payload(logged_in.app, peer, data, trusted_instance_key=("onebot", "default"))

    async with session_scope() as db:
        await ConnectorInstanceService(db).ensure_default(scope="onebot")
        for account in [FIRST, SECOND]:
            db.add(Window(
                id="window-" + account, actor_id=logged_in.settings.actor_id, subject_id=logged_in.subject_id,
                persona_id=logged_in.settings.persona_id, title=f"{CFG.instance_id}:group:{GROUP}",
                channel="onebot", origin_status="known", origin_scope="onebot", origin_instance_id="default",
                platform_account_ref=account, visibility="group_scope",
            ))
            await db.flush()
            db.add(Message(
                id="msg-" + account, window_id="window-" + account, role="user", text="同号消息", sequence=1,
            ))
            db.add(IdempotencyKey(
                id="key-" + account, scope=PLATFORM_MESSAGE_ID_SCOPE, key="msg-" + account, result_ref="9876",
            ))

    async def changed():
        async with session_scope() as db:
            return {
                account for account in (FIRST, SECOND)
                if ((await db.get_one(Message, "msg-" + account)).retracted_at is not None
                    if kind == "group_recall" else
                    (await db.get_one(Window, "window-" + account)).contact_unavailable_reason is not None)
            }

    if kind == "group_recall":
        # An early withdrawal must also block a quote with no stored Message yet.
        await receive(FIRST, FIRST, mid=7788)
        async with session_scope() as db:
            for account in (FIRST, SECOND):
                assert await platform_message_retracted(
                    db, window_id="window-" + account, platform_id="7788",
                    recall_key=f"{CFG.instance_id}:recall:7788", recall_scopes=["connector:onebot:default:recall"],
                ) is (account == FIRST)
    async with session_scope() as db:
        (await db.get_one(Window, "window-" + SECOND)).title = "未匹配的目标"
    await receive("", FIRST)
    assert await changed() == set()
    async with session_scope() as db:
        (await db.get_one(Window, "window-" + SECOND)).title = f"{CFG.instance_id}:group:{GROUP}"
    if kind == "group_recall":
        async with session_scope() as db:
            scope = "connector:onebot:default:recall"
            assert not await platform_message_retracted(
                db, window_id="window-" + FIRST, platform_id="9876",
                recall_key=f"{CFG.instance_id}:recall:9876", recall_scopes=[scope],
            )
            legacy = f"{CFG.instance_id}:recall:6677"
            db.add(IdempotencyKey(id="earlier", scope=scope, key=legacy))
            await db.flush()
            assert await platform_message_retracted(
                db, window_id="window-" + FIRST, platform_id="6677",
                recall_key=legacy, recall_scopes=[scope],
            )
    await receive(FIRST, SECOND)
    assert await changed() == set()
    await receive(SECOND, SECOND)
    assert await changed() == {SECOND}
    assert (await receive(SECOND, SECOND)).get("duplicate")
    await receive(FIRST, FIRST)
    assert await changed() == {FIRST, SECOND}
