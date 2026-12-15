"""Only the actor's unbound life decisions can read these notes."""

from datetime import datetime

from sqlalchemy import JSON, DateTime, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from ling.infra.db import Base


class SolitudeReflection(Base):
    __tablename__ = "solitude_reflections"
    __table_args__ = (Index("ix_solitude_owner", "actor_id", "persona_id", "created_at"),)

    # Each proposal has one actual activity as its root. Keep the provenance, not
    # another copy of the work, the search request, or the provider's reasoning.
    activity_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    persona_id: Mapped[str] = mapped_column(String(64))
    parent_id: Mapped[str | None] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(16))
    text: Mapped[str | None] = mapped_column(Text)
    sources: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
