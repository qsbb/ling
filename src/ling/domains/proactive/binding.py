"""Short-transaction claims and settings bindings for proactive drafts."""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, delete, or_, select

from ling.domains.delivery_keys import target_fingerprint
from ling.domains.proactive.sources import (
    CONTACT_DEFERRED,
    REASON_ACTIVITY_DONE,
    RECONSIDER_AT_DUE,
    private_followup,
)
from ling.infra.models import ProactiveDraftBinding, ProactiveOpportunity, Window, utcnow

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement
    from sqlalchemy.ext.asyncio import AsyncSession

    from ling.settings.window_policy import RuntimeWindowSnapshot

CLAIM_STALE_SECONDS = 600
_DIALOGUE_FIELDS = (
    "private_may_stay_silent",
    "group_attention_deferred", "group_turn_budget", "rest_may_skip",
)


@dataclass(frozen=True)
class DraftClaim:
    opportunity_id: str
    token: str
    subject_id: str


def dialogue_sources(snapshot: dict[str, Any]) -> list[str]:
    """Keep the same revocable references on a text reply and a voice reply."""
    references = list(snapshot.get("turn_sources") or ())
    context = snapshot.get("activity_context") or {}
    for field, prefix in (("relationship_setting", "relationship_setting:"), ("experience", "gist:")):
        ref = context.get(field)
        if isinstance(ref, str) and ref.startswith(prefix):
            references.append(ref)
    return list(dict.fromkeys(references))


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def snapshot_metadata(snapshot: RuntimeWindowSnapshot) -> dict[str, Any]:
    """只记录草稿生效配置的来源和值，不记录人格正文或密钥。"""
    selected = snapshot.resolved.persona_id.value
    persona = snapshot.persona.view
    if persona is not None and persona.persona_id != selected:
        raise ValueError("人格快照与已解析的设置不一致")
    if persona is not None:
        status = "resolved"
    elif selected is None:
        status = "none"
    else:
        status = "unavailable"
    fields = {}
    for name in ("persona_id", *_DIALOGUE_FIELDS):
        field = getattr(snapshot.resolved, name)
        fields[name] = {"value": field.value, "source": field.source}
    return {
        "global_revision": snapshot.global_revision,
        "instance_revision": snapshot.instance_revision,
        "window_revision": snapshot.session_revision,
        "origin": snapshot.origin_status,
        "instance_scope": snapshot.instance_scope,
        "instance_id": snapshot.instance_id,
        "persona_id": selected,
        "persona_revision": snapshot.persona_revision,
        "profile_digest": hashlib.sha256(persona.profile.model_dump_json().encode()).hexdigest()
        if persona is not None and persona.profile is not None else None,
        "persona_status": status,
        "voice_willingness": snapshot.config.dialogue.voice_willingness,
        "voice_preference_digest": hashlib.sha256(snapshot.config.dialogue.voice_preference.encode()).hexdigest()
        if snapshot.config.dialogue.voice_preference else None,
        "fields": fields,
    }


def equivalent_settings(recorded: dict[str, Any], current: dict[str, Any]) -> bool:
    """Conservative fallback: unavailable persona data is never assumed equal."""
    if recorded.get("persona_status") not in {"none", "resolved"}:
        return False
    if any(recorded.get(key) != current.get(key) for key in (
        "persona_status", "persona_id", "persona_revision", "profile_digest", "voice_willingness",
        "voice_preference_digest",
    )):
        return False
    old_fields, new_fields = recorded.get("fields"), current.get("fields")
    if not isinstance(old_fields, dict) or not isinstance(new_fields, dict):
        return False
    for key in _DIALOGUE_FIELDS:
        old, new = old_fields.get(key), new_fields.get(key)
        if not isinstance(old, dict) or not isinstance(new, dict) or "value" not in old or "value" not in new:
            return False
        if type(old["value"]) is not type(new["value"]) or old["value"] != new["value"]:
            return False
    return True


def draft_time_allowed(now: datetime) -> ColumnElement[bool]:
    """预约可提前起草。生活分享或已决定等待的机会，到点再做下一次决定。"""
    return or_(
        ProactiveOpportunity.not_before.is_(None),
        ProactiveOpportunity.not_before <= now,
        and_(
            *(ProactiveOpportunity.reason_code.is_distinct_from(code) for code in RECONSIDER_AT_DUE),
            ProactiveOpportunity.last_gate_allowed.is_not(False),
        ),
    )


