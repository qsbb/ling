"""Optional, short-lived material for one private activity and one authorized scope."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo

from cryptography.exceptions import InvalidTag

from ling.contracts import computer_use as c
from ling.domains.desktop import computer_use as cu
from ling.infra.models import utcnow
from ling.infra.security import SecretBox
from ling.ports.model import ModelTarget


def grant_limit(grant, cfg, now: datetime) -> datetime | None:
    """What a new exploration can request. The actual activity can end sooner."""
    deadline = grant.policy.get("remember_until")
    if (
        not deadline
        or grant.policy["scope"]["kind"] == "field"
        or "life" not in grant.policy["purposes"]
        or not cfg.memory.max_injected_memories
        or cfg.memory.records_on_request
    ):
        return None
    end = datetime.fromisoformat(deadline)
    if grant.expires_at:
        end = min(end, grant.expires_at)
    return end if end > now else None


def until(grant, run, cfg, now: datetime) -> datetime | None:
    if run.source != "life" or run.check != "explore":
        return None
    end = grant_limit(grant, cfg, now)
    if not end:
        return None
    if run.expires_at:
        end = min(end, run.expires_at)
    end = min(end, run.created_at + timedelta(days=cfg.memory.max_retention_days))
    return end if end > now else None


def binding(run) -> list:
    return [
        run.id,
        run.actor_id,
        run.grant_id,
        run.grant_revision,
        run.binding["source_key"],
        run.binding["life_epoch"],
        run.binding["persona"],
        run.binding["source_step"],
    ]


def reflect(
    db, box, run, grant, cfg, obs: c.Observation, choice: c.Reflect, *, received_at: datetime
) -> None:
    now = utcnow()
    end = until(grant, run, cfg, now)
    target = next((t for t in obs.targets if t.target_ref == choice.target_ref), None)
    text = (target.name if choice.field == "name" else target.value) if target else ""
    if obs.frame or not end or not target or not text.strip() or not run.evidence.get("seen"):
        cu.transition(run, "paused", "reading_unavailable")
        return
    # Only an exact displayed field is testimony. Never persist a proposed quote or full tree.
    value = {
        "source": binding(run),
        # Inference may finish on a different day. Timestamp the input we received.
        "when": now.isoformat(),
        "received_at": received_at.isoformat(),
        "truncated": obs.truncated,
        "until": end.isoformat(),
        "witness": [obs.obs_id, target.target_ref, target.state_ref],
        "field": choice.field,
        "observed": text,
        "thought": choice.thought,
    }
    cu.end(db, run, "reflected", "explored")
    run.evidence = {**run.evidence, "reading_until": end.timestamp()}
    # end() first discards the temporary goal. Only the selected observation survives.
    run.sealed = box.encrypt(json.dumps(value, ensure_ascii=False))


@dataclass(frozen=True)
class Reading:
    run_id: str
    grant_id: str
    expires: datetime
    model: ModelTarget
    observed: str = field(repr=False)
    thought: str | None = field(repr=False)
    when: str
    received_at: str | None
    truncated: bool | None

    def excerpt(self, zone: tzinfo | None = None) -> dict:
        """A prior observation has neither an actionable target nor a current value."""

        def local(value: str) -> str:
            return datetime.fromisoformat(value).astimezone(zone).isoformat() if zone else value

        times: dict = {"选留时间": local(self.when)}
        if self.received_at:
            times["收到界面文字的时间"] = local(self.received_at)
            times["当时未读全控件或文字"] = self.truncated
        return {
            **times,
            "当时控件显示的片段，内容未经查证": self.observed,
        }

    def render(self, zone: tzinfo | None = None) -> dict:
        deadline = self.expires.astimezone(zone) if zone else self.expires
        return {
            **self.excerpt(zone),
            "当时的想法，可能有误": self.thought,
            "仅限当前活动使用至": deadline.isoformat(),
        }


async def source(db, settings, run, cfg, now: datetime) -> Reading | None:
    from ling.kernel import activity_computer, computer_use

    ident = run.id if run.evidence.get("reading_until") else run.binding.get("reading_id")
    if not ident or run.source != "life":
        return None
    origin = await db.get(cu.Run, ident, populate_existing=True)
    if (
        not origin
        or origin.state != "ended"
        or origin.reason != "reflected"
        or not origin.sealed
        or origin.source != "life"
        or origin.actor_id != run.actor_id
        or origin.actor_id != settings.actor_id
        or origin.grant_id != run.grant_id
        or origin.grant_revision != run.grant_revision
        or origin.binding["source_step"] > run.binding["source_step"]
        or any(
            origin.binding[k] != run.binding[k]
            for k in ("activity_id", "intent_id", "source_key", "persona", "life_epoch")
        )
        or origin.gate != computer_use.gate(settings, origin.binding)
        or cfg.persona_id != origin.binding["persona"]
    ):
        return None
    grant = await db.get(cu.Grant, origin.grant_id, populate_existing=True)
    device = await db.get(cu.Device, run.actor_id, populate_existing=True)
    if not grant or not await activity_computer.readable(db, settings, device, origin, now):
        return None
    end = until(grant, origin, cfg, now)
    target = cu.destination(cfg, cu.ACTION)
    resolved = cfg.resolve_profile(cu.ACTION)
    if (
        not end
        or not target
        or target.key != grant.policy["action_model"]
        or not resolved.provider_id
        or not resolved.model_id
        or not cfg.dialogue.tools_enabled
    ):
        return None
    try:
        value = cu.unseal(SecretBox(settings), origin)
        if value["source"] != binding(origin):
            return None
        end = min(end, datetime.fromisoformat(value["until"]))
        if now >= end:
            return None
        return Reading(
            origin.id,
            grant.id,
            end,
            ModelTarget(resolved.provider_id, resolved.model_id, cu.ACTION, cfg.revision),
            value["observed"],
            value["thought"],
            value["when"],
            value.get("received_at"),
            value.get("truncated"),
        )
    except (InvalidTag, ValueError, KeyError, TypeError):
        return None


async def recall(db, settings, row, now: datetime) -> Reading | None:
    from ling.kernel import activity_computer, solitude

    observation = row.checkpoint.get("observation") or {}
    if (
        row.state not in {"running", "paused"}
        or observation.get("tool") != activity_computer.ACTION
    ):
        return None
    if not await activity_computer.witnessed(db, settings, row, observation):
        return None
    run = await db.get(cu.Run, observation["run_id"])
    return await source(db, settings, run, await solitude.config(db, settings), now)
