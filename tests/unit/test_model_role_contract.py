"""Keep settings and runtime resolution consistent for every text role."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from ling.api.routes.settings import _OFFERABLE_PROFILES, _resolution_views
from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter
from ling.ports.config import (
    LEGACY_BORROW_FROM,
    PROFILE_FOLLOWS,
    BindingMode,
    EffectiveConfig,
    ModelSlot,
    ProfileBinding,
    ProviderConfig,
    allows_model_fallback,
)
from ling.ports.model import (
    TEXT_ROLE_SPECS,
    ModelCapability,
    ModelError,
    required_capability,
    slot_for_profile,
)
from ling.ports.model_routing import DEFAULT_TEXT_ROLES, TEXT_ROLES, ModelRouting, SpeechChoice
from ling.settings.service import KNOWN_PROFILES, PROFILE_DEGRADATIONS, RESERVED_PROFILES


@pytest.mark.parametrize("profile", sorted(TEXT_ROLES))
@pytest.mark.parametrize("kind", ["openai_compatible", "openai_embedding", "fake"])
def test_text_resolution_and_router_agree_on_usable_connections(profile, kind):
    config = EffectiveConfig(
        revision=1, providers={"p": ProviderConfig("p", kind)},
        profiles={profile: ProfileBinding(profile, "p", "chosen")},
    )
    router = ModelRouter(ProviderRegistry(lambda _: None))
    resolved = config.resolve_profile(profile)
    if kind == "openai_compatible":
        assert resolved.usable
        assert router.resolve(config, profile)[0].model_id == resolved.model_id == "chosen"
    else:
        assert not resolved.usable and resolved.reason
        with pytest.raises(ModelError):
            router.resolve(config, profile)


def _roles():
    client = Path(__file__).resolve().parents[2] / "clients/web-console/src/components/model-settings"
    groups = json.loads((client / "roleGroups.json").read_text(encoding="utf-8"))
    return [role for group in groups for role in group["roles"]]


def _check_roles(roles):
    keys = [role["key"] for role in roles]
    assert len(set(keys)) == len(keys) == len(_OFFERABLE_PROFILES)
    assert set(keys) == set(_OFFERABLE_PROFILES) == KNOWN_PROFILES - RESERVED_PROFILES.keys()
    assert {r["key"] for r in roles if r.get("text")} == TEXT_ROLES
    assert {r["key"] for r in roles if r.get("allowDefault")} == DEFAULT_TEXT_ROLES


def test_model_settings_match_the_published_roles_and_text_policies():
    _check_roles(_roles())
    assert len(TEXT_ROLES) == len(TEXT_ROLE_SPECS)
    for name in TEXT_ROLES:
        assert required_capability(name) == ModelCapability.chat
        assert PROFILE_DEGRADATIONS[name].strip()
        parent = PROFILE_FOLLOWS.get(name)
        assert (parent is None) != (slot_for_profile(name) is None)
        if parent:
            assert parent in TEXT_ROLES and parent not in PROFILE_FOLLOWS
        if name in LEGACY_BORROW_FROM:
            assert LEGACY_BORROW_FROM[name] in TEXT_ROLES - LEGACY_BORROW_FROM.keys()


@pytest.mark.parametrize("change", ["omit", "duplicate", "grant_default", "wrong_capability"])
def test_contract_detects_one_sided_edits(change):
    roles = _roles()
    if change == "omit":
        roles.pop()
    elif change == "duplicate":
        roles.append(roles[0])
    elif change == "grant_default":
        next(r for r in roles if r["key"] == "reflection")["allowDefault"] = True
    else:
        next(r for r in roles if r["key"] == "perception.vision")["text"] = True
    with pytest.raises(AssertionError):
        _check_roles(roles)


@pytest.mark.parametrize("profile", sorted(TEXT_ROLES))
def test_default_backup_and_explicit_disable_are_visible_to_the_router(profile):
    router = ModelRouter(ProviderRegistry(lambda _: None))
    choice = SpeechChoice(provider_id="p", model_id="main", fallback_provider_id="p", fallback_model_id="spare")
    own = ProfileBinding(profile, "old", "old", mode=BindingMode.default)
    config = EffectiveConfig(
        revision=1, providers={"p": ProviderConfig("p", "openai_compatible")},
        profiles={profile: own}, model_routing=ModelRouting(default_model=choice),
        slots={"fast": ModelSlot("fast", "p", "old-slot")},
    )
    view = next(row for row in _resolution_views(config) if row["profile"] == profile)
    if profile == "reflection":
        assert profile not in DEFAULT_TEXT_ROLES and view["effective"] is None and view["reason"]
        assert not allows_model_fallback(config, profile)
        with pytest.raises(ModelError):
            router.resolve(config, profile)
    else:
        assert profile in DEFAULT_TEXT_ROLES and allows_model_fallback(config, profile)
        target, binding = router.resolve(config, profile)
        assert view["effective"] == {"provider_id": target.provider_id, "model_id": target.model_id}
        assert (target.model_id, binding.fallback_model_id) == ("main", "spare")

    disabled = replace(config, profiles={profile: replace(own, enabled=False)})
    off = next(row for row in _resolution_views(disabled) if row["profile"] == profile)
    assert not off["enabled"] and off["effective"] is None and off["reason"]
    assert not allows_model_fallback(disabled, profile)
    with pytest.raises(ModelError):
        router.resolve(disabled, profile)