async def claim_draft(
    session: AsyncSession, *, opportunity_id: str, actor_id: str, now: datetime | None = None,
) -> DraftClaim | None:
    """Claim before any model call; caller commits this short transaction."""
    moment = now or utcnow()
    opportunity = await session.scalar(
        select(ProactiveOpportunity).where(
            ProactiveOpportunity.id == opportunity_id, draft_time_allowed(moment),
        ).with_for_update().execution_options(populate_existing=True)
    )
    if (
        opportunity is None or opportunity.actor_id != actor_id or opportunity.state not in {"candidate", "drafting"}
        or opportunity.draft_text is not None or _aware(opportunity.expires_at) <= _aware(moment)
    ):
        return None
    binding = await session.get(ProactiveDraftBinding, opportunity_id, populate_existing=True)
    if binding is not None:
        stale = _aware(binding.updated_at) <= _aware(moment) - timedelta(seconds=CLAIM_STALE_SECONDS)
        if not stale or binding.state in {"ready", "uncertain", "cancelled"}:
            return None
        if binding.state == "generating":
            # An abandoned tool-free choice is safe to resume. Once a
            # speaking turn could have acted, keep the original uncertainty.
            if (binding.snapshot or {}).get("choosing") is True:
                binding.state = "preparing"
            else:
                binding.state = "uncertain"
                binding.updated_at = moment
                await session.flush()
                return None
        if binding.state != "preparing":
            return None
    token = secrets.token_hex(16)
    if binding is None:
        if opportunity.state != "candidate":
            return None
        binding = ProactiveDraftBinding(
            opportunity_id=opportunity_id, claim_token=token, state="preparing", updated_at=moment,
        )
        session.add(binding)
    else:
        binding.claim_token = token
        binding.updated_at = moment
        binding.target_window_id = None
        binding.snapshot = None
    opportunity.state = "drafting"
    await session.flush()
    return DraftClaim(opportunity_id=opportunity_id, token=token, subject_id=opportunity.subject_id)


async def begin_generation(
    session: AsyncSession, *, claim: DraftClaim, snapshot: RuntimeWindowSnapshot,
    actor_id: str, target_window_id: str, expected_target: str, now: datetime | None = None,
    activity_context: dict[str, str | None] | None = None,
) -> bool:
    """Persist the target and uncertainty boundary before invoking the model."""
    moment = now or utcnow()
    opportunity = await session.scalar(
        select(ProactiveOpportunity).where(ProactiveOpportunity.id == claim.opportunity_id).with_for_update()
    )
    binding = await session.get(ProactiveDraftBinding, claim.opportunity_id, populate_existing=True)
    target = await session.scalar(
        select(Window).where(Window.id == target_window_id).with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        opportunity is None or opportunity.actor_id != actor_id or opportunity.subject_id != claim.subject_id
        or opportunity.state != "drafting" or opportunity.draft_text is not None
        or _aware(opportunity.expires_at) <= _aware(moment) or binding is None
        or binding.claim_token != claim.token or binding.state != "preparing"
        or target is None or target.actor_id != actor_id or target.subject_id != claim.subject_id
        or target.visibility != "subject_private" or target.archived
        or target_fingerprint(target) != expected_target
        or target.origin_status != snapshot.origin_status
        or target.origin_scope != snapshot.instance_scope
        or target.origin_instance_id != snapshot.instance_id
    ):
        return False
    binding.state = "generating"
    binding.target_window_id = target.id
    binding.snapshot = {**snapshot_metadata(snapshot), "target_fingerprint": expected_target}
    if private_followup(opportunity) or opportunity.reason_code in RECONSIDER_AT_DUE:
        binding.snapshot["choosing"] = True
    if activity_context is not None:
        binding.snapshot["activity_context"] = activity_context
    binding.updated_at = moment
    await session.flush()
    return True


async def begin_followup_turn(session: AsyncSession, *, claim: DraftClaim) -> bool:
    """Fence out a delayed choice after a newer worker reclaimed it."""
    row = await session.get(ProactiveOpportunity, claim.opportunity_id, with_for_update=True)
    binding = await session.get(ProactiveDraftBinding, claim.opportunity_id, populate_existing=True)
    if (not row or row.state != "drafting" or not binding or binding.claim_token != claim.token
            or binding.state != "generating" or (binding.snapshot or {}).get("choosing") is not True):
        return False
    binding.snapshot = {key: value for key, value in (binding.snapshot or {}).items() if key != "choosing"}
    binding.updated_at = utcnow()
    return True


