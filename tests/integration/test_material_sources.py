"""Current evidence, private background, speakable hints and the precise originating DM."""

from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.domains.agenda.observation_sources import (
    observation_dependencies,
    observation_dependencies_current,
    read_observation,
)
from ling.domains.intent.service import IntentService
from ling.domains.persona.living_state import LIVING_STATE_FILENAME, LivingStateStore
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, Message, Subject, Window, utcnow
from ling.kernel.context import ContextCompiler
from ling.kernel.materials import ChatScope, MaterialReader
from tests.integration.test_audience_snapshot import _window
from tests.integration.test_material_evidence import _request
from tests.integration.test_material_presence import chat_input
from tests.integration.test_self_timeline import _completed_activity
from tests.integration.test_unsent_draft_outcomes import THOUGHT, _draft
from tests.integration.test_work import Model, advance, post

pytestmark = pytest.mark.w0_web


async def test_only_the_estimate_can_move_in_an_autonomous_state_reference(logged_in):
    settings = logged_in.settings
    state = LivingStateStore(settings.data_dir / LIVING_STATE_FILENAME)
    state.update(settings.actor_id, mood_label="盼着晴天", mood_source="owner",
                 social_battery=0.81, battery_source="estimated")
    q = _request(logged_in)
    async with session_scope() as db:
        before = await read_observation(db, q, settings)
        [item] = [item for item in before.facts if item.source == "self_assessment"]
        retained = observation_dependencies(replace(before, facts=(item,)), q)
        [key] = retained
        legacy = {key: item.binding()}
        assert retained != legacy and "盼着晴天" not in str(retained)
        assert await observation_dependencies_current(db, settings, legacy, now=q.now)
        state.update(settings.actor_id, social_battery=0.45, battery_source="estimated")
        after = await read_observation(db, q, settings)
        assert "0.45" in str(after.model_facts()) and before.stamp != after.stamp
        assert await observation_dependencies_current(db, settings, retained, now=q.now)
        assert not await observation_dependencies_current(db, settings, legacy, now=q.now)
        state.update(settings.actor_id, mood_label="盼着落雪", mood_source="owner")
        assert not await observation_dependencies_current(db, settings, retained, now=q.now)


@pytest.mark.parametrize("substitute", [False, True])
async def test_background_and_draft_have_different_audiences(logged_in, monkeypatch, substitute):
    if substitute:
        read = MaterialReader.living_state

        def decorated(reader, data_dir):
            fact = read(reader, data_dir)
            return replace(fact, text=f"{fact.text}状态见证") if fact else None

        monkeypatch.setattr(MaterialReader, "living_state", decorated)

    env = logged_in
    window = await _window(env)
    group = await _window(env, visibility="group_scope")
    other = await _window(env)
    async with session_scope() as db:
        db.add(Subject(id="other-recipient", display_name="访客"))
        await db.flush()
        (await db.get_one(Window, other)).subject_id = "other-recipient"
    drafts = _draft(env)
    state = LivingStateStore(env.settings.data_dir / LIVING_STATE_FILENAME)
    state.update(
        env.settings.actor_id,
        mood_label="所有者记录的静谧",
        mood_source="owner",
        social_battery=0.19,
        battery_source="estimated",
        soft_catchphrases=["窗下的口头禅"],
        subject_moods={"unrelated": {"mood_label": "另一人的秘密"}},
    )
    before = (state.path.read_bytes(), drafts.path.read_bytes())
    q = _request(env)
    async with session_scope() as db:
        observed = await read_observation(db, q, env.settings)
        text = str(observed.model_facts())
        assert "所有者记录的静谧" in text and "程序估算" in text
        assert ("状态见证" in text) == substitute
        assert "另一人的秘密" not in text and "窗下的口头禅" not in text and THOUGHT not in text
        recipient = replace(q, mode="contact", audience="recipient", subject_id=env.subject_id)
        assert "所有者记录的静谧" not in str(
            (await read_observation(db, recipient, env.settings)).model_facts()
        )
        binding = observation_dependencies(observed, q)
        assert binding and await observation_dependencies_current(
            db, env.settings, binding, now=q.now
        )
        for _ in range(2):
            compiled = await ContextCompiler(db, data_dir=env.settings.data_dir).compile(
                subject_id=env.subject_id,
                window_id=window,
                user_text="在吗？",
            )
            assert compiled.draft_in_request(compiled.messages) is not None
            assert THOUGHT in str(compiled.messages)
            assert "心情（所有者设置）为所有者记录的静谧" in str(compiled.messages)
            assert "另一人的秘密" not in str(compiled.messages)
        public = await ContextCompiler(db, data_dir=env.settings.data_dir).compile(
            subject_id=env.subject_id, window_id=group, user_text="群内可见的问题",
        )
        assert "群内可见的问题" in str(public.messages)
        visitor = await ContextCompiler(db, data_dir=env.settings.data_dir).compile(
            subject_id="other-recipient", window_id=other, user_text="访客私聊的问题",
        )
        assert "访客私聊的问题" in str(visitor.messages)
        for request in (public, visitor):
            assert "所有者记录的静谧" not in str(request.messages)
            assert "另一人的秘密" not in str(request.messages)
            assert THOUGHT not in str(request.messages)
    await post(env, {"objective": "一张空白贺卡", "window_id": window})
    model = Model({"action": "write", "text": "愿你平安"})
    assert await advance(env.settings, model)
    (work,) = model.inputs
    assert work["目标"] == "一张空白贺卡"
    for marker in ("所有者记录的静谧", "另一人的秘密", "窗下的口头禅", "状态见证", THOUGHT):
        assert marker not in str(work)
    assert before == (state.path.read_bytes(), drafts.path.read_bytes())

    state.update(q.actor_id, social_battery=0.19, battery_source="owner")
    async with session_scope() as db:
        assert await observation_dependencies_current(db, env.settings, binding, now=q.now) is False
        preview = await ContextCompiler(db, data_dir=env.settings.data_dir).compile(
            subject_id=env.subject_id,
            window_id=window,
            user_text="在吗？",
        )
        assert "社交电量偏低（所有者设置）" in str(preview.messages)
    # The committed inbound message supplies a new estimate before generation.
    actual = await chat_input(env, monkeypatch, window)
    assert "社交电量偏低（程序估算）" in actual and "窗下的口头禅" in actual and THOUGHT in actual
    assert ("状态见证" in actual) == substitute
    assert "另一人的秘密" not in actual and "心情（所有者设置）为所有者记录的静谧" in actual


