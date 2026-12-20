"""Scope and provenance of a media description offered for retention."""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class MediaObservation:
    evidence_id: str
    kind: str
    subject_id: str
    window_id: str
    visibility: str
    source_event_id: str | None
    description: str
    description_origin: str | None
    created_at: datetime
    video_preview_verified: bool
