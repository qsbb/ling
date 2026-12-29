"""Storage for OneBot group vocabulary and culture settings."""

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ling.infra.db import Base


class GroupJargon(Base):
    __tablename__ = "group_jargon"
    __table_args__ = (
        sa.UniqueConstraint("group_id", "term", name="uq_group_jargon_group_term"),
        sa.Index("ix_group_jargon_group_id", "group_id"),
        sa.CheckConstraint("source IN ('auto', 'manual')", name="ck_group_jargon_source"),
        sa.CheckConstraint(
            "visibility IN ('group_only', 'cross_group_ok')", name="ck_group_jargon_visibility"
        ),
        sa.CheckConstraint("weight >= 0", name="ck_group_jargon_weight"),
    )

    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    group_id: Mapped[str] = mapped_column(sa.String(64))
    term: Mapped[str] = mapped_column(sa.String(96))
    meaning: Mapped[str] = mapped_column(sa.Text)
    usage_example: Mapped[str] = mapped_column(sa.Text, server_default="")
    tone: Mapped[str] = mapped_column(sa.String(48), server_default="")
    weight: Mapped[float] = mapped_column(sa.Float, server_default="1.0")
    source: Mapped[str] = mapped_column(sa.String(16), server_default="manual")
    evidence: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    visibility: Mapped[str] = mapped_column(sa.String(16), server_default="group_only")
    enabled: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.true())
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now())
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now())


class GroupCultureSettings(Base):
    __tablename__ = "group_culture_settings"
    __table_args__ = (
        sa.CheckConstraint("activity_level BETWEEN 0 AND 1", name="ck_group_culture_activity"),
        sa.CheckConstraint("repeat_willingness BETWEEN 0 AND 1", name="ck_group_culture_repeat"),
        sa.CheckConstraint(
            "poke_preference IN ('auto', 'poke_back', 'banter', 'ignore')",
            name="ck_group_culture_poke",
        ),
    )

    group_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    jargon_learning_enabled: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    allow_cross_group_export: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.true())
    activity_level: Mapped[float] = mapped_column(sa.Float, server_default="0.5")
    repeat_willingness: Mapped[float] = mapped_column(sa.Float, server_default="0.2")
    poke_preference: Mapped[str] = mapped_column(sa.String(16), server_default="auto")
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now())


class GroupWindowAdvice(Base):
    """Owner input, bound to the exact receiving window and trusted account."""

    __tablename__ = "group_window_advice"

    window_id: Mapped[str] = mapped_column(sa.String(64), sa.ForeignKey("windows.id", ondelete="CASCADE"), primary_key=True)
    actor_id: Mapped[str] = mapped_column(sa.String(64))
    scope: Mapped[str] = mapped_column(sa.String(16))
    instance_id: Mapped[str] = mapped_column(sa.String(16))
    group_ref: Mapped[str] = mapped_column(sa.String(256))
    text: Mapped[str] = mapped_column(sa.String(400))
    revision: Mapped[str] = mapped_column(sa.String(64))
