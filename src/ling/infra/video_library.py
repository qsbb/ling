"""Owner-scoped video references. No platform credentials, raw URLs or media in activities."""

from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from ling.infra.db import Base
from ling.infra.models import TimestampMixin, utcnow


class VideoItem(Base, TimestampMixin):
    __tablename__ = "video_items"
    __table_args__ = (
        UniqueConstraint("actor_id", "subject_id", "platform", "source_key", name="uq_video_source"),
        Index("ix_video_library", "actor_id", "subject_id", "platform", "updated_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    # Empty only for the actor's own public searches. Never merge an owner's notes into those.
    subject_id: Mapped[str] = mapped_column(String(64))
    platform: Mapped[str] = mapped_column(String(24))
    source_key: Mapped[str] = mapped_column(String(160))
    title: Mapped[str] = mapped_column(String(240))
    author: Mapped[str] = mapped_column(String(120))
    details: Mapped[dict] = mapped_column(JSON)
    saved: Mapped[bool] = mapped_column(Boolean, default=False)
    favorite: Mapped[bool] = mapped_column(Boolean, default=False)
    hidden: Mapped[bool] = mapped_column(Boolean, default=False)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    progress: Mapped[dict] = mapped_column(JSON, default=dict)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class VideoSuggestion(Base, TimestampMixin):
    __tablename__ = "video_suggestions"
    __table_args__ = (UniqueConstraint("item_id", "start_sec", name="uq_video_suggestion"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("video_items.id", ondelete="CASCADE"))
    start_sec: Mapped[int] = mapped_column(Integer)
    message: Mapped[str] = mapped_column(String(300))
    state: Mapped[str] = mapped_column(String(24))


class VideoObservation(Base):
    __tablename__ = "video_observations"
    __table_args__ = (Index("ix_video_history", "item_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("video_items.id", ondelete="CASCADE"))
    activity_id: Mapped[str] = mapped_column(String(64), index=True)
    evidence: Mapped[dict] = mapped_column(JSON)
    persona_id: Mapped[str | None] = mapped_column(String(64))
    media_grant: Mapped[list[int] | None] = mapped_column(JSON(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class VideoReview(Base):
    """A single Web turn borrows a witness. No excerpt is copied onto the turn."""

    __tablename__ = "video_reviews"

    turn_id: Mapped[str] = mapped_column(ForeignKey("turns.id", ondelete="CASCADE"), primary_key=True)
    observation_id: Mapped[str] = mapped_column(
        ForeignKey("video_observations.id", ondelete="CASCADE"), index=True,
    )
    subject_id: Mapped[str] = mapped_column(String(64), index=True)
    stamp: Mapped[str] = mapped_column(String(64))


class VideoSamples(Base):
    """Only explicitly supplied local clips. Never copy platform downloads here."""

    __tablename__ = "video_samples"

    item_id: Mapped[str] = mapped_column(ForeignKey("video_items.id", ondelete="CASCADE"), primary_key=True)
    positions_ms: Mapped[list[int]] = mapped_column(ARRAY(Integer))
    frames: Mapped[list[bytes]] = mapped_column(ARRAY(LargeBinary))
