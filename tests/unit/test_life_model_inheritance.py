"""Changing a life model must never redirect another role or bypass an explicit stop."""

from dataclasses import replace

import pytest

from ling.ports.config import (
    BindingMode,
    EffectiveConfig,
    ModelSlot,
    ProfileBinding,
    ProviderConfig,
    ProviderModel,
    ResolutionSource,
)
from ling.ports.model import ModelCapability, required_capability

ROLES = [("life.plan", "memory.extract"), ("life.action", "dialogue.fast")]


def config(*bindings: ProfileBinding) -> EffectiveConfig:
    return EffectiveConfig(
        revision=1,
        profiles={b.profile: b for b in bindings},
        providers={
            "p": ProviderConfig(
                "p", "openai_compatible", models=(ProviderModel("stopped", enabled=False),)
            ),
            "off": ProviderConfig("off", "openai_compatible", enabled=False),
            "wrong": ProviderConfig("wrong", "openai_embedding"),
        },
        slots={
            "fast": ModelSlot("fast", "p", "fast"),
            "creation": ModelSlot("creation", "p", "slow"),
        },
    )


@pytest.mark.parametrize(("role", "parent"), ROLES)
def test_follow_resolves_the_original_role_including_override_and_stop(role, parent):
    default = "fast" if parent == "dialogue.fast" else "slow"
    chosen = ProfileBinding(parent, "p", "override", "p", "backup")
    follow = ProfileBinding(role, "off", "old", "off", "stale", mode=BindingMode.slot)
    disabled = replace(chosen, enabled=False)
    for child in ([], [follow]):
        assert config(*child).resolve_profile(role).model_id == default
        cfg = config(chosen, *child)
        r = cfg.resolve_profile(role)
        assert (r.profile, r.source, r.slot, r.model_id) == (role, "inherited", None, "override")
        assert cfg.routing_binding(role) is chosen
        blocked = config(disabled, *child).resolve_profile(role)
        assert not blocked.usable and blocked.enabled and blocked.reason
        assert config(replace(chosen, mode=BindingMode.slot), *child).routing_binding(role) is None
    own_stop = config(chosen, replace(follow, enabled=False))
    assert not own_stop.resolve_profile(role).enabled
    assert not own_stop.resolve_profile(role).usable
    assert own_stop.resolve_profile(parent).model_id == "override"
    assert required_capability(role) is ModelCapability.chat


@pytest.mark.parametrize(("role", "parent"), ROLES)
def test_independent_choice_is_not_repaired_by_switching_provider(role, parent):
    own = ProfileBinding(role, "p", "selected")
    cfg = config(own, ProfileBinding(parent, "p", "off", enabled=False))
    assert cfg.resolve_profile(role).source is ResolutionSource.explicit
    assert cfg.resolve_profile(role).model_id == "selected"
    for provider, model in [
        ("off", "selected"),
        ("missing", "x"),
        ("p", "stopped"),
        ("wrong", "x"),
    ]:
        cfg = config(replace(own, provider_id=provider, model_id=model))
        assert cfg.resolve_profile(parent).usable
        assert not cfg.resolve_profile(role).usable
        assert cfg.resolve_profile(role).reason


def test_plan_keeps_legacy_borrow_without_activating_a_reserved_binding():
    cfg = replace(
        config(ProfileBinding("planning", "p", "reserved")),
        slots={"fast": ModelSlot("fast", "p", "old")},
    )
    assert cfg.resolve_profile("memory.extract").source is ResolutionSource.legacy_fallback
    assert cfg.resolve_profile("life.plan").source is ResolutionSource.inherited
    assert cfg.resolve_profile("life.plan").model_id == "old"
    assert not replace(cfg, slots={}).resolve_profile("life.plan").usable


@pytest.mark.parametrize(("role", "parent"), ROLES)
@pytest.mark.parametrize("direct", [True, False])
def test_fake_life_model_requires_test_mode_even_when_inherited(role, parent, direct):
    binding = ProfileBinding(role if direct else parent, "mock", "fixture")
    cfg = replace(config(binding), providers={"mock": ProviderConfig("mock", "fake")})
    assert not cfg.resolve_profile(role).usable
    assert replace(cfg, test_mode=True).resolve_profile(role).model_id == "fixture"
    stopped = replace(
        cfg, test_mode=True, profiles={role: replace(binding, profile=role, enabled=False)}
    )
    assert not stopped.resolve_profile(role).usable


def test_compatible_borrow_does_not_bypass_production_mode():
    cfg = EffectiveConfig(
        revision=1,
        providers={"mock": ProviderConfig("mock", "fake")},
        profiles={"dialogue.fast": ProfileBinding("dialogue.fast", "mock", "fixture")},
    )
    assert not cfg.resolve_profile("life.plan").usable
    assert replace(cfg, test_mode=True).resolve_profile("life.plan").model_id == "fixture"
