"""Sticker candidate persistence model."""

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, CheckConstraint, DateTime, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from ling.infra.db import Base


class StickerCandidate(Base):
    __tablename__ = "sticker_candidates"
    __table_args__ = (
        Index("uq_sticker_candidates_sha256", "sha256", unique=True),
        Index("ix_sticker_candidates_created_at", "created_at"),
        CheckConstraint(
            "status IN ('pending_tag', 'pending_review', 'approved', 'rejected', 'blocked')",
            name="ck_sticker_candidates_status",
        ),
        CheckConstraint("confidence BETWEEN 0 AND 1", name="ck_sticker_candidates_confidence"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64))
    storage_key: Mapped[str] = mapped_column(String(64))
    mime_type: Mapped[str] = mapped_column(String(64))
    source_group_id: Mapped[str] = mapped_column(String(64))
    seen_count: Mapped[int] = mapped_column(default=1, server_default="1")
    status: Mapped[str] = mapped_column(
        String(24), default="pending_tag", server_default="pending_tag"
    )
    emotion_tags: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    scene_hint: Mapped[str] = mapped_column(Text, default="", server_default="")
    caption: Mapped[str] = mapped_column(Text, default="", server_default="")
    confidence: Mapped[float | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    def to_dict(self) -> dict[str, Any]:
        return {column.name: getattr(self, column.name) for column in self.__table__.columns}
