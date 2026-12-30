"""The same audience and complete conditions for private life decisions."""

from __future__ import annotations

import json
from collections.abc import Sequence

from ling.domains.persona.profile import legacy_narrative, render_entries, visible_entries
from ling.domains.persona.service import PersonaView
from ling.models.request_limits import (
    estimate_input_tokens,
    estimate_text_tokens,
    input_capacity,
    tool_tokens,
)
from ling.ports.config import EffectiveConfig
from ling.ports.model import ChatMessageIn, ModelTarget, ToolDefinition


def project(persona: PersonaView | None) -> dict:
    if persona is None:
        return {}
    entries = visible_entries(persona.profile, purpose="agenda", audience="background")
    # Keep the entry atomic up to the final request. An author can put newlines
    # inside a preference before its condition, example label or exception.
    profile = [render_entries((entry,)) for entry in entries if not entry.expression_only]
    material = {
        "角色": legacy_narrative(persona.system_prompt, entries),
        "适用设定": profile,
        "兴趣性格": persona.traits_for(entries),
        "个人边界": persona.boundaries,
    }
    return {key: value for key, value in material.items() if value}


def render(role: dict) -> dict:
    """Use the same text on the wire and when checking an outstanding work approval."""
    entries = role.get("适用设定")
    return {**role, "适用设定": "\n".join(entries)} if isinstance(entries, list) else role


def fit(
    cfg: EffectiveConfig, profile: str, prompt: str, data: dict, *,
    nested: str | None = None, target: ModelTarget | None = None,
    tools: Sequence[ToolDefinition] = (), compact: bool = False,
) -> dict:
    """Fit only this caller's role projection. Never cut permissions, evidence, choices or boundaries."""
    original = data[nested] if nested else data
    entries = original.get("适用设定", ())
    if isinstance(entries, str):
        entries = (entries,)
    narrative = original.get("角色")
    traits = original.get("兴趣性格")
    if not (entries or narrative or traits):
        return data

    def packet(role: dict) -> dict:
        return {**data, nested: role} if nested else role

    # Preserve the usual text format for the model, independent of how many
    # entries survived. Never parse the text back into preferences.
    full = packet(render(original))
    binding = target or cfg.resolve_profile(profile)
    provider = cfg.providers.get(binding.provider_id or "")
    if not provider or not binding.model_id:
        return full
    available, _ = input_capacity(provider, binding.model_id)
    if available is None:
        return full
    available -= tool_tokens(tools, parallel=False)
    separators = (",", ":") if compact else (", ", ": ")

    def cost(candidate: dict) -> int:
        return estimate_input_tokens((
            ChatMessageIn("system", prompt),
            ChatMessageIn("user", json.dumps(candidate, ensure_ascii=False, separators=separators)),
        ))

    if cost(full) <= available:
        return full
    optional = {"角色", "适用设定", "兴趣性格"}
    kept = {key: value for key, value in original.items() if key not in optional}
    kept["人设范围"] = "窗口有限，只展示放得下的完整设定。未展示的内容不能推断为偏好或许可。"
    # Deadline and capacity are still enforced by the router. A mandatory
    # observation that is too big cannot become a different, smaller fact.
    room = available - cost(packet(kept))
    if room < 0:
        kept.pop("人设范围")
        return packet(kept)

    def include(key: str, value: object) -> None:
        nonlocal room
        if not value or room <= 0:
            return
        # Price the complete field with the router's estimator. The large
        # evidence packet itself is serialized only twice.
        pair = json.dumps({key: value}, ensure_ascii=False, separators=separators)
        size = estimate_text_tokens(separators[0] + pair[1:-1])
        if size <= room:
            kept[key] = value
            room -= size

    include("兴趣性格", traits)
    if entries and room > 0:
        prefix = json.dumps({"适用设定": ""}, ensure_ascii=False, separators=separators)
        remaining = room - estimate_text_tokens(separators[0] + prefix[1:-1])
        selected: list[str] = []
        for entry in entries:
            segment = ("\n" if selected else "") + entry
            size = estimate_text_tokens(json.dumps(segment, ensure_ascii=False)[1:-1])
            if size <= remaining:
                selected.append(entry)
                remaining -= size
        include("适用设定", "\n".join(selected))
    # Legacy prose can qualify an earlier sentence much later. Don't turn its
    # first few lines into a new unconditional instruction.
    include("角色", narrative)
    # Keep the opening guidance and the final choice in their original positions.
    ordered: dict = {}
    for key in original:
        if key in optional:
            ordered["人设范围"] = kept["人设范围"]
        if key in kept:
            ordered[key] = kept[key]
    return packet(ordered)
