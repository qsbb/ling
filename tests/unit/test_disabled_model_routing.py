"""A model can be disabled while other models on the same provider remain usable."""

import pytest

from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter
from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig, ProviderModel
from ling.ports.model import (
    ChatMessageIn,
    ModelChunk,
    ModelError,
    ModelErrorKind,
    ModelTarget,
    ToolDefinition,
)


def _config(enabled: bool | None) -> EffectiveConfig:
    models: tuple[ProviderModel, ...] = (
        ProviderModel("main"),
        ProviderModel("other", enabled=False),
    )
    if enabled is not None:
        models += (ProviderModel("backup", enabled=enabled),)
    return EffectiveConfig(
        revision=7,
        providers={"shared": ProviderConfig("shared", kind="openai_compatible", models=models)},
        profiles={
            "dialogue.fast": ProfileBinding(
                "dialogue.fast",
                "shared",
                "main",
                fallback_provider_id="shared",
                fallback_model_id="backup",
            ),
        },
    )


@pytest.mark.parametrize("enabled", [True, False, None], ids=["enabled", "disabled", "unlisted"])
@pytest.mark.parametrize("pinned", [False, True], ids=["after-failure", "pinned-tool-result"])
async def test_fallback_obeys_provider_model_catalog(enabled: bool | None, pinned: bool):
    requests = []

    class Adapter:
        kind = "openai_compatible"
        supports_native_tools = True

        async def stream(self, request):
            requests.append(request.model_id)
            if request.model_id == "main":
                raise ModelError(ModelErrorKind.unavailable, "main failed", retriable=True)
            yield ModelChunk(delta="ok", done=True, finish_reason="stop")

    class Registry(ProviderRegistry):
        def get(self, cfg):
            return Adapter()

    config = _config(enabled)
    router = ModelRouter(Registry(lambda _: None))
    # This role inherits dialogue.fast's configured fallback.
    profile = "life.action"
    target = None
    messages = [ChatMessageIn("user", "time")]
    if pinned:
        target = ModelTarget("shared", "backup", profile, config.revision, fallback_used=True)
        messages.append(ChatMessageIn("tool", "result", provider_call_id="fixture"))
    stream = router.stream(
        config,
        profile=profile,
        messages=messages,
        tools=(ToolDefinition("clock.now"),),
        pinned_target=target,
    )
    if enabled is False:
        with pytest.raises(ModelError) as exc:
            async for _ in stream:
                pass
        assert exc.value.kind == (
            ModelErrorKind.unsupported if pinned else ModelErrorKind.unavailable
        )
        assert requests == ([] if pinned else ["main"])
    else:
        result = [chunk.delta async for chunk, _ in stream]
        assert result == ["ok"]
        assert requests == (["backup"] if pinned else ["main", "backup"])
    assert router.native_tools_support(config, profile)
    assert router.fallback_encodes_tools(config, profile) is (enabled is not False)
