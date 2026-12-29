"""Author edits for a group and an effective persona. The original account settings never move."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.group_audience import group_binding
from ling.domains.memory.group_advice import read_advice
from ling.domains.relationship.settings import current_setting
from ling.infra.group_identity import Route, current_group
from ling.infra.models import GroupIdentity, RelationshipSetting, Window
from ling.infra.security import new_id

FIELDS = ("relationship", "impression", "advice")


def _version(*args: object) -> str:
    return hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest()


def _stored(group: GroupIdentity, persona: str) -> dict:
    return ((group.settings or {}).get("contexts") or {}).get(persona, {})


async def effective(db: AsyncSession, window: Window) -> dict:
    group = await current_group(db, window.id)
    if not group or not (group.settings or {}).get("contexts"):
        return {}
    binding = await group_binding(db, window, None)
    return _stored(group, binding.persona_id) if binding else {}


@dataclass(frozen=True)
class StartingFields:
    relationship: str
    impression: str
    revision: str


async def starting_fields(
    db: AsyncSession, window: Window, row: RelationshipSetting | None,
) -> StartingFields | RelationshipSetting | None:
    stored = await effective(db, window)
    if not any(stored.get(key) is not None for key in ("relationship", "impression")):
        return row

    def value(key: str) -> str:
        if stored.get(key) is not None:
            return stored[key]
        return getattr(row, key, "") or ""

    return StartingFields(
        value("relationship"), value("impression"),
        _version(stored["revision"], row.revision if row else None),
    )


async def inspect_context(
    db: AsyncSession, group: GroupIdentity, entries: list[Route], *, window_id: str,
) -> dict | None:
    eligible = {r.window.id: r for r in entries if not r.source.excluded and r.source.evidence == "native"
                and r.source.through_sequence is None}
    if window_id not in eligible:
        return None
    selected = await group_binding(db, eligible[window_id].window, None, historical=True)
    if not selected:
        return None
    accounts = []
    versions = []
    for wid in sorted(eligible):
        item = eligible[wid]
        w = item.window
        original = await group_binding(db, w, selected.persona_id, historical=True)
        if not original:
            continue
        row = await current_setting(db, group.actor_id, window=w)
        advice = await read_advice(db, w)
        versions.append([wid, original.proof, row.revision if row else None, advice.revision if advice else None])
        accounts.append({
            "window": wid, "receiver": item.source.receiver, "instance": item.source.instance,
            "relationship": row.relationship if row else "", "impression": row.impression if row else "",
            "advice": advice.text if advice else "",
        })
    fields = _stored(group, selected.persona_id)
    return {
        "group": group.id, "window": window_id, "persona": selected.persona_id, "accounts": accounts,
        "shared": {key: fields.get(key) for key in FIELDS},
        "revision": _version(group.id, group.revision, selected.persona_id, fields, versions),
    }


def apply_context(group: GroupIdentity, current: dict, fields: dict) -> bool:
    # None keeps individual settings, an empty string is an explicit, versioned clearing.
    if current["shared"] == fields:
        return False
    settings = dict(group.settings or {})
    contexts = dict(settings.get("contexts", {}))
    contexts[current["persona"]] = {**fields, "revision": new_id("gctx")}
    settings["contexts"] = contexts
    group.settings = settings
    group.revision += 1
    return True


async def advice_and_version(db: AsyncSession, window: Window) -> tuple[str | None, str | None]:
    """Read the text and its dependency together so a concurrent edit cannot mix versions."""
    shared = await effective(db, window)
    if shared.get("advice") is not None:
        text, version = shared["advice"], shared["revision"]
    else:
        local = await read_advice(db, window)
        if not local:
            return None, None
        text, version = local.text, local.revision
    return text, "group_advice:" + _version(window.id, version) if text else None


async def advice_ref(db: AsyncSession, window: Window) -> str | None:
    return (await advice_and_version(db, window))[1]
