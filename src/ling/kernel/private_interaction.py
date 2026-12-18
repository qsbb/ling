"""Combine the private choice and spoken reply on a single authorized text turn."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from ling.domains.persona.profile import visible_entries
from ling.kernel.autonomy import Followup
from ling.ports.config import BindingMode
from ling.ports.model import ProviderKind, kind_supports_profile

if TYPE_CHECKING:
    from ling.ports.config import EffectiveConfig
    from ling.settings.window_policy import RuntimeWindowSnapshot


def can_share_dialogue(
    snapshot: RuntimeWindowSnapshot, text: str, speech: EffectiveConfig | None = None,
) -> bool:
    """Use a common prompt only when both decisions can see the same material."""
    config = snapshot.config
    if speech and (speech.model_routing.paused or speech.model_routing.choice(speech.speech_endpoint or "")[1]):
        return False
    if (not config.dialogue.private_may_stay_silent or config.dialogue.direct_inbound_debug
            or text.lstrip().startswith("/") or "://" in text):
        return False
    action = config.profiles.get("life.action")
    binding = config.profiles.get("dialogue.fast")
    # Only a shared source permits combining. Equal model IDs on separate bindings
    # must not silently change which prompt the decision receives.
    both_default = bool(
        action and binding and action.mode is BindingMode.default and binding.mode is BindingMode.default
    )
    if action is not None and (not action.enabled or not (action.follows_slot or both_default)):
        return False
    talk = config.routing_binding("dialogue.fast")
    if talk and talk.fallback_provider_id and not both_default:
        # Legacy action inheritance grants access to the primary only. Two explicit
        # default selections share the same authorization for both candidates.
        return False
    target = config.resolve_profile("dialogue.fast")
    provider = config.providers.get(target.provider_id or "")
    # The deterministic echo adapter cannot interpret action markers.
    if (not target.usable or not provider or provider.kind == ProviderKind.fake
            or not kind_supports_profile(provider.kind, "dialogue.fast")):
        return False
    persona = snapshot.persona.view
    if persona:
        entries = visible_entries(persona.profile, purpose="dialogue", audience="private")
        if any(entry.section == "expression" for entry in entries):
            # Expression-only instructions are deliberately invisible during choice.
            return False
    return True


PRIVATE_CHOICE_PROMPT = (
    "结合人设和处境决定这轮是否开口。回复时直接写给对方，不必解释选择。"
)


class FollowupStream:
    """Remove private intent markers before any text reaches streaming or delivery.

    Only the first, leading marker may create an intent. Its subject must come
    from the current message, never from a retrieved memory or tool result.
    """

    def __init__(self) -> None:
        self._pending = ""
        self._prefix = True
        self._candidate: tuple[int, str] | None = None

    def feed(self, delta: str) -> str:
        text = self._pending + delta
        self._pending = ""
        visible = []
        while text:
            start = text.find("<<再提")
            if start < 0:
                for size in (3, 2, 1):
                    if text.endswith("<<再提"[:size]):
                        self._pending, text = text[-size:], text[:-size]
                        break
                visible.append(text)
                if text.strip():
                    self._prefix = False
                break
            visible.append(text[:start])
            end = text.find(">>", start)
            if end < 0:
                self._pending = text[start:]
                if text[:start].strip():
                    self._prefix = False
                break
            match = re.fullmatch(r"<<再提[ \t]+([0-9]{1,4})[ \t]+([^<>\n\r]{1,60})>>", text[start:end+2])
            if self._prefix and not text[:start].strip() and match:
                self._candidate = int(match[1]), match[2].strip()
            else:
                self._candidate = None
            self._prefix = False
            text = text[end+2:]
        return "".join(visible)

    def finish(self) -> str:
        # Preserve a literal comparison sign or shift operator at the end of ordinary text.
        if self._pending in {"<", "<<"}:
            tail, self._pending = self._pending, ""
            return tail
        return ""

    def select(self, candidate: tuple[int, str] | None) -> None:
        """A typed choice overrides any legacy text collected while filtering."""
        self._candidate = candidate

    def followup(self, source: str) -> Followup | None:
        if not self._candidate or self._pending:
            return None
        minutes, topic = self._candidate
        if not 1 <= minutes <= 1440 or not topic or topic not in source:
            return None
        return Followup(after_minutes=minutes, goal=f"想和对方继续聊聊「{topic}」")
