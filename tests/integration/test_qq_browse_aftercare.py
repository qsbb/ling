"""Group observations are actual source evidence, not synthetic chat turns."""

import json

import pytest
from sqlalchemy import func, select

from ling.infra.db import session_scope
from ling.infra.models import MemoryEpisode, Message, MessageAttachment, Window, utcnow
from ling.kernel.audience import AudienceSnapshot
from ling.kernel.qq_browse_aftercare import OBSERVATION_PROMPT, after_browse
from ling.kernel.qq_open_content import open_content
from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter, StreamOutcome
from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig, allows_model_fallback
from ling.ports.model import ModelChunk, ModelError, ModelErrorKind
from tests.integration.test_onebot_loop import (
    CFG,
    GROUP,
    FakeOneBot,
    _bind,
    _event_body,
    _grant_inbound,
    _install,
    _post,
)

pytestmark = pytest.mark.w0_web

OBSERVED = "排练表：因为场地维修，这周的排练由周三改在周五。附注：只在材料里的短语。"
FACT = "本群本周的排练推迟到周五。"
SUPPORT = "这周的排练由周三改在周五"
ANSWER = json.dumps({"fact": FACT, "evidence": SUPPORT}, ensure_ascii=False)


class Reader:
    def __init__(self, *answers):
        self.calls = []
        self.answers = list(answers)

    async def stream(self, config, *, messages, profile, allow_fallback):
        assert profile == "memory.extract" and not allow_fallback
        assert messages[0].content == OBSERVATION_PROMPT
        self.calls.append(json.loads(messages[1].content)["source"])
        reply = self.answers.pop(0)
        if isinstance(reply, Exception):
            yield ModelChunk(done=True), StreamOutcome(error=reply)
        else:
            yield ModelChunk(delta=reply, done=True), StreamOutcome(text=reply)


async def _original(env, monkeypatch, *, open_item=True):
    fake = FakeOneBot()
    connector = _install(env, fake)
    await _bind(env)
    await _grant_inbound(env)
    got = []

    async def fetch(**kwargs):
        got.append(kwargs)
        return OBSERVED.encode()

    monkeypatch.setattr(connector, "fetch_quoted_file", fetch)
    event = _event_body(
        message_id=75221, message_type="group", group_id=int(GROUP), sub_type="normal",
        message=[{"type": "file", "data": {"file": "这周排练.md", "file_id": "opaque-742"}}],
        raw_message="",
    )
    received = (await _post(env, event)).json()
    assert not got and not received["delivered"]
    async with session_scope() as db:
        message = await db.get_one(Message, received["message_id"])
        room = await db.get_one(Window, message.window_id)
        item = (await db.scalars(select(MessageAttachment).where(MessageAttachment.message_id == message.id))).one()
        if open_item:
            opened = await open_content(
                db, window=room, receiver_account_ref="10001", connector=connector,
                platform_message_id="75221", attachment_id=item.id,
            )
            assert opened.state == "readable" and opened.body == OBSERVED
        params = dict(
            window_id=room.id, message_id=message.id, attachment_id=item.id,
            observed_text=OBSERVED, config=object(), receiver_account_ref="10001", connector_instance=CFG.instance_id,
        )
    assert len(got) == int(open_item)
    return params


@pytest.mark.parametrize(("failure", "attempts"), [
    ("transient", 2), ("persistent", 2), ("partial", 1), ("tool_fragment", 1), ("withdrawn", 1),
])
async def test_excerpt_only_retries_unanswered_authorized_reads_on_primary(
    logged_in, monkeypatch, failure, attempts,
):
    params = await _original(logged_in, monkeypatch)
    config = EffectiveConfig(
        revision=1,
        providers={key: ProviderConfig(key, "openai_compatible") for key in ("primary", "backup")},
        profiles={
            "memory.extract": ProfileBinding("memory.extract", "primary", "first", "backup", "second"),
        },
    )
    assert allows_model_fallback(config, "memory.extract")
    params["config"] = config
    requests = []

    class Adapter:
        kind = "openai_compatible"

        async def stream(self, request):
            requests.append((request.profile, request.model_id, json.loads(request.messages[1].content)))
            if len(requests) == 1 or failure == "persistent":
                if failure == "partial":
                    yield ModelChunk(delta='{"fact":')
                elif failure == "tool_fragment":
                    yield ModelChunk(tool_arguments_delta="{")
                elif failure == "withdrawn":
                    async with session_scope() as other:
                        msg = await other.get_one(Message, params["message_id"])
                        msg.retracted_at = utcnow()
                raise ModelError(ModelErrorKind.timeout, "fixture timeout", retriable=True)
            yield ModelChunk(delta=ANSWER, done=True, finish_reason="stop")

    class Registry(ProviderRegistry):
        def get(self, cfg):
            return Adapter()

    router = ModelRouter(Registry(lambda _: None))
    async with session_scope() as db:
        episode_id = await after_browse(db, router=router, **params)
        assert requests == [("memory.extract", "first", {"source": OBSERVED})] * attempts
        if failure == "transient":
            assert episode_id and (await db.get_one(MemoryEpisode, episode_id)).summary == FACT
        else:
            assert episode_id is None
            assert not await db.scalar(select(MemoryEpisode.id).limit(1))


