"""Internal group polling can open a past question without broadening the QQ view."""
from __future__ import annotations

import pytest

from ling.contracts.v1 import InteractionEnvelope
from ling.domains.attention.service import MAX_BATCH
from ling.infra.models import IdempotencyKey, Message, MessageAttachment, Window, utcnow
from ling.infra.platform_messages import PLATFORM_MESSAGE_ID_SCOPE
from ling.kernel.qq_viewport import QQViewport, record_view_source

pytestmark = pytest.mark.asyncio
RECEIVER = "100200300"
SENDER = "100200301"
INSTANCE = "test-view"


def _window(key, *, private=False):
    return Window(
        id=key, actor_id="actor", persona_id="role", subject_id="speaker", channel="onebot",
        visibility="subject_private" if private else "group_scope", platform_account_ref=RECEIVER,
        connector_window_ref=f"{INSTANCE}:private:{SENDER}" if private else f"{INSTANCE}:group:{key}",
    )


async def _post(db, win, seq, *, receiver=RECEIVER, proven=True):
    local, platform = f"local-{win.id}-{seq}", str(91000 + seq)
    message = Message(
        id=local, window_id=win.id, sequence=seq, sender_subject_id="speaker", role="user",
        attention_state="unseen", text=f"第 {seq} 个问题",
    )
    db.add(message)
    db.add(IdempotencyKey(id="map-" + local, scope=PLATFORM_MESSAGE_ID_SCOPE, key=local, result_ref=platform))
    if proven:
        await record_view_source(db, local, InteractionEnvelope(
            connector_instance=INSTANCE, window_ref=win.platform_reference,
            external_event_id=f"{receiver}:{platform}", receiver_account_ref=receiver, account_ref=SENDER,
        ))
    return message


def _view(win):
    return QQViewport(win.id, win.actor_id, INSTANCE, RECEIVER)


async def test_preselection_limits_navigation_and_old_handles_but_not_arrival_checks(postgres_session_factory):
    async with postgres_session_factory() as db:
        group = _window("100200322")
        db.add(group)
        await db.flush()
        first, second = [await _post(db, group, n) for n in (1, 2)]
        await db.flush()
        for msg in (first, second):
            db.add(MessageAttachment(
                id="photo-" + msg.id, window_id=group.id, actor_id=group.actor_id, message_id=msg.id,
                kind="image", ordinal=0, platform_ref={"instance": INSTANCE, "receiver": RECEIVER},
            ))
        await db.flush()
        view = _view(group)
        await view.navigate(db)
        assert await view.target(db, "91002", 1)
        view.batch_sources = frozenset({first.id})
        assert await view.target(db, "91001", 1)
        assert await view.target(db, "91002", 1) is None
        latest = await view.navigate(db, "latest")
        assert [row["message_id"] for row in latest["messages"]] == ["91001"]
        fresh = await _post(db, group, 3)
        await db.flush()
        assert await view.newer_group_inputs(db, through=2) == {fresh.id}


async def test_backfilled_quote_is_readable_but_only_a_new_arrival_interrupts_delivery(postgres_session_factory):
    from ling.kernel.group_arrivals import inputs_current

    async with postgres_session_factory() as db:
        group = _window("100200321")
        db.add(group)
        await db.flush()
        question = await _post(db, group, 1)
        await db.flush()
        view = _view(group)
        await view.navigate(db, anchor_id=question.id)
        through = view.page_end_sequence
        assert through == 1
        old = await _post(db, group, 2)
        old.text = "[file]"
        old.attention_state = "seen"
        old.handled_reason = "quoted_file_backfill"
        await db.flush()
        quoted = await _view(group).navigate(db, anchor_id=old.id)
        assert quoted["messages"][-1]["text"] == old.text
        assert await view.newer_group_inputs(db, through) == set()
        for boundary in (through, 0):
            assert await inputs_current(db, group.id, through=boundary, admitted=(question.id,), browse=None)

        fresh = await _post(db, group, 3)
        fresh.text = old.text
        fresh.attention_state = "seen"
        await db.flush()
        assert await view.newer_group_inputs(db, through) == {fresh.id}
        for boundary in (through, 0):
            assert not await inputs_current(db, group.id, through=boundary, admitted=(question.id,), browse=None)


