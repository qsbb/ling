"""Choose whole, already authorized facts after assembling the rest of a life request."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import replace

from ling.domains.agenda.observation import Observation, ObserveRequest
from ling.domains.agenda.observation_sources import observation_dependencies
from ling.kernel import life_persona
from ling.models.request_limits import estimate_text_tokens, json_headroom
from ling.ports.config import EffectiveConfig
from ling.ports.model import ModelTarget, ToolDefinition


def retainable(
    batch: Observation, request: ObserveRequest, existing: dict[str, str], *, limit: int,
) -> Observation:
    """Fit the provenance ledger before presenting optional originals to a private decision."""
    if len(set(existing) | set(observation_dependencies(batch, request))) <= limit:
        return batch
    chosen: set[str] = set()
    keys = set(existing) | set(observation_dependencies(batch.select(frozenset()), request))
    for item in batch.facts:
        if item.fact.required:
            continue
        extra = observation_dependencies(replace(batch, facts=(item,)), request).keys() - keys
        if not extra or len(keys) + len(extra) <= limit:
            chosen.add(item.alias)
            keys.update(extra)
    return batch.select(frozenset(chosen))


def fit_view(batch: Observation, accepts: Callable[[Observation], bool]) -> Observation:
    """Fit a view whose aliases also size the action menu, keeping the ranked prefix and all constraints."""
    if accepts(batch):
        return batch
    optional = [item.alias for item in batch.facts if not item.fact.required]
    low, high = 0, len(optional)
    while low + 1 < high:
        middle = (low + high) // 2
        if accepts(batch.select(frozenset(optional[:middle]))):
            low = middle
        else:
            high = middle
    return batch.select(frozenset(optional[:low]))


def fit(
    cfg: EffectiveConfig, profile: str, prompt: str, data: dict, batch: Observation, *,
    key: str = "facts", target: ModelTarget | None = None, tools: Sequence[ToolDefinition] = (),
    compact: bool = False,
) -> tuple[dict, Observation]:
    """Keep evidence, permission, choices and persona together. Only selected facts need checking later."""
    base = batch.select(frozenset())
    packet = life_persona.fit(
        cfg, profile, prompt, {**data, key: base.model_facts()}, target=target, tools=tools, compact=compact,
    )
    if base is batch:
        return packet, batch
    remaining = json_headroom(cfg, profile, prompt, packet, target=target, tools=tools, compact=compact)
    if remaining is None:
        return {**packet, key: batch.model_facts()}, batch

    selected: set[str] = set()
    for item in batch.facts:
        if remaining <= 0:
            break
        if item.fact.required:
            continue
        value = json.dumps(item.fact.model_value(item.alias), ensure_ascii=False,
                           separators=(",", ":") if compact else None)
        separator = ("," if compact else ", ") if selected or base.facts else ""
        size = estimate_text_tokens(separator + value)
        if size <= remaining:
            remaining -= size
            selected.add(item.alias)
    shown = batch.select(frozenset(selected))
    return {**packet, key: shown.model_facts()}, shown
