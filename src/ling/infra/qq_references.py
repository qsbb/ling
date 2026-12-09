"""Persist encrypted, short-lived, source-bound QQ object locators."""

from datetime import datetime

from sqlalchemy import DateTime, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from ling.infra.db import Base


class QQBoundReference(Base):
    __tablename__ = "qq_bound_references"
    __table_args__ = (
        Index("ix_qq_ref_account_kind", "actor", "instance", "receiver", "kind"),
        Index("ix_qq_ref_expiry", "expires"),
    )
    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    actor: Mapped[str] = mapped_column(String(64))
    instance: Mapped[str] = mapped_column(String(128))
    receiver: Mapped[str] = mapped_column(String(128))
    window_id: Mapped[str] = mapped_column(String(64))
    subject: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(32))
    target: Mapped[str] = mapped_column(String(128))
    source_message: Mapped[str | None] = mapped_column(String(64))
    ciphertext: Mapped[str] = mapped_column(Text)
    expires: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    claimed_by: Mapped[str | None] = mapped_column(String(64))