async def test_scoped_facts_deduplicate_repeated_silent_observations(logged_in, monkeypatch):
    params = await _original(logged_in, monkeypatch)
    reader = Reader(ModelError(ModelErrorKind.timeout, "fixture transient"), ANSWER)
    async with session_scope() as db:
        ep_id = await after_browse(db, router=reader, **params)
        assert ep_id
    async with session_scope() as db:
        assert await after_browse(db, router=reader, **params) is None
        episode = await db.get_one(MemoryEpisode, ep_id)
        assert len(reader.calls) == 2
        assert episode.summary == FACT and episode.turn_id is None
        assert episode.source_message_id == params["message_id"]
        assert episode.source_event_ids == [f'message:{params["message_id"]}', f'attachment:{params["attachment_id"]}']
        assert episode.subject_id == logged_in.subject_id and episode.window_id == params["window_id"]
        assert episode.visibility == episode.source_visibility == "group_scope"
        assert episode.origin == "external_observation"
        assert await db.scalar(select(func.count()).select_from(Message).where(Message.role == "actor")) == 0
        for win, visibility, expected in ((episode.window_id, "group_scope", True),
                                          ("other-group", "group_scope", False),
                                          ("private", "subject_private", False)):
            audience = await AudienceSnapshot.freeze(
                db, subject_id=episode.subject_id, window_id=win, window_visibility=visibility,
                whole_group_source_ids=frozenset([params["message_id"]]),
            )
            assert audience.episode_visible(episode) is expected


@pytest.mark.parametrize("result", [
    "null",
    json.dumps({"fact": FACT, "evidence": "原文没有的十一月"}, ensure_ascii=False),
    json.dumps({"fact": OBSERVED, "evidence": SUPPORT}, ensure_ascii=False),
    json.dumps({"fact": "链接：https://example.test/t?auth=secret", "evidence": SUPPORT}, ensure_ascii=False),
])
async def test_no_value_no_source_and_raw_material_do_not_turn_into_memory(logged_in, monkeypatch, result):
    params = await _original(logged_in, monkeypatch)
    reader = Reader(result)
    async with session_scope() as db:
        assert await after_browse(db, router=reader, **params) is None
    async with session_scope() as db:
        assert await after_browse(db, router=reader, **params) is None
        assert await db.scalar(select(func.count()).select_from(MemoryEpisode)) == 0
    assert len(reader.calls) == 1


async def test_title_unread_cross_window_account_and_withdrawal_never_reach_extract(logged_in, monkeypatch):
    params = await _original(logged_in, monkeypatch, open_item=False)
    reader = Reader()
    async with session_scope() as db:
        for delta in ({}, {"attachment_id": None, "observed_text": "[file]"},
                      {"receiver_account_ref": "invalid"}, {"window_id": "other"},
                      {"attachment_id": "another-item"}, {"observed_text": ""}):
            assert await after_browse(db, router=reader, **(params | delta)) is None
        m = await db.get_one(Message, params["message_id"])
        m.retracted_at = utcnow()
    async with session_scope() as db:
        assert await after_browse(db, router=reader, **params) is None
        assert await db.scalar(select(func.count()).select_from(MemoryEpisode)) == 0
    assert not reader.calls


async def test_seen_ordinary_message_is_evidence_not_unread_neighbors_or_other_account(logged_in):
    fake = FakeOneBot()
    _install(logged_in, fake)
    await _bind(logged_in)
    incoming = (await _post(logged_in, _event_body(
        message_id=75222, message_type="group", group_id=int(GROUP), sub_type="normal",
        message=[{"type": "text", "data": {"text": OBSERVED}}], raw_message=OBSERVED,
    ))).json()
    assert not incoming["delivered"]
    async with session_scope() as db:
        original = await db.get_one(Message, incoming["message_id"])
        args = dict(window_id=original.window_id, message_id=original.id, attachment_id=None,
                    receiver_account_ref="10001", connector_instance=CFG.instance_id, config=object(),
                    observed_text=OBSERVED)
        reader = Reader(ANSWER)
        assert original.attention_state == "unseen"
        assert not await after_browse(db, router=reader, **args)
        from ling.domains.conversation.service import ConversationService

        room = await db.get_one(Window, original.window_id)
        await ConversationService(db, actor_id=room.actor_id).mark_seen(room.id, message_ids=[original.id])
        assert not await after_browse(db, router=reader, **(args | {"receiver_account_ref": "10002"}))
        assert not await after_browse(db, router=reader, **(args | {"observed_text": "未见的正文"}))
        assert not reader.calls
        uid = await after_browse(db, router=reader, **args)
        assert uid and (await db.get_one(MemoryEpisode, uid)).source_event_ids == [f"message:{original.id}"]


async def test_retraction_during_slow_extract_does_not_reintroduce_memory(logged_in, monkeypatch):
    params = await _original(logged_in, monkeypatch)

    class RetractingReader(Reader):
        async def stream(self, *args, **kwargs):
            async with session_scope() as other:
                msg = await other.get_one(Message, params["message_id"])
                msg.retracted_at = utcnow()
            async for part in super().stream(*args, **kwargs):
                yield part

    reader = RetractingReader(ANSWER)
    async with session_scope() as db:
        assert not await after_browse(db, router=reader, **params)
        assert len(reader.calls) == 1
        assert not await db.scalar(select(MemoryEpisode.id).limit(1))
