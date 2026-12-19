"""Exercise the routing boundaries at the callers, including rejected retries."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ling.domains.agenda.timeline import _call_outline_model
from ling.domains.consent.service import ConsentService
from ling.domains.media.describe import MediaDescribeError, MediaDescriber
from ling.domains.media.errors import SOURCE_BUSINESS
from ling.domains.media.service import MediaEvidenceService
from ling.domains.media.video import FrameSample
from ling.domains.memory.extract import stream_memory_extract
from ling.kernel.autonomy import AutonomyTurnService, ModelStatus
from ling.kernel.decision import DecisionContext
from ling.kernel.private_interaction import can_share_dialogue
from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter
from ling.ports.config import (
    BindingMode,
    EffectiveConfig,
    ModelSlot,
    ProfileBinding,
    ProviderConfig,
    allows_model_fallback,
)
from ling.ports.model import (
    ChatMessageIn,
    ImagePart,
    ModelChunk,
    ModelChunkKind,
    ModelError,
    ModelErrorKind,
    VideoPart,
)
from ling.ports.model_routing import ModelRef, ModelRouting, SpeechChoice

ROLES = ("life.plan", "life.action", "dialogue.fast", "memory.extract", "perception.vision")


def _primary(role, *, provider="p"):
    return ProfileBinding(role, "p", role, provider, role + "-backup")


def _config(*bindings):
    return EffectiveConfig(
        revision=1,
        providers={
            name: ProviderConfig(name, kind) for name, kind in (
                ("p", "openai_compatible"), ("other", "openai_compatible"),
                ("embed", "openai_embedding"), ("mock", "fake"),
            )
        },
        profiles={binding.profile: binding for binding in bindings},
        slots={"daily": ModelSlot("daily", "p", "daily")},
    )


def _router(calls, *, partial=None, primary_ok=False, on_request=None):
    class Adapter:
        kind = "openai_compatible"

        async def stream(self, request):
            calls.append((request.profile, request.model_id, request.has_media))
            if on_request:
                on_request(request)
            if not primary_ok and not request.model_id.endswith("-backup"):
                if partial is not None:
                    yield partial
                raise ModelError(ModelErrorKind.unavailable, "primary unavailable", retriable=True)
            yield ModelChunk(delta='{"respond":false,"reason":"ok","length":"brief"}',
                             done=True, finish_reason="stop")

    class Registry(ProviderRegistry):
        def get(self, cfg):
            return Adapter()

    return ModelRouter(Registry(lambda _: None))


async def _choice(cfg, router, *, group):
    choice = await AutonomyTurnService(
        router=router, config_reader=SimpleNamespace(effective=AsyncMock(return_value=cfg))
    ).choose(
        DecisionContext(is_group=group, mentioned=False, addressed_to_actor=not group,
                        has_meaningful_text=True, group_turn_budget=3),
        text="你好",
    )
    assert choice.model_status == ModelStatus.ok and not choice.respond


@pytest.mark.parametrize("primary_ok", [True, False])
async def test_distinct_routes_call_only_their_own_backup(primary_ok):
    cfg = _config(*map(_primary, ROLES))
    reader = SimpleNamespace(effective=AsyncMock(return_value=cfg))
    calls = []
    router = _router(calls, primary_ok=primary_ok)
    assert await _call_outline_model(router=router, config_reader=reader, prompt="plan")
    await _choice(cfg, router, group=False)
    assert [chunk.delta async for chunk, _ in router.stream(
        cfg, profile="dialogue.fast", messages=[ChatMessageIn("user", "reply")]
    )]
    assert await stream_memory_extract(router, cfg, "extract", "sample")
    describer = MediaDescriber(service=None, fetch_media=None, router=router, config_reader=reader)
    assert await describer._ask(prompt="describe", images=(ImagePart.from_bytes(b"test"),))
    assert calls == [
        (role, role + suffix, role == "perception.vision")
        for role in ROLES
        for suffix in ([""] if primary_ok else ["", "-backup"])
    ]


@pytest.mark.parametrize("override", [False, True])
async def test_group_default_and_explicit_target_override_daily_slot(override):
    bindings = [_primary("dialogue.fast"), _primary("life.action")]
    if override:
        bindings.append(_primary("dialogue.group"))
    cfg = _config(*bindings)
    calls = []
    await _choice(cfg, _router(calls), group=True)
    expected = "dialogue.group" if override else "life.action"
    assert calls == [("dialogue.group", expected + suffix, False) for suffix in ("", "-backup")]
    assert _config(bindings[0]).resolve_profile("dialogue.group").model_id == "daily"
    blocked = _config(*bindings, replace(_primary("dialogue.group"), enabled=False))
    assert not blocked.resolve_profile("dialogue.group").usable
    assert not allows_model_fallback(blocked, "dialogue.group")


def test_private_combination_requires_an_inherited_action_and_identical_permissions():
    def combined(*bindings):
        snapshot = SimpleNamespace(config=_config(*bindings), persona=SimpleNamespace(view=None))
        return can_share_dialogue(snapshot, "你好")

    talk = ProfileBinding("dialogue.fast", "p", "reply")
    action = _primary("life.action")
    assert combined(talk)
    assert combined(talk, replace(action, mode=BindingMode.slot))
    assert not combined(talk, action)
    assert not combined(talk, replace(action, enabled=False))
    assert not combined(_primary("dialogue.fast"))
    assert not allows_model_fallback(_config(_primary("dialogue.fast")), "life.action")


@pytest.mark.parametrize("role", ["perception.vision", "perception.video"])
@pytest.mark.parametrize("provider", ["p", "other"])
async def test_media_backup_keeps_original_provider(role, provider):
    calls = []
    reader = SimpleNamespace(effective=AsyncMock(return_value=_config(_primary(role, provider=provider))))
    describer = MediaDescriber(service=None, fetch_media=None, router=_router(calls), config_reader=reader)
    parts = ({"videos": (VideoPart.from_bytes(b"test"),)} if role == "perception.video"
             else {"images": (ImagePart.from_bytes(b"test"),)})
    request = describer._ask(prompt="describe", profile=role, **parts)
    if provider == "p":
        assert await request
        assert calls == [(role, role, True), (role, role + "-backup", True)]
    else:
        with pytest.raises(MediaDescribeError):
            await request
        assert calls == [(role, role, True)]


@pytest.mark.parametrize("mode", ["image", "native", "frames"])
@pytest.mark.parametrize("legacy,change", [
    (False, "unchanged"), (False, "revoked"), (False, "renewed"),
    (True, "unchanged"), (True, "switch"), (True, "renewed"),
])
async def test_media_backup_rechecks_evidence_before_sending(monkeypatch, mode, legacy, change):
    role = "perception.vision" if mode == "image" else "perception.video"
    reader = SimpleNamespace(effective=AsyncMock(return_value=_config(_primary(role))))
    evidence = SimpleNamespace(evidence_id="ev", window_id="win", media_ref="ref", description=None,
                               kind="image" if mode == "image" else "video")
    row = SimpleNamespace(
        id="ev", subject_id="sender", description=None,
        consent_subject_id=None if legacy else "sender", consent_revision=0 if legacy else 1,
    )
    grants = {
        "sender": SimpleNamespace(granted=True, revision=1, valid_until=None),
        "owner": SimpleNamespace(granted=False, revision=1, valid_until=None),
    }
    monkeypatch.setattr(ConsentService, "get", AsyncMock(side_effect=lambda subject, scope: grants[subject]))
    service = MediaEvidenceService(SimpleNamespace(scalar=AsyncMock(return_value=None)), actor_id="actor")
    service._require = AsyncMock(return_value=row)
    service._window_owner = AsyncMock(return_value="owner")
    service.describe = AsyncMock(return_value=SimpleNamespace(description="ok"))
    monkeypatch.setattr("ling.domains.media.describe.extract_frames",
                        AsyncMock(return_value=FrameSample([b"frame"], 1.0, False)))
    calls, sent = [], []

    def receive(request):
        message = request.messages[0]
        sent.append(message.videos or message.images)
        if request.model_id == role:
            # The primary has received the media, but has not reported its failure yet.
            grants["sender"].granted = change not in {"revoked", "switch"}
            grants["sender"].revision = 2 if change == "renewed" else 1
            grants["owner"].granted = change == "switch"

    mime = "image/jpeg" if mode == "image" else "video/mp4"
    original = b"\xff\xd8\xfforiginal" if mode == "image" else b"original"
    describer = MediaDescriber(
        service=service, fetch_media=AsyncMock(return_value=(original, mime)),
        router=_router(calls, on_request=receive), config_reader=reader,
    )
    request = (describer.describe_one(evidence) if mode == "image"
               else describer.describe_video(evidence, mode=mode))
    expected = (VideoPart.from_bytes(b"original") if mode == "native" else
                ImagePart.from_bytes(b"frame" if mode == "frames" else original))
    if change == "unchanged":
        assert await request
        assert sent == [(expected,), (expected,)]
        assert calls == [(role, role, True), (role, role + "-backup", True)]
        service.describe.assert_awaited_once()
    else:
        with pytest.raises(MediaDescribeError) as denied:
            await request
        assert sent == [(expected,)]
        assert calls == [(role, role, True)]
        assert denied.value.source == SOURCE_BUSINESS and not denied.value.retriable
        service.describe.assert_not_awaited()


@pytest.mark.parametrize("partial", [
    ModelChunk(delta="part"), ModelChunk(tool_arguments_delta="{"),
    ModelChunk(provider_call_id="call-1"), ModelChunk(kind=ModelChunkKind.tool_call),
])
async def test_partial_result_or_tool_event_never_replays(partial):
    calls = []
    cfg = _config(_primary("life.action"))
    with pytest.raises(ModelError):
        async for _ in _router(calls, partial=partial).stream(
            cfg, profile="life.action", messages=[ChatMessageIn("user", "act")]
        ):
            pass
    assert calls == [("life.action", "life.action", False)]


@pytest.mark.parametrize("provider", ["embed", "mock"])
async def test_incompatible_backup_is_rejected_even_for_an_old_revision(provider):
    calls = []
    cfg = _config(_primary("life.action", provider=provider))
    with pytest.raises(ModelError):
        async for _ in _router(calls).stream(
            cfg, profile="life.action", messages=[ChatMessageIn("user", "act")]
        ):
            pass
    assert calls == [("life.action", "life.action", False)]


def test_shared_default_keeps_one_call_without_merging_separate_permissions():
    cfg = _config(
        ProfileBinding("life.action", "", "", mode=BindingMode.default),
        ProfileBinding("dialogue.fast", "", "", mode=BindingMode.default),
    )
    routing = ModelRouting(default_model=ModelRef(provider_id="p", model_id="shared"), scenes={
        "realtime": SpeechChoice(provider_id="p", model_id="shared"),
    })
    cfg = replace(cfg, model_routing=routing)
    snapshot = SimpleNamespace(config=cfg, persona=SimpleNamespace(view=None))
    assert can_share_dialogue(snapshot, "你好", cfg.for_speech("message:web"))
    assert not can_share_dialogue(snapshot, "你好", cfg.for_speech("realtime:web"))
    pinned = ProfileBinding("life.action", "p", "shared", mode=BindingMode.fixed)
    snapshot.config = replace(cfg, profiles={**cfg.profiles, "life.action": pinned})
    assert not can_share_dialogue(snapshot, "你好", snapshot.config.for_speech("message:web"))


def _with_default(*bindings):
    default = SpeechChoice(
        provider_id="p", model_id="shared", fallback_provider_id="other", fallback_model_id="shared-backup",
    )
    return replace(_config(*bindings), model_routing=ModelRouting(default_model=default))


@pytest.mark.parametrize("primary_ok", [True, False])
async def test_default_backup_reaches_text_callers_and_group_following_action(primary_ok):
    roles = ["life.plan", "life.action", "dialogue.fast", "memory.extract"]
    cfg = _with_default(
        *(ProfileBinding(key, "", "", mode=BindingMode.default) for key in roles),
        ProfileBinding("dialogue.group", "", "", mode=BindingMode.action),
    )
    calls = []
    router = _router(calls, primary_ok=primary_ok)
    reader = SimpleNamespace(effective=AsyncMock(return_value=cfg))
    assert await _call_outline_model(router=router, config_reader=reader, prompt="plan")
    await _choice(cfg, router, group=False)
    results = [outcome async for _, outcome in router.stream(
        cfg.for_speech("message:web"), profile="dialogue.fast", messages=[ChatMessageIn("user", "reply")],
    )]
    assert results[-1].target.provider_id == ("p" if primary_ok else "other")
    assert results[-1].fallback_used is not primary_ok
    # 这些职责共享供应商熔断状态。独立验证后两条路径也会先试首选。
    router.reset_health()
    assert await stream_memory_extract(router, cfg, "extract", "sample")
    await _choice(cfg, router, group=True)
    assert calls == [
        (role, model, False) for role in [*roles, "dialogue.group"]
        for model in (["shared"] if primary_ok else ["shared", "shared-backup"])
    ]


async def test_default_backup_respects_explicit_routes_and_primary_only_inheritance():
    cfg = _with_default(
        ProfileBinding("dialogue.fast", "", "", mode=BindingMode.default),
        ProfileBinding("memory.extract", "", "", mode=BindingMode.default),
        ProfileBinding("dialogue.group", "p", "shared", mode=BindingMode.fixed),
    )
    snapshot = SimpleNamespace(config=cfg, persona=SimpleNamespace(view=None))
    assert not can_share_dialogue(snapshot, "你好", cfg.for_speech("message:web"))
    for role in ["life.action", "life.plan", "reflection", "dialogue.group"]:
        assert cfg.resolve_profile(role).model_id == "shared"
        assert not allows_model_fallback(cfg, role)
    scene = SpeechChoice(provider_id="p", model_id="shared")
    scoped = replace(cfg, model_routing=cfg.model_routing.model_copy(update={"scenes": {"message": scene}}))
    for view, role, retry in [
        (scoped.for_speech("message:web"), "dialogue.fast", True),
        (cfg, "dialogue.group", True),
        (cfg, "reflection", True),
        (cfg, "dialogue.fast", False),
    ]:
        calls = []
        with pytest.raises(ModelError):
            async for _ in _router(calls).stream(
                view, profile=role, messages=[ChatMessageIn("user", "act")], allow_fallback=retry,
            ):
                pass
        assert calls == [(role, "shared", False)]
