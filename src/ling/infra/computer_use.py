"""Persistent control and evidence. Pixels, target lists and keystrokes stay on the live link."""

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ling.infra.db import Base


class ComputerGrant(Base):
    __tablename__ = "computer_grants"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(ForeignKey("desktop_devices.actor_id"), index=True)
    owner: Mapped[str] = mapped_column(String(64))
    pairing_rev: Mapped[int] = mapped_column(Integer)
    revision: Mapped[int] = mapped_column(Integer)
    scope_ref: Mapped[str] = mapped_column(String(64))
    policy: Mapped[dict] = mapped_column(JSON)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ComputerRun(Base):
    __tablename__ = "computer_runs"
    __table_args__ = (
        UniqueConstraint("actor_id", "request_key", name="uq_computer_request"),
        Index("ix_computer_queue", "actor_id", "state", "created_at"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(ForeignKey("desktop_devices.actor_id"))
    grant_id: Mapped[str] = mapped_column(ForeignKey("computer_grants.id"))
    grant_revision: Mapped[int] = mapped_column(Integer)
    request_key: Mapped[str] = mapped_column(String(64))
    request_digest: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(12))
    binding: Mapped[dict] = mapped_column(JSON)
    gate: Mapped[str] = mapped_column(Text)
    sealed: Mapped[str] = mapped_column(Text)
    check: Mapped[str] = mapped_column(String(16))
    state: Mapped[str] = mapped_column(String(16))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    epoch: Mapped[int] = mapped_column(Integer, default=0)
    seq: Mapped[int] = mapped_column(Integer, default=0)
    reason: Mapped[str] = mapped_column(String(48), default="")
    outcome: Mapped[str] = mapped_column(String(24), default="")
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)
    decision: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ComputerStep(Base):
    __tablename__ = "computer_steps"
    __table_args__ = (
        UniqueConstraint("run_id", "seq", name="uq_computer_step"),
        Index("ix_computer_pending", "run_id", "phase"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("computer_runs.id"))
    seq: Mapped[int] = mapped_column(Integer)
    epoch: Mapped[int] = mapped_column(Integer)
    revision: Mapped[int] = mapped_column(Integer)
    obs_id: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(24))
    # Digest of a stable local target and effect. Never stores its content.
    target_key: Mapped[str] = mapped_column(String(64))
    phase: Mapped[str] = mapped_column(String(16))
    dispatch: Mapped[str] = mapped_column(String(16), default="")
    effect: Mapped[str] = mapped_column(String(16), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
