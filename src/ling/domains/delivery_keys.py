"""Stable fingerprints shared by outbox producers and the consumers verifying delivery."""

import json
from hashlib import sha256

from ling.infra.models import Window


def digest(value) -> str:
    return sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def target_fingerprint(window: Window) -> str:
    """Bind a draft to the original route without retaining the platform address."""
    route = "" if window.channel == "web" else window.platform_reference
    value = [window.id, window.actor_id, window.subject_id, window.visibility, window.channel,
             window.origin_status, window.origin_scope, window.origin_instance_id, route]
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    return sha256(raw).hexdigest()