async def test_first_page_ends_at_poll_target_even_after_a_full_screen_of_new_arrivals(postgres_session_factory):
    async with postgres_session_factory() as db:
        group = _window("100200310")
        db.add(group)
        await db.flush()
        reader = _view(group)
        batch = [await _post(db, group, n + 1) for n in range(MAX_BATCH)]
        target = batch[-1]
        later = [await _post(db, group, MAX_BATCH + n + 1) for n in range(reader.size)]
        await db.flush()

        initial = await reader.navigate(db, anchor_id=target.id)
        assert initial["has_newer"] and initial["has_older"]
        assert [r["text"] for r in initial["messages"]] == [m.text for m in batch[-reader.size:]]
        shown = {m.id for m in batch[-reader.size:]}
        assert reader.seen_message_ids == shown
        assert all(m.seen_at is None and m.attention_state == "unseen" for m in [*batch, *later])
        assert (await reader.navigate(db, anchor_id=batch[0].id))["state"] == "unavailable"
        assert reader.seen_message_ids == shown
        assert (await reader.navigate(db, "current"))["messages"] == initial["messages"]
        assert (await reader.navigate(db, "down"))["messages"][-1]["text"] == later[-2].text
        latest = await reader.navigate(db, "latest")
        assert [r["text"] for r in latest["messages"]] == [m.text for m in later]
        assert latest == await _view(group).navigate(db)

        # A single old pending message remains reachable after the newer page was read.
        oldest = _view(group)
        page = await oldest.navigate(db, anchor_id=batch[0].id)
        assert [m["text"] for m in page["messages"]] == [batch[0].text]
        assert oldest.seen_message_ids == {batch[0].id}
        assert page["has_newer"] and not page["has_older"]


async def test_anchor_cannot_fall_back_to_unrelated_messages_or_open_a_private_page(postgres_session_factory):
    async with postgres_session_factory() as db:
        group, other, private = _window("100200320"), _window("100200321"), _window("100200322", private=True)
        db.add_all([group, other, private])
        await db.flush()
        visible = await _post(db, group, 1)
        withdrawn = await _post(db, group, 2)
        withdrawn.retracted_at = utcnow()
        unverified = await _post(db, group, 3, proven=False)
        other_receiver = await _post(db, group, 4, receiver="100200399")
        outside = await _post(db, other, 5)
        dm = await _post(db, private, 6)
        await db.flush()
        for key in [withdrawn.id, unverified.id, other_receiver.id, outside.id, dm.id, "", "91001"]:
            view = _view(group)
            assert await view.navigate(db, anchor_id=key) == {"state": "unavailable", "messages": []}
            assert not view.seen_message_ids
        assert (await _view(group).navigate(db, anchor_id=visible.id))["messages"][0]["text"] == visible.text
        reader = _view(private)
        assert (await reader.navigate(db, anchor_id=dm.id))["state"] == "unavailable"
        assert not reader.seen_message_ids
        assert (await reader.navigate(db))["messages"][0]["text"] == dm.text