async def release_preparing(session: AsyncSession, *, claim: DraftClaim) -> None:
    opportunity = await session.scalar(
        select(ProactiveOpportunity).where(ProactiveOpportunity.id == claim.opportunity_id).with_for_update()
    )
    result = await session.execute(delete(ProactiveDraftBinding).where(
        ProactiveDraftBinding.opportunity_id == claim.opportunity_id,
        ProactiveDraftBinding.claim_token == claim.token,
        ProactiveDraftBinding.state == "preparing",
    ))
    if getattr(result, "rowcount", 0) and opportunity is not None and opportunity.state == "drafting":
        opportunity.state = "candidate"


async def finish_generation(
    session: AsyncSession, *, claim: DraftClaim, text: str | None, modality: str = "text",
    failure_reason: str | None = None, now: datetime | None = None,
    reconsider_at: datetime | None = None, defer_reason: str | None = None, decline_reason: str | None = None,
    turn_metadata: dict[str, Any] | None = None,
) -> str:
    """Commit text and binding together, or retain an uncertain model result."""
    moment = now or utcnow()
    opportunity = await session.scalar(
        select(ProactiveOpportunity).where(ProactiveOpportunity.id == claim.opportunity_id).with_for_update()
    )
    binding = await session.get(ProactiveDraftBinding, claim.opportunity_id, populate_existing=True)
    if binding is None or binding.claim_token != claim.token or binding.state != "generating":
        return "lost"
    if (text is None and reconsider_at is None and not (decline_reason or failure_reason)
            and (binding.snapshot or {}).get("choosing") is True):
        # A graceful worker shutdown can interrupt the same tool-free step
        # as a crash. No outgoing turn was allowed to begin.
        reconsider_at, defer_reason = moment, "主动联系判断中断，稍后重新评估"
    if (opportunity is None or opportunity.state != "drafting" or opportunity.draft_text is not None
            or _aware(opportunity.expires_at) <= _aware(moment)):
        binding.state = "cancelled"
    elif turn_metadata is not None and (
        not binding.target_window_id or opportunity.target_window_id not in (None, binding.target_window_id)
    ):
        binding.state = "cancelled"
        opportunity.state = "rejected"
        opportunity.rejected_reason = "原私聊窗口已变化"
    elif reconsider_at is not None:
        opportunity.state = "candidate"
        if opportunity.reason_code != REASON_ACTIVITY_DONE:
            opportunity.last_gate_at, opportunity.last_gate_allowed = moment, False
            opportunity.last_gate_reasons = [defer_reason or CONTACT_DEFERRED]
            context = (binding.snapshot or {}).get("activity_context") or {}
            if defer_reason is None and "invitation_remark" in context:
                # This is her decision, not the scheduler's next retry. Keep
                # just the times and a revocable reference to what she heard.
                metadata = json.loads(opportunity.reason)
                metadata["review"] = {
                    "at": moment.isoformat(), "requested": reconsider_at.isoformat(),
                    "remark": context["invitation_remark"],
                }
                opportunity.reason = json.dumps(metadata, ensure_ascii=False)
            if opportunity.not_before is not None:
                reconsider_at = max(reconsider_at, opportunity.not_before)
        opportunity.not_before = min(reconsider_at, opportunity.expires_at)
        await session.delete(binding)
        await session.flush()
        return "deferred"
    elif decline_reason:
        binding.state = "cancelled"
        opportunity.state = "rejected"
        opportunity.rejected_reason = decline_reason
    elif failure_reason:
        binding.state = "cancelled"
        opportunity.state = "failed"
        opportunity.rejected_reason = failure_reason
    elif text is None or not text.strip() or modality not in {"text", "voice"}:
        binding.state = "uncertain"
    else:
        if turn_metadata is not None:
            # A dialogue turn has seen this window's private context. Equivalence
            # of persona settings cannot authorize its words in a different one.
            opportunity.target_window_id = binding.target_window_id
            binding.snapshot = {**(binding.snapshot or {}), **turn_metadata}
        opportunity.state = "bound_candidate"
        opportunity.draft_text = text
        opportunity.output_modality = modality
        # The database guard accepts this transition only while the matching
        # binding is still generating; commit the two writes together.
        await session.flush([opportunity])
        binding.state = "ready"
    binding.updated_at = moment
    await session.flush()
    return binding.state
