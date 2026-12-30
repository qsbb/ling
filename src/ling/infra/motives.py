"""Private, revisable motives; not plans, activities, or permission grants."""

from datetime import datetime

from sqlalchemy import JSON, CheckConstraint, DateTime, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from ling.infra.db import Base


class LifeMotive(Base):
    __tablename__ = "life_motives"
    __table_args__ = (
        CheckConstraint("state IN ('active','shelved','closed','satisfied','erased')", name="ck_motive_state"),
        CheckConstraint("revision > 0 AND privacy_revision > 0", name="ck_motive_versions"),
        CheckConstraint(
            "(state IN ('active','shelved')) = (text IS NOT NULL)",
            name="ck_motive_retained_text",
        ),
        Index("ix_life_motives_owner_state", "actor_id", "persona_id", "state", "updated_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    persona_id: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16))
    text: Mapped[str | None] = mapped_column(Text)
    tension: Mapped[str | None] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(Integer)
    privacy_revision: Mapped[int] = mapped_column(Integer)
    sources: Mapped[dict[str, str]] = mapped_column(JSON)
    # Retained access proofs only, never old text or old reservations.
    prior_sources: Mapped[dict[str, dict[str, str]] | None] = mapped_column(JSON(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
