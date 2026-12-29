"""Actual reflection calls use only the selected main route."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from ling.kernel import behavior
from ling.kernel.reflection import ReflectionFailure, request_reflection
from ling.models.registry import bootstrap_config
from ling.ports.config import BindingMode, ProfileBinding, allows_model_fallback
from ling.ports.model import ChatMessageIn, ModelError
from ling.settings.service import effective_from_payload, payload_from_effective
from tests.unit.test_chain_model_routing import _config, _primary, _router


def test_existing_setup_follows_extraction_but_never_a_borrowed_chat():
    assert bootstrap_config(test_mode=True).reflection_mode == "follow"
    assert bootstrap_config(test_mode=False).reflection_mode == "unavailable"
    talk = _primary("dialogue.fast")
    borrowed = _config(talk)
    assert borrowed.resolve_profile("memory.extract").usable
    assert borrowed.reflection_mode == "unavailable"
    assert borrowed.resolve_profile("reflection").enabled
    parent = _primary("memory.extract")
    own = _primary("reflection")
    assert _config(talk, parent).reflection_mode == "follow"
    assert _config(talk, replace(parent, enabled=False)).reflection_mode == "unavailable"
    assert _config(talk, parent, replace(own, enabled=False)).reflection_mode == "disabled"
    assert _config(talk, parent, replace(own, provider_id="embed")).reflection_mode == "unavailable"
    assert _config(talk, parent, replace(own, provider_id="gone")).reflection_mode == "unavailable"
    assert _config(talk, replace(parent, enabled=False), own).reflection_mode == "explicit"


@pytest.mark.parametrize("enabled", [True, False])
def test_reserved_row_never_becomes_an_authorized_target_on_reload(enabled):
    payload = payload_from_effective(_config(_primary("memory.extract")))
    payload["profiles"].append({
        "profile": "reflection", "provider_id": "other", "model_id": "legacy", "enabled": enabled,
    })
    for rev in range(3):
        cfg = effective_from_payload(payload, revision=rev, persona_default="", log_denials_default=True)
        assert cfg.reflection_mode == "disabled"
        assert cfg.reflection_pending is enabled
        assert cfg.resolve_profile("reflection").provider_id is None
        assert cfg.resolve_profile("memory.extract").model_id == "memory.extract"
        payload = payload_from_effective(cfg)


@pytest.mark.parametrize(("explicit", "elapsed", "timeout"), [
    (False, 24.7, 45.0),
    (False, 45.0, 45.0),
    (True, 4.5, 5.0),
    (True, 6.0, 5.0),
])
async def test_reflection_uses_timeout_of_the_chosen_provider(monkeypatch, explicit, elapsed, timeout):
    parent = _primary("memory.extract")
    fixed = ProfileBinding("reflection", "other", "think", mode=BindingMode.fixed)
    cfg = _config(parent, fixed) if explicit else _config(parent)
    cfg.providers["p"] = replace(cfg.providers["p"], timeout_seconds=45)
    cfg.providers["other"] = replace(cfg.providers["other"], timeout_seconds=5)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(behavior, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr("ling.models.router.time", SimpleNamespace(monotonic=lambda: clock.now))
    calls = []
    observed = []

    def advance(request):
        observed.append(request.timeout_seconds)
        clock.now += elapsed

    router = _router(calls, primary_ok=True, on_request=advance)
    if elapsed >= timeout:
        with pytest.raises(ReflectionFailure, match="timeout"):
            await request_reflection(router, cfg, prompt="回想", observation={})
    else:
        answer = await request_reflection(router, cfg, prompt="回想", observation={})
        assert answer["reason"] == "ok"
    assert observed == [timeout]
    assert calls == [("reflection", "think" if explicit else "memory.extract", False)]


async def test_reflection_requests_keep_their_role_and_forbid_implicit_retry():
    parent = _primary("memory.extract")
    own = ProfileBinding("reflection", "p", "think", mode=BindingMode.fixed)
    labels = []
    router = _router(labels, primary_ok=True)
    for options, expected in [
        ((), parent.model_id),
        ((own,), own.model_id),
        ((replace(own, mode=BindingMode.slot),), parent.model_id),
    ]:
        result = await request_reflection(router, _config(parent, *options), prompt="回想", observation={})
        assert result["reason"] == "ok"
        assert labels[-1] == ("reflection", expected, False)
    for options in [(_primary("dialogue.fast"),), (parent, replace(own, enabled=False))]:
        cfg = _config(*options)
        with pytest.raises(ReflectionFailure, match=cfg.reflection_mode):
            await request_reflection(router, cfg, prompt="回想", observation={})
    assert len(labels) == 3
    inherited = _config(parent)
    assert allows_model_fallback(inherited, "memory.extract")
    assert not allows_model_fallback(inherited, "reflection")
    retrying = _router(labels)
    # Even a direct router call with fallback allowed cannot send to the parent's backup.
    with pytest.raises(ModelError):
        _ = [c async for c, _ in retrying.stream(
            inherited, profile="reflection", messages=[ChatMessageIn("user", "sample")],
        )]
    assert labels[3:] == [("reflection", "memory.extract", False)]
    assert [c async for c, _ in retrying.stream(
        inherited, profile="memory.extract", messages=[ChatMessageIn("user", "sample")],
    )]
    assert labels[-1] == ("memory.extract", "memory.extract-backup", False)
