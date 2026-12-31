"""Human preview of a retained platform attachment. Never grants model access."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, select

from ling.domains.media.chat_video import video_file
from ling.infra.memory_privacy import hidden_media_source
from ling.infra.models import MediaEvidenceRow, MessageAttachment, utcnow


def attachments(actor: str, window: str):
    """Batch both evidence retention and the source check for a whole page."""
    return (
        select(MessageAttachment, MediaEvidenceRow, hidden_media_source())
        .outerjoin(MediaEvidenceRow, and_(
            MediaEvidenceRow.id == MessageAttachment.evidence_id,
            MediaEvidenceRow.actor_id == MessageAttachment.actor_id,
            MediaEvidenceRow.window_id == MessageAttachment.window_id,
            MediaEvidenceRow.kind == MessageAttachment.kind,
        ))
        .where(MessageAttachment.actor_id == actor, MessageAttachment.window_id == window)
    )


@dataclass(frozen=True)
class Preview:
    version: str
    expires: datetime | None
    reason: str | None
    local: str | None
    remote: str | None


def preview(row: MessageAttachment, evidence: MediaEvidenceRow | None, hidden: bool) -> Preview:
    refs = row.platform_ref or {}
    bound = evidence.media_ref if evidence else None
    end = min((date for date in (row.expires_at, evidence.expires_at if evidence else None)
               if date is not None), default=None)
    # Only the opaque fingerprint can cross the HTTP boundary. Changing an attachment
    # in place invalidates the old rendering even if its public path stays identical.
    version = hashlib.sha256(json.dumps((
        row.id, row.message_id, row.window_id, row.content_sha256, row.kind, row.display_name,
        row.size_bytes, row.ordinal, refs, row.evidence_id,
        bound, end.isoformat() if end else None,
    ), sort_keys=True).encode()).hexdigest()[:24]
    local = bound if bound and bound.startswith("file:") else None
    remote = next((src for src in (bound, refs.get("media_ref"), refs.get("url"))
                   if isinstance(src, str) and src.startswith(("https://", "http://"))), None)
    reason = None
    if end is not None and end <= utcnow():
        reason = "expired"
    elif (row.evidence_id or refs.get("evidence_bound")) and (evidence is None or hidden):
        reason = "evidence_lost"
    elif video_file(row.kind, row.display_name):
        if not refs.get("file_id") or refs.get("segment_type") != "file":
            reason = "missing"
    elif local is None and remote is None and not (
        row.kind == "video" and (refs.get("media_ref") or refs.get("history_lookup"))
    ):
        reason = "missing"
    return Preview(version, end, reason, local, remote)
