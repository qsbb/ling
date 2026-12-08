"""Choose how an incoming visual is read, independently of its transport."""
from ling.domains.media.describe import VIDEO_PROFILE, VISION_PROFILE
from ling.ports.config import EffectiveConfig

VISUAL_KINDS = frozenset({"image", "emoji", "video"})


def use_dialogue_original(config: EffectiveConfig, kind: str) -> bool:
    """A truly empty role/slot is not a disabled, broken or temporarily failing specialist."""
    if kind not in VISUAL_KINDS or config.test_mode:
        return False
    resolved = config.resolve_profile(VIDEO_PROFILE if kind == "video" else VISION_PROFILE)
    slot = config.slots.get(resolved.slot or "")
    return (resolved.enabled and not resolved.usable and not resolved.requested_provider_id
            and not resolved.requested_model_id and not (slot and slot.configured))