async def test_receipt_cannot_leave_its_window_or_outlive_its_message(logged_in, monkeypatch):
    env = logged_in
    window, other = await _window(env), await _window(env)
    await chat_input(env, monkeypatch, window, "seed")
    aid = await _completed_activity(env, evidence="窗内专用的琥珀卡片", visibility="window_private")
    async with session_scope() as db:
        mid = await db.scalar(
            select(Message.id).where(Message.window_id == window, Message.role == "user")
        )
        assert mid
        intent = await IntentService(db, actor_id=env.settings.actor_id).propose(
            kind="act",
            goal="核对卡片",
            source_kind="message",
            source_ref=f"msg:{mid}",
            window_id=window,
            subject_id=env.subject_id,
            visibility="window_private",
        )
        action = await db.get_one(ActivityRow, aid)
        action.intent_id = intent.intent_id
    await _completed_activity(env, evidence="各处可看的节气表", visibility="public")
    async with session_scope() as db:
        q = ChatScope(env.settings.actor_id, utcnow(), env.subject_id, window, False, False)
        for scope, allowed in (
            (q, True),
            (replace(q, subject_id="different"), False),
            (replace(q, window_id=other), False),
            (replace(q, is_group=True), False),
            (replace(q, sealed=True), False),
            (replace(q, purge_open=True), False),
            (_request(env), False),
        ):
            records = await MaterialReader(db, scope).timeline()
            assert (
                any("窗内专用的琥珀卡片" in item.summary for item in records.experiences) == allowed
            )
        held = await db.get_one(Window, window)
        async with session_scope() as concurrent:
            (await concurrent.get_one(Window, window)).archived = True
        hidden = await MaterialReader(db, q).timeline()
        assert held.id == window and not any(
            "窗内专用的琥珀卡片" in e.summary for e in hidden.experiences
        )
        async with session_scope() as concurrent:
            (await concurrent.get_one(Window, window)).archived = False
    for index, target in enumerate((other, window, window)):
        if index == 2:
            async with session_scope() as db:
                (await db.get_one(Message, mid)).retracted_at = utcnow()
        prompt = await chat_input(env, monkeypatch, target, f"verify-{index}")
        assert "各处可看的节气表" in prompt
        assert ("窗内专用的琥珀卡片" in prompt) == (index == 1)
    async with session_scope() as db:
        observed = await read_observation(db, _request(env), env.settings)
        text = str(observed.model_facts())
        assert "各处可看的节气表" in text and "窗内专用的琥珀卡片" not in text


async def test_draft_selection_uses_the_recipient_and_current_scope(logged_in):
    env = logged_in
    window, other = await _window(env), await _window(env)
    store = _draft(env)
    contents = store.path.read_bytes()
    q = ChatScope(
        env.settings.actor_id,
        utcnow(),
        env.subject_id,
        window,
        False,
        False,
        window_visibility="subject_private",
    )
    async with session_scope() as db:
        selected = MaterialReader(db, q).draft(store)
        assert selected and THOUGHT in selected.prompt
        # A subject-addressed draft can follow the same person to another DM.
        assert MaterialReader(db, replace(q, window_id=other)).draft(store) == selected
        for blocked in (
            replace(q, is_group=True),
            replace(q, window_visibility="public"),
            replace(q, sealed=True),
            replace(q, purge_open=True),
            replace(q, subject_id="different"),
            replace(q, window_id=""),
            replace(q, now=q.now + timedelta(days=1)),
            _request(env),
            replace(_request(env), mode="work"),
        ):
            assert MaterialReader(db, blocked).draft(store) is None
    assert store.path.read_bytes() == contents
