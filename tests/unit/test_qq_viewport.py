"""Turn-local scrolling, quote edges and real scoped object IDs against PostgreSQL."""
import pytest

from ling.contracts.v1 import InteractionEnvelope
from ling.infra.models import IdempotencyKey, Message, MessageAttachment, Window, utcnow
from ling.infra.platform_messages import PLATFORM_MESSAGE_ID_SCOPE
from ling.kernel.qq_viewport import QQViewport, record_view_source


@pytest.mark.asyncio
async def test_scroll_to_quote_return_and_newer_without_crossing_account(postgres_session_factory):
    async with postgres_session_factory() as db:
        win = Window(id="current", actor_id="ling", persona_id="persona", subject_id="group-owner",
                     channel="onebot", title="onebot-loop:group:66", visibility="group_scope")
        db.add(win)
        await db.flush()

        async def put(seq, receiver="12345", quote=None, item=False):
            mid, lid = str(7000 + seq), "local-" + str(seq)
            row = Message(id=lid, window_id=win.id, sequence=seq, sender_subject_id="s", role="user",
                          attention_state="unseen", text=f"图 {seq} https://example.test/?key=PRIVATE")
            db.add(row)
            await db.flush()
            db.add(IdempotencyKey(id="map-" + lid, scope=PLATFORM_MESSAGE_ID_SCOPE, key=lid, result_ref=mid))
            ev = InteractionEnvelope(connector_instance="onebot-loop", window_ref=win.title,
                                     external_event_id=f"{receiver}:{mid}", receiver_account_ref=receiver,
                                     account_ref="003", sender_name="可变：名片", reply_to=quote)
            await record_view_source(db, lid, ev)
            if item:
                db.add(MessageAttachment(id="item-" + lid, message_id=lid, actor_id="ling", window_id=win.id,
                                         ordinal=0, kind="file", display_name="同名.md",
                                         platform_ref={"receiver": receiver, "instance": "onebot-loop"}))
            await db.flush()
            return row
        m1 = await put(1, item=True)
        await put(2)
        await put(3, receiver="6789")
        await put(4, item=True)
        await put(5, quote="7001")
        await db.commit()

        v = QQViewport(win.id, "ling", "onebot-loop", "12345", page_size=2)
        here = await v.navigate(db)
        assert [m["message_id"] for m in here["messages"]] == ["7004", "7005"]
        assert here["has_older"] and not here["has_newer"]
        assert here["messages"][0]["sender"] == "可变：名片"
        assert here["messages"][0]["sender_account"] == "003"
        assert here["messages"][0]["unread"] is True
        assert "PRIVATE" not in str(here) and "[链接：example.test]" in str(here)
        assert v.seen_message_ids == {"local-4", "local-5"}
        assert await v.target(db, "7001", 1) is None  # cannot guess hidden objects
        assert (await v.navigate(db, "quote", "7004"))["state"] == "unavailable"
        old = await v.navigate(db, "quote", "7005")
        assert [m["message_id"] for m in old["messages"]] == ["7001", "7002"]
        assert (await v.target(db, "7001", 1))[1].id == "item-local-1"
        await put(6)
        back = await v.navigate(db, "back")
        assert [m["message_id"] for m in back["messages"]] == ["7004", "7005"]
        assert back["has_newer"]
        assert [m["message_id"] for m in (await v.navigate(db, "up"))["messages"]] == ["7002", "7004"]
        assert [m["message_id"] for m in (await v.navigate(db, "down"))["messages"]] == ["7004", "7005"]
        assert [m["message_id"] for m in (await v.navigate(db, "latest"))["messages"]] == ["7005", "7006"]
        assert "local-3" not in v.seen_message_ids
        # A previous capability becomes invalid on withdrawal, even when the old QQ ID still exists.
        m1.retracted_at = utcnow()
        await db.flush()
        assert await v.target(db, "7001", 1) is None
        assert (await v.navigate(db, "quote", "7005"))["state"] == "unavailable"
        assert (await QQViewport(win.id, "other", "onebot-loop", "12345").navigate(db))["messages"] == []


@pytest.mark.asyncio
async def test_old_scoped_attachment_not_proof_for_adjacent_unbound_text(postgres_session_factory):
    async with postgres_session_factory() as db:
        window = Window(id="old", actor_id="ling", persona_id="persona", subject_id="group-owner",
                        channel="onebot", title="onebot-loop:group:66", visibility="group_scope")
        db.add(window)
        await db.flush()
        for n in [1, 2, 3]:
            db.add(Message(id=f"m{n}", window_id=window.id, sequence=n, role="user", text=f"old {n}"))
            await db.flush()
            db.add(IdempotencyKey(id=f"map{n}", scope=PLATFORM_MESSAGE_ID_SCOPE, key=f"m{n}", result_ref=str(n)))
        # Two old files from two different bound receivers. The unlabelled adjacent plain row is not evidence.
        for n, who in [(1,"123"),(3,"678")]:
            db.add(MessageAttachment(id=f"f{n}", message_id=f"m{n}", actor_id="ling", window_id=window.id,
                                     ordinal=0, kind="file", display_name="same.md",
                                     platform_ref={"receiver": who, "instance":"onebot-loop"}))
        await db.flush()
        v = QQViewport("old", "ling", "onebot-loop", "123")
        result = await v.navigate(db)
        assert [m["message_id"] for m in result["messages"]] == ["1"]
        assert (await v.target(db, "1", 1))[1].id == "f1"
        assert await v.target(db, "3", 1) is None
