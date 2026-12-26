"""A single reader-authorized trial. Never an artifact on the original work."""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, ForeignKeyConstraint, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from ling.infra.db import Base


class WorkTrial(Base):
    __tablename__ = "work_trials"
    __table_args__ = (
        ForeignKeyConstraint(
            ["work_id", "invitation_seq"], ["work_events.work_id", "work_events.seq"], ondelete="CASCADE",
        ),
        Index("ix_work_trial_waiting", "actor_id", "state", "created_at"),
        Index("ix_work_trial_expiry", "actor_id", "expires_at"),
    )

    work_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    invitation_seq: Mapped[int]
    id: Mapped[str] = mapped_column(String(64), unique=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    subject_id: Mapped[str] = mapped_column(String(64), index=True)
    invitation_id: Mapped[str] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"))
    reply_id: Mapped[str] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"))
    source: Mapped[str] = mapped_column(String(64))
    authorization: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sealed: Mapped[str | None] = mapped_column(Text)