@pytest.mark.parametrize("tokens", [None, 4096, 32768])
async def test_initial_screen_uses_model_capacity_instead_of_the_paging_tool_limit(
    postgres_session_factory, monkeypatch, tokens,
):
    from types import SimpleNamespace

    from ling.kernel.qq_browse import QQBrowse
    from ling.models.request_limits import estimate_input_tokens, input_capacity
    from tests.integration.conftest import dialogue_config

    monkeypatch.setattr("ling.kernel.qq_browse.session_scope", postgres_session_factory)
    async with postgres_session_factory() as db:
        group = _window("100200312")
        db.add(group)
        await db.flush()
        rows = [await _post(db, group, seq) for seq in range(1, 10)]
        for row in rows:
            row.text += "站牌更换 <&>。" * 100
        await db.commit()
        config = dialogue_config(tokens)
        reader = QQBrowse(group, RECEIVER, SimpleNamespace(instance_id=INSTANCE), None, config)
        reader.poll_target = rows[-2].id
        initial = await reader.initial()
        assert rows[-1].text[:6] not in initial[0].content
        assert rows[-2].text[:6] in initial[0].content
        shown = {row.id for row in rows if row.text[:6] in initial[0].content}
        assert reader.viewport.seen_message_ids == shown
        available, _ = input_capacity(config.providers["p"], "m")
        if available:
            assert estimate_input_tokens(initial) <= available
        if tokens == 4096:
            assert 0 < len(shown) < 8
        else:
            assert len(shown) == 8


@pytest.mark.parametrize("tokens", [None, 4096, 32768])
async def test_new_messages_while_deciding_use_remaining_model_room(postgres_session_factory, monkeypatch, tokens):
    from types import SimpleNamespace

    from ling.kernel.qq_browse import QQBrowse
    from ling.models.request_limits import estimate_input_tokens, input_capacity
    from ling.ports.model import ModelError
    from tests.integration.conftest import dialogue_config

    monkeypatch.setattr("ling.kernel.qq_browse.session_scope", postgres_session_factory)
    async with postgres_session_factory() as db:
        group = _window("100200313")
        db.add(group)
        await db.flush()
        opening = await _post(db, group, 1)
        await db.commit()
        config = dialogue_config(tokens)
        reader = QQBrowse(group, RECEIVER, SimpleNamespace(instance_id=INSTANCE), None, config)
        reader.poll_target = opening.id
        intro = await reader.initial()
        later = [await _post(db, group, seq) for seq in range(2, 10)]
        for row in later:
            row.text += "更正，换到新楼。" * 155
        await db.commit()
        sources = set()
        if tokens == 4096:
            with pytest.raises(ModelError, match="保留新消息"):
                await reader.refresh_group(sources, intro)
            assert not sources and reader.viewport.seen_message_ids == {opening.id}
            assert not await reader.group_inputs_current()
        else:
            update = await reader.refresh_group(sources, intro)
            assert update and all(row.text in update.content for row in later)
            assert sources == {f"message:{m.id}" for m in later}
            available, _ = input_capacity(config.providers["p"], "m")
            if available:
                assert estimate_input_tokens([*intro, update]) <= available
            assert await reader.group_inputs_current()


async def test_encoded_page_only_records_shown_rows_and_always_advances(postgres_session_factory, monkeypatch):
    import json
    from types import SimpleNamespace

    from ling.kernel.qq_browse import _VIEW, QQBrowse

    monkeypatch.setattr("ling.kernel.qq_browse.session_scope", postgres_session_factory)

    async with postgres_session_factory() as db:
        group = _window("100200311")
        db.add(group)
        await db.flush()
        rows = [await _post(db, group, n + 1) for n in range(16)]
        for n, row in enumerate(rows):
            row.text = f"开头{n}" + '"' * (4500 if n == 4 else 480) + f"结尾{n}"
        await db.commit()
        reader = QQBrowse(group, RECEIVER, SimpleNamespace(instance_id=INSTANCE), None, None)
        shown = set()
        for step in range(len(rows)):
            raw = await reader.navigate({"action": "up" if step else "current"})
            view = json.loads(raw)
            page = view["messages"]
            assert len(raw) <= _VIEW.model_result_chars or len(page) == 1
            previous = len(shown)
            for entry in page:
                n = int(entry["message_id"]) - 91001
                assert entry["text"] == rows[n].text
                shown.add(rows[n].id)
            assert len(shown) > previous
            assert reader.viewport.seen_message_ids == shown
            if not view["has_older"]:
                break
        assert len(shown) == len(rows)
