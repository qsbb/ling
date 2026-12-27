"""Bind optional archive processing to the model the owner has seen."""

from __future__ import annotations

import hashlib
import json
from urllib.parse import urlsplit

from ling.ports.config import EffectiveConfig


def destination(config: EffectiveConfig) -> dict[str, str] | None:
    target = config.resolve_profile("memory.extract")
    provider = config.providers.get(target.provider_id or "")
    if not target.usable or provider is None or not target.model_id:
        return None
    try:
        host = urlsplit(provider.base_url or "").hostname
    except ValueError:
        return None
    ref = hashlib.sha256(json.dumps([
        "archive-review-v1", provider.provider_id, target.model_id, provider.kind, provider.base_url,
    ]).encode()).hexdigest()
    return {"model_id": target.model_id, "destination": host or provider.kind, "model_ref": ref}


def approved(config: EffectiveConfig, ref: str | None) -> bool:
    target = destination(config)
    return bool(ref and target and target["model_ref"] == ref)
