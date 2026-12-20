"""Only eligible episodes compete for the bounded ordinary recall pool."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update

from ling.domains.audience import AudienceSnapshot, visibility_set
from ling.domains.memory.recall import _EPISODE_LIMIT
from ling.domains.memory.service import MemoryService
from ling.infra.db import session_scope
from ling.infra.models import MemoryEpisode, Message
from ling.kernel.context import ContextCompiler
from ling.models.fake import FakeProvider
from ling.ports.channel import GroupHistoryAccess
from ling.ports.model import ModelChunk
from tests.integration.conftest import TestEnv
from tests.integration.test_audience_snapshot import _snapshot, _window

pytestmark = pytest.mark.w0_web

QUESTION = "你还记得雪松码头的礼物是什么吗？"
ANSWER = "琥珀风铃"
OTHER = "旋转木马"


def _episode(
    env: TestEnv, window: str, key: str, at: datetime, *,
    answer: str = OTHER, visibility: str = "subject_private", source: str | None = None,
    original: str | None = None,
) -> MemoryEpisode:
    return MemoryEpisode(
        id=key, window_id=window, subject_id=env.subject_id, occurred_at=at,
        summary=f"雪松码头的礼物是{answer}", origin="user_statement",
        visibility=visibility, source_visibility=source or visibility, source_event_ids=[key],
        source_message_id=original,
    )


async def _recall(snapshot: AudienceSnapshot, **options):
    async with session_scope() as session:
        return await MemoryService(session).recall(
            subject_id=snapshot.subject_id, audience=snapshot, query=QUESTION,
            visibility_allow=visibility_set(snapshot), record_log=False, **options,
        )


async def _dialogue(
    env: TestEnv, window: str, monkeypatch: pytest.MonkeyPatch, key: str = "scope",
) -> str:
    inputs = []

    async def reply(self, request):
        if request.profile == "dialogue.group":
            yield ModelChunk(delta='{"respond":true}')
            yield ModelChunk(done=True, finish_reason="stop")
            return
        if request.profile.startswith("dialogue"):
            inputs.append("\n".join(message.content for message in request.messages))
        yield ModelChunk(delta="让我想一想。")
        yield ModelChunk(done=True, finish_reason="stop")

    monkeypatch.setattr(FakeProvider, "stream", reply)
    result = await env.client.post(
        f"/v1/sessions/{window}/turns", json={"client_turn_id": key, "text": QUESTION},
    )
    assert result.status_code == 200 and "event: turn.completed" in result.text
    assert inputs and all(QUESTION in text for text in inputs)
    return "\n".join(inputs)


@pytest.mark.parametrize("count,newest", [
    (0, False), (199, False), (200, False), (200, True), (3 * _EPISODE_LIMIT, False),
])
async def test_private_episode_survives_other_groups_in_web_dialogue(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, count: int, newest: bool,
):
    env = logged_in
    private = await _window(env)
    group = await _window(env, visibility="group_scope")
    now = datetime.now(UTC)
    async with session_scope() as session:
        session.add(_episode(
            env, private, "gift", now if newest else now - timedelta(days=1), answer=ANSWER,
        ))
        session.add_all([
            _episode(env, group, f"noise-{i}", now - timedelta(seconds=i + 1), visibility="group_scope")
            for i in range(count)
        ])

    recalled = await _recall(await _snapshot(env, private))
    prompt = await _dialogue(env, private, monkeypatch)
    assert ANSWER in prompt and OTHER not in prompt
    assert [hit.memory_id for hit in recalled.hits] == ["gift"]
    # Raising the cap or paging through all ineligible rows cannot pass this check.
    assert recalled.diagnostics.episode_fetched == 1


async def test_group_proof_precedes_limit_and_is_checked_again_on_read(logged_in: TestEnv):
    env = logged_in
    group = await _window(env, visibility="group_scope")
    other_group = await _window(env, visibility="group_scope")
    private = await _window(env)
    now = datetime.now(UTC)
    async with session_scope() as session:
        for window, source in ((group, "proven"), (group, "unproven"), (other_group, "elsewhere")):
            session.add(Message(
                id=source, window_id=window, role="user", text="一份礼物",
                sequence=2 if source == "unproven" else 1, state="completed", origin="user_statement",
            ))
        session.add(_episode(
            env, group, "gift", now - timedelta(days=1), answer=ANSWER,
            visibility="group_scope", original="proven",
        ))
        for i in range(_EPISODE_LIMIT):
            session.add_all([
                _episode(env, private, f"private-{i}", now),
                _episode(env, other_group, f"other-{i}", now, visibility="group_scope", original="elsewhere"),
                _episode(env, group, f"same-{i}", now, visibility="group_scope", original="unproven"),
            ])
    audience = await _snapshot(env, group)
    proven = replace(audience, whole_group_source_ids=frozenset({"proven", "elsewhere"}))
    result = await _recall(proven)
    assert [hit.memory_id for hit in result.hits] == ["gift"]
    assert result.diagnostics.episode_fetched == 1
    assert not (await _recall(audience)).hits
    async with session_scope() as session:
        context = await ContextCompiler(
            session, group_history=GroupHistoryAccess(window_id=group, source_ids=frozenset({"proven"})),
        ).compile(subject_id=env.subject_id, window_id=group, user_text=QUESTION, is_group=True)
    text = "\n".join(m.content for m in context.messages)
    assert ANSWER in text and OTHER not in text
    async with session_scope() as session:
        await session.execute(update(Message).where(Message.id == "proven").values(recalled_at=now))
    assert not (await _recall(proven)).hits


async def test_private_scope_expiry_retraction_and_sealed_mode(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
):
    env = logged_in
    window = await _window(env)
    other = await _window(env)
    now = datetime.now(UTC)
    async with session_scope() as session:
        days = MemoryService(session).write_retention_days()
        session.add(Message(
            id="original", window_id=window, role="user", text="一份礼物", sequence=1,
            state="completed", origin="user_statement",
        ))
        session.add_all([
            _episode(env, window, "gift", now - timedelta(hours=1), answer=ANSWER, original="original"),
            _episode(env, window, "expired", now - timedelta(days=days)),
            _episode(env, window, "wrong-source", now, source="group_scope"),
            _episode(env, window, "private-admin", now, visibility="admin_only", source="public"),
            _episode(env, window, "other-owner", now),
        ])
        await session.flush()
        await session.execute(update(MemoryEpisode).where(MemoryEpisode.id == "other-owner").values(
            subject_id="unrelated",
        ))
        session.add_all([
            _episode(env, other, f"wrong-window-{i}", now, visibility="window_private")
            for i in range(_EPISODE_LIMIT)
        ])
    audience = await _snapshot(env, window)
    result = await _recall(audience, now=now)
    assert [hit.memory_id for hit in result.hits] == ["gift"]
    assert result.diagnostics.episode_fetched == 1
    before = await _dialogue(env, window, monkeypatch, "before")
    assert ANSWER in before and OTHER not in before

    async with session_scope() as session:
        await session.execute(update(Message).where(Message.id == "original").values(retracted_at=now))
        session.add(_episode(env, window, "allowed", now, answer="松木相框", visibility="window_private"))
    assert [hit.memory_id for hit in (await _recall(audience)).hits] == ["allowed"]
    after = await _dialogue(env, window, monkeypatch, "after")
    assert "松木相框" in after and ANSWER not in after and OTHER not in after
    response = await env.client.put("/v1/isolation", json={"mode": "sealed"})
    assert response.status_code == 200
    sealed = await _recall(await _snapshot(env, window))
    assert not sealed.hits and sealed.diagnostics.episode_fetched == 0
    isolated = await _dialogue(env, window, monkeypatch, "sealed")
    assert all(marker not in isolated for marker in (ANSWER, OTHER, "松木相框"))


async def test_dynamic_checks_still_veto_sql_candidates(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch):
    window = await _window(logged_in)
    now = datetime.now(UTC)
    async with session_scope() as session:
        session.add_all([
            _episode(logged_in, window, key, now, answer=key)
            for key in ("gift", "audience-denied", "filter-denied")
        ])
    audience = await _snapshot(logged_in, window)
    visible = AudienceSnapshot.episode_visible
    monkeypatch.setattr(
        AudienceSnapshot, "episode_visible",
        lambda self, ep: visible(self, ep) and ep.id != "audience-denied",
    )
    result = await _recall(audience, source_filter=lambda ep: ep.id != "filter-denied")
    assert result.diagnostics.episode_fetched == 3
    assert [hit.memory_id for hit in result.hits] == ["gift"]


async def test_group_web_dialogue_allows_public_but_no_private_or_unproven_sources(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
):
    # Web has no adapter proof for whole-group history. A public source is still visible.
    group = await _window(logged_in, visibility="group_scope")
    private = await _window(logged_in)
    now = datetime.now(UTC)
    async with session_scope() as session:
        session.add(_episode(
            logged_in, group, "public", now - timedelta(hours=1), visibility="public", answer=ANSWER,
        ))
        session.add(_episode(logged_in, group, "no-proof", now, visibility="group_scope"))
        session.add_all([
            _episode(logged_in, private, f"private-{i}", now, visibility="public", source="subject_private")
            for i in range(_EPISODE_LIMIT)
        ])
    prompt = await _dialogue(logged_in, group, monkeypatch)
    assert ANSWER in prompt and OTHER not in prompt


async def test_new_request_rechecks_cross_device_grant(logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch):
    env = logged_in
    window = await _window(env)
    other = await _window(env)
    now = datetime.now(UTC)
    async with session_scope() as session:
        session.add(_episode(
            env, other, "cross", now, answer=ANSWER, source="subject_private", visibility="actor_private",
        ))
        session.add(_episode(env, window, "local", now, answer="白桦书签"))
    for granted in (True, False):
        consent = await env.client.put("/v1/consents", json={"scope": "memory.cross_device", "granted": granted})
        assert consent.is_success
        audience = await _snapshot(env, window)
        assert audience.cross_device_granted is granted
        result = await _recall(audience)
        assert {hit.memory_id for hit in result.hits} == ({"cross", "local"} if granted else {"local"})
        prompt = await _dialogue(env, window, monkeypatch, f"consent-{granted}")
        assert "白桦书签" in prompt and (ANSWER in prompt) is granted
