"""Call evidence. Neither raw microphone audio nor unplayed drafts belong in these rows."""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ling.infra.db import Base
from ling.infra.models import utcnow


class CallVoiceVersion(Base):
    __tablename__ = "call_voice_versions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    provider_id: Mapped[str] = mapped_column(String(64))
    workspace: Mapped[str] = mapped_column(String(64))
    target_model: Mapped[str] = mapped_column(String(96))
    source_kind: Mapped[str] = mapped_column(String(12))
    alias: Mapped[str] = mapped_column(String(64))
    sealed_voice_id: Mapped[str] = mapped_column(Text)
    verified_revision: Mapped[str] = mapped_column(String(100))
    authorized_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    previewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DeviceCallGrant(Base):
    """Independent of text input, mirror and the device's short-lived link lease."""

    __tablename__ = "device_call_grants"
    endpoint: Mapped[str] = mapped_column(
        ForeignKey("universal_endpoints.id", ondelete="CASCADE"), primary_key=True
    )
    source: Mapped[str | None] = mapped_column(
        ForeignKey("windows.id", ondelete="CASCADE"), index=True
    )
    resource: Mapped[str] = mapped_column(String(96))
    revision: Mapped[int] = mapped_column(Integer)
    binding: Mapped[str] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(Boolean)
    captions: Mapped[bool] = mapped_column(Boolean)


class VoiceCall(Base):
    __tablename__ = "voice_calls"
    __table_args__ = (
        UniqueConstraint("identity_ref", "request_id", name="uq_voice_call_request"),
        Index(
            "uq_voice_call_live",
            "window_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL AND window_id IS NOT NULL"),
        ),
        Index("ix_voice_call_expiry", "expires_at", postgresql_where=text("ended_at IS NULL")),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    owner: Mapped[str] = mapped_column(String(64))
    window_id: Mapped[str | None] = mapped_column(ForeignKey("windows.id", ondelete="CASCADE"))
    persona_id: Mapped[str | None] = mapped_column(String(64))
    voice_version: Mapped[str] = mapped_column(ForeignKey("call_voice_versions.id"))
    endpoint: Mapped[str | None] = mapped_column(String(64))
    generation: Mapped[int | None] = mapped_column(Integer)
    profile_ref: Mapped[str] = mapped_column(String(64))
    identity_ref: Mapped[str] = mapped_column(String(64))
    config_revision: Mapped[int] = mapped_column(Integer)
    grant_revision: Mapped[int | None] = mapped_column(Integer)
    purpose: Mapped[str] = mapped_column(String(12))
    sample: Mapped[str | None] = mapped_column(String(12))
    mic: Mapped[bool] = mapped_column(Boolean)
    captions: Mapped[bool] = mapped_column(Boolean)
    request_id: Mapped[str] = mapped_column(String(128))
    request_digest: Mapped[str] = mapped_column(String(64))
    ticket_digest: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(24), default="invited")
    reason: Mapped[str] = mapped_column(String(48), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    connected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    asr_seconds: Mapped[int] = mapped_column(BigInteger, default=0)
    tts_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    unconfirmed_charges: Mapped[int] = mapped_column(Integer, default=0)


class CallInput(Base):
    __tablename__ = "call_inputs"
    call_id: Mapped[str] = mapped_column(
        ForeignKey("voice_calls.id", ondelete="CASCADE"), primary_key=True
    )
    input_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source: Mapped[str] = mapped_column(String(12))
    turn_id: Mapped[str] = mapped_column(String(64), index=True)
    attempt: Mapped[int] = mapped_column(Integer)


class CallOutput(Base):
    __tablename__ = "call_outputs"
    call_id: Mapped[str] = mapped_column(
        ForeignKey("voice_calls.id", ondelete="CASCADE"), primary_key=True
    )
    output_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    kind: Mapped[str] = mapped_column(String(16))
    input_id: Mapped[str | None] = mapped_column(String(64))
    listen_id: Mapped[str | None] = mapped_column(String(64))
    turn_id: Mapped[str | None] = mapped_column(String(64))
    attempt: Mapped[int | None] = mapped_column(Integer)
    played_until: Mapped[int] = mapped_column(BigInteger, default=0)
    confirmed_until: Mapped[int] = mapped_column(BigInteger, default=0)
    state: Mapped[str] = mapped_column(String(16), default="open")
    # Only while delivery is pending. Clear in the same transaction as the released message.
    sealed_prefix: Mapped[str] = mapped_column(Text, default="")
    message_id: Mapped[str | None] = mapped_column(String(64))
