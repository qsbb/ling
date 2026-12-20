"""Offer eligible media observations while their original descriptions are available."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import batched
from typing import Literal

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import MemoryProposal, Origin, Visibility
from ling.domains.media.service import (
    ORIGIN_MODEL,
    SEDIMENT_SLOT,
    readable_media_evidence,
    video_result_matches,
)
from ling.domains.memory.service import MemoryService
from ling.infra.models import MediaEvidenceRow, MediaReadJob
from ling.ports.media_observation import MediaObservation
from ling.settings.service import published_memory_policy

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


def _summary(item: MediaObservation) -> str:
    if item.kind == "video":
        label = "之前看过的视频预览" if item.video_preview_verified else "已有视频描述"
    else:
        kind = {"image": "图片", "audio": "语音", "emoji": "表情"}.get(item.kind, "东西")
        label = f"之前看过一个{kind}"
    return f"{label}（{item.created_at.date().isoformat()}）：{item.description.strip()}"


async def accept_media_observation(
    service: MemoryService,
    item: MediaObservation,
) -> Literal["written", "already", "skipped"]:
    """An existing record, even a tombstone, owns its original deduplication key."""
    if not item.source_event_id or item.description_origin == Origin.model_inference.value:
        return "skipped"
    key = f"media:{item.evidence_id}"
    if await service.already_proposed(turn_id=key, slot=SEDIMENT_SLOT):
        return "already"
    memory_id = await service.propose(
        MemoryProposal(
            proposal_id=f"media_sediment:{item.evidence_id}",
            kind="assertion",
            text=_summary(item),
            origin=Origin.external_observation,
            source_event_ids=[item.source_event_id],
            visibility=Visibility.window_private,
            confidence=0.6,
        ),
        subject_id=item.subject_id,
        source_window_id=item.window_id,
        source_visibility=item.visibility,
        turn_id=key,
        slot=SEDIMENT_SLOT,
        value=item.evidence_id,
    )
    return "written" if memory_id is not None else "skipped"


logger = logging.getLogger(__name__)


@dataclass
class SedimentOutcome:
    scanned: int = 0
    written: int = 0
    skipped: int = 0
    already: int = 0

    @property
    def did_something(self) -> bool:
        return self.written > 0


async def sediment_expired_evidence(
    session: AsyncSession,
    *,
    actor_id: str,
    now: datetime | None = None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    expire_margin_hours: int = DEFAULT_EXPIRE_MARGIN_HOURS,
) -> SedimentOutcome:
    items = await expiring_observations(
        session,
        actor_id=actor_id,
        now=now,
        lookback_days=lookback_days,
        expire_margin_hours=expire_margin_hours,
    )
    outcome = SedimentOutcome(scanned=len(items))
    if not items:
        return outcome
    service = MemoryService(session, policy=await published_memory_policy(session))
    for item in items:
        result = await accept_media_observation(service, item)
        if result == "already":
            outcome.already += 1
        elif result == "written":
            outcome.written += 1
        else:
            outcome.skipped += 1
    if outcome.written:
        logger.info(
            "媒体沉降扫描 %d 条，写入 %d 条记忆，跳过 %d 条，已有 %d 条",
            outcome.scanned,
            outcome.written,
            outcome.skipped,
            outcome.already,
        )
    return outcome
