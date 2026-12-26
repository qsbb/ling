"""One explicitly approved original expression; no widening of another source's audience."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import (
    AgendaOriginalExpressionRow,
    ProactiveDraftBinding,
    ProactiveOpportunity,
)
from ling.ports.agenda import REASON_SCHEDULE_CONTACT

ORIGINAL_PREFIX = "original-expression:"
PUBLIC_RESULT = "public-result:"
WORK_INVITATION = "work-invitation:"


def origin_key(text: str) -> str:
    # Same words reauthorized for the same window are not a new contact request.
    stable_text = " ".join(unicodedata.normalize("NFC", text).split())
    return hashlib.sha256(stable_text.encode()).hexdigest()


def content_digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def source_ref(row: AgendaOriginalExpressionRow) -> str:
    return f"{ORIGINAL_PREFIX}{row.id}:{row.origin_key}:{row.content_digest}"


def original_need(reference: str | None) -> str | None:
    if not reference or not reference.startswith(ORIGINAL_PREFIX):
        return None
    parts = reference.removeprefix(ORIGINAL_PREFIX).split(":")
    return f"need:{parts[1]}" if len(parts) == 3 and len(parts[1]) == len(parts[2]) == 64 else None


def public_result_need(reference: str | None) -> str | None:
    if not reference or not reference.startswith(PUBLIC_RESULT):
        return None
    source, sep, digest = reference.removeprefix(PUBLIC_RESULT).partition(":")
    if not (source and sep and len(digest) == 64):
        return None
    return "need:" + hashlib.sha256(f"public-result:{source}".encode()).hexdigest()


def invitation_need(reference: str | None) -> str | None:
    """One explicit permission, not an original expression or a public work."""
    if not reference or not reference.startswith(WORK_INVITATION):
        return None
    work, _, event = reference.removeprefix(WORK_INVITATION).partition(":")
    if not work or not event.isascii() or not event.isdecimal() or len(event) > 10:
        return None
    return "need:" + content_digest(reference)


def opportunity_source(row: ProactiveOpportunity) -> str | None:
    if (
        row.reason_code != REASON_SCHEDULE_CONTACT
        or not (row.dedupe_key or "").startswith("schedule_contact:request:")
    ):
        return None
    try:
        payload = json.loads(row.reason)
    except ValueError:
        return None
    topic = payload.get("topic") if isinstance(payload, dict) else None
    if isinstance(topic, str) and (original_need(topic) or public_result_need(topic) or invitation_need(topic)):
        return topic
    return None


async def authorized_originals(
    db: AsyncSession, *, actor_id: str, window_id: str, subject_id: str, consent_revision: int,
    target_fingerprint: str, now: datetime, reference: str | None = None,
    window_start: datetime | None = None, window_end: datetime | None = None,
    exact_interval: bool = False, lock: bool = False,
) -> list[AgendaOriginalExpressionRow]:
    conditions = [
        AgendaOriginalExpressionRow.actor_id == actor_id,
        AgendaOriginalExpressionRow.window_id == window_id,
        AgendaOriginalExpressionRow.subject_id == subject_id,
        AgendaOriginalExpressionRow.consent_revision == consent_revision,
        AgendaOriginalExpressionRow.target_fingerprint == target_fingerprint,
        AgendaOriginalExpressionRow.revoked_at.is_(None),
        AgendaOriginalExpressionRow.expires_at > now,
    ]
    if reference is not None:
        if not original_need(reference):
            return []
        grant_id, key, digest = reference.removeprefix(ORIGINAL_PREFIX).split(":")
        conditions += [
            AgendaOriginalExpressionRow.id == grant_id,
            AgendaOriginalExpressionRow.origin_key == key,
            AgendaOriginalExpressionRow.content_digest == digest,
        ]
    if window_start is not None and window_end is not None:
        if exact_interval:
            conditions += [
                AgendaOriginalExpressionRow.starts_at <= window_start,
                AgendaOriginalExpressionRow.expires_at >= window_end,
            ]
        else:
            conditions += [
                AgendaOriginalExpressionRow.starts_at < window_end,
                AgendaOriginalExpressionRow.expires_at > window_start,
            ]
    else:
        conditions += [AgendaOriginalExpressionRow.starts_at <= now]
    query = select(AgendaOriginalExpressionRow).where(*conditions).order_by(
        AgendaOriginalExpressionRow.starts_at, AgendaOriginalExpressionRow.id,
    ).limit(4).execution_options(populate_existing=True)
    if lock:
        query = query.with_for_update(read=True)
    rows = await db.scalars(query)
    return [
        row for row in rows
        if row.approved_text and content_digest(row.approved_text) == row.content_digest
    ]


async def retire_pending_original_drafts(db: AsyncSession, row: AgendaOriginalExpressionRow) -> None:
    # Do not wait behind last-handoff locks or change a real sent/unknown operation.
    # A contending worker rechecks the source under its own authoritative lock.
    candidates = await db.scalars(select(ProactiveOpportunity).where(
        ProactiveOpportunity.actor_id == row.actor_id,
        ProactiveOpportunity.subject_id == row.subject_id,
        ProactiveOpportunity.target_window_id == row.window_id,
        ProactiveOpportunity.reason_code == REASON_SCHEDULE_CONTACT,
        ProactiveOpportunity.state.in_(("candidate", "bound_candidate", "dispatching")),
        ProactiveOpportunity.delivery_operation_id.is_(None),
        ProactiveOpportunity.delivery_state.is_(None),
    ).with_for_update(skip_locked=True).execution_options(populate_existing=True))
    reference = source_ref(row)
    for item in candidates:
        if opportunity_source(item) != reference:
            continue
        item.state = "rejected"
        item.rejected_reason = "原表达的分享许可已撤回"
        item.draft_text = None
        binding = await db.get(ProactiveDraftBinding, item.id)
        if binding is not None and binding.state == "ready":
            await db.delete(binding)
