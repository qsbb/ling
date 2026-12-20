"""Offer eligible media observations while their original descriptions are available."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import batched

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.media.service import ORIGIN_MODEL, readable_media_evidence, video_result_matches
from ling.infra.models import MediaEvidenceRow, MediaReadJob
from ling.ports.media_observation import MediaObservation

DEFAULT_LOOKBACK_DAYS = 30
DEFAULT_EXPIRE_MARGIN_HOURS = 24


async def expiring_observations(
    session: AsyncSession,
    *,
    actor_id: str,
    now: datetime | None = None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    expire_margin_hours: int = DEFAULT_EXPIRE_MARGIN_HOURS,
) -> list[MediaObservation]:
    """Keep cache expiry distinct from a hidden source or an obsolete consent revision."""
    moment = now or datetime.now(UTC)
    horizon = moment - timedelta(days=max(1, lookback_days))
    expiry_cut = moment + timedelta(hours=max(0, expire_margin_hours))
    rows = (
        await session.scalars(
            select(MediaEvidenceRow).where(
                MediaEvidenceRow.actor_id == actor_id,
                MediaEvidenceRow.description.is_not(None),
                readable_media_evidence(now=moment),
                MediaEvidenceRow.describe_failed_at.is_(None),
                or_(
                    MediaEvidenceRow.description_origin.is_(None),
                    MediaEvidenceRow.description_origin != ORIGIN_MODEL,
                ),
                MediaEvidenceRow.subject_id.is_not(None),
                MediaEvidenceRow.created_at >= horizon,
                or_(
                    MediaEvidenceRow.expires_at.is_(None), MediaEvidenceRow.expires_at <= expiry_cut
                ),
            )
        )
    ).all()

    # A caption may describe just the cover. Even a verified read can be sampled frames.
    videos = {row.id: row for row in rows if row.kind == "video"}
    reads: set[str] = set()
    for keys in batched(videos, 1000):
        jobs = await session.scalars(
            select(MediaReadJob).where(
                MediaReadJob.actor_id == actor_id,
                MediaReadJob.state == "succeeded",
                MediaReadJob.evidence_id.in_(keys),
            )
        )
        reads.update(
            job.evidence_id for job in jobs if video_result_matches(job, videos[job.evidence_id])
        )

    return [
        MediaObservation(
            evidence_id=row.id,
            kind=row.kind,
            subject_id=row.subject_id,
            window_id=row.window_id,
            visibility=row.visibility or "window_private",
            source_event_id=row.source_event_id,
            description=row.description,
            description_origin=row.description_origin,
            created_at=row.created_at,
            video_preview_verified=row.id in reads,
        )
        for row in rows
        if row.subject_id is not None and row.description is not None
    ]
