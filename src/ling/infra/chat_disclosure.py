"""Explicit, revision-pinned grants. No text or evidence in the grant ledger."""
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from ling.infra.db import Base


class ChatDisclosureGrant(Base):
    __tablename__ = "chat_disclosure_grants"
    __table_args__ = (
        CheckConstraint("level IN ('none','busy','summary','detail')", name="ck_chat_disclosure_level"),
    )

    window_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_ref: Mapped[str] = mapped_column(String(240), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(64))
    actor_id: Mapped[str] = mapped_column(String(64))
    subject_id: Mapped[str] = mapped_column(String(64))
    persona_id: Mapped[str] = mapped_column(String(64))
    persona_revision: Mapped[int] = mapped_column(Integer)
    policy_revision: Mapped[int] = mapped_column(Integer)
    forget_generation: Mapped[int] = mapped_column(Integer)
    source_revision: Mapped[int] = mapped_column(Integer)
    revision: Mapped[int] = mapped_column(Integer)
    level: Mapped[str] = mapped_column(String(16))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
