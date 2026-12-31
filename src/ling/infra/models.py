"""权威数据库 schema（W0 基线 + 后续批次增量）。

设计原则（设计文档 §3）：
- 每个领域只写自己的表；本文件只定义结构，不写业务规则。
- 事件、投影、身份、任务、outbox、回执、审计同库同迁移。
- 主键用带语义前缀的字符串 ID，便于日志阅读；时间一律 UTC aware。

表分组：
  identity  : users / auth_sessions / subjects / actor_accounts / actor_events
  persona   : personas
  converse  : windows / turns / messages / handoff_capsules / window_contexts
  settings  : config_revisions / provider_credentials
  ops       : operations / delivery_receipts / idempotency_keys / outbox
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.engine.default import DefaultExecutionContext
from sqlalchemy.orm import Mapped, mapped_column

from ling.infra.db import Base
from ling.infra.diagnostic_context import current_operation, current_trace


def utcnow() -> datetime:
    return datetime.now(UTC)


def _window_origin_status_default(context: DefaultExecutionContext) -> str:
    values = context.get_current_parameters()
    return "not_applicable" if values.get("channel", "web") == "web" else "unknown"


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


# ------------------------------------------------------------------ identity


class User(Base, TimestampMixin):
    """管理/登录账号。W0 的一个 user 对应一个已证明的 subject。"""

    __tablename__ = "users"
    __table_args__ = (CheckConstraint("left(subject_id, 8) <> 'qrecwin:'", name="ck_users_no_archive_subject"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    username: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(256))
    role: Mapped[str] = mapped_column(String(32), default="owner")  # owner | member
    disabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # 首次安装生成的是随机口令，只打印在启动日志里。置 True 时除 /v1/auth/*
    # 之外的接口一律拒绝，逼用户先改成自己记得的密码——否则那个随机串
    # 会永远留在日志和 .env 里，成为长期后门。
    must_change_password: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0"
    )
    subject_id: Mapped[str] = mapped_column(String(64), index=True)


class AuthSession(Base):
    """浏览器登录会话。只存 token 哈希，原文只在 cookie 中。"""

    __tablename__ = "auth_sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(256), nullable=True)


class Subject(Base, TimestampMixin):
    """经证明的自然人。渠道账号/设备都绑定到这里，但不等于这里。"""

    __tablename__ = "subjects"
    __table_args__ = (CheckConstraint("left(id, 8) <> 'qrecwin:'", name="ck_subjects_no_archive_subject"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(128), default="用户")
    display_name_manual: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=sa.false()
    )
    proof_level: Mapped[str] = mapped_column(String(32), default="password")  # password|device|admin
    # 亲疏等级：限制的是**记忆范围**，不是权限。
    #   owner    主人，全部私聊记忆，可触发跨窗召回
    #   known    聊过但未验证身份，记忆只限本群相关
    #   stranger 第一次见，不写记忆
    # 跨窗事实（Awareness）对非 owner 一律不注入。
    trust_level: Mapped[str] = mapped_column(String(32), default="known", server_default="known")
    merged_into: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 遗忘代次：每接受一次"删除这个人的记忆"请求就 +1。
    #
    # 为什么需要它：删除请求会与"已认领、正在跑"的记忆提取任务竞态。只把
    # outbox 事件置为 cancelled 抓不住在途任务（它们已经不在 pending 里）。
    # 入队时记下代次、写库前比对代次，旧任务才会**静默作废**。
    #
    # 默认 0 = 从未遗忘过。放 `subjects` 而不是单开一张表：代次与主体一一
    # 对应，查询点又全在写入热路径上（每条记忆写入前都要读一次），放这里能
    # 跟已有的 subject 查询合并，不必多一次 JOIN。
    forget_generation: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0"
    )


class NaturalPersonProfile(Base):
    """Optional dossier data; never an identity proof or relationship event."""

    __tablename__ = "natural_person_profiles"

    actor_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject_id: Mapped[str] = mapped_column(
        ForeignKey("subjects.id", ondelete="CASCADE"), primary_key=True, index=True,
    )
    revision: Mapped[int] = mapped_column(Integer, default=1)
    facts_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    facts: Mapped[dict] = mapped_column(JSON, default=dict)
    actor_view: Mapped[dict] = mapped_column(JSON, default=dict)
    # Subject's separate opt-in; references, not a second copy of conversation text.
    organize_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    organized_refs: Mapped[list | None] = mapped_column(JSON(none_as_null=True))


class RelationshipSetting(Base):
    """Owner context. An empty row retires both the previous revision and legacy use."""

    __tablename__ = "relationship_settings"
    __table_args__ = (
        CheckConstraint("(subject_id IS NULL) <> (window_id IS NULL)", name="ck_relationship_target"),
        UniqueConstraint("actor_id", "subject_id", name="uq_relationship_person"),
        UniqueConstraint("window_id", name="uq_relationship_group"),
    )

    revision: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    subject_id: Mapped[str | None] = mapped_column(ForeignKey("subjects.id", ondelete="CASCADE"))
    window_id: Mapped[str | None] = mapped_column(ForeignKey("windows.id", ondelete="CASCADE"))
    channel: Mapped[str | None] = mapped_column(String(32))
    instance_id: Mapped[str | None] = mapped_column(String(16))
    group_ref: Mapped[str | None] = mapped_column(String(256))
    account_ref: Mapped[str | None] = mapped_column(String(128))
    relationship: Mapped[str] = mapped_column(Text)
    impression: Mapped[str] = mapped_column(Text)
    legacy: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))


class ActorAccount(Base, TimestampMixin):
    """渠道外部账号 → subject 的绑定（QQ/微信/设备）。绑定需证明，可撤销。"""

    __tablename__ = "actor_accounts"
    __table_args__ = (
        UniqueConstraint("connector_instance", "external_account_id", name="uq_account_external"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    connector_instance: Mapped[str] = mapped_column(String(64), index=True)
    external_account_id: Mapped[str] = mapped_column(String(128))
    subject_id: Mapped[str] = mapped_column(String(64), index=True)
    proof: Mapped[str] = mapped_column(String(32), default="pending")  # pending|proven|admin
    consent_revision: Mapped[int] = mapped_column(Integer, default=0)
    # Verification is about this receiver, not every bot using the same namespace.
    # The proof remains separate from the user's revocable memory choices.
    private_route: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class QQAccountClaim(Base, TimestampMixin):
    """A short-lived login request, its native private event and the resulting receipt."""

    __tablename__ = "qq_account_claims"
    __table_args__ = (
        Index("ix_qq_claim_login", "user_id", "instance_id", "status"),
        Index("uq_qq_claim_digest", "digest", unique=True),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[str] = mapped_column(String(64))
    subject_id: Mapped[str] = mapped_column(String(64))
    instance_id: Mapped[str] = mapped_column(String(16))
    namespace: Mapped[str] = mapped_column(String(64))
    receiver: Mapped[str] = mapped_column(String(32))
    account: Mapped[str] = mapped_column(String(32))
    generation: Mapped[int] = mapped_column(Integer)
    candidate_id: Mapped[str | None] = mapped_column(String(64))
    candidate_version: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    digest: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    platform_message_id: Mapped[str | None] = mapped_column(String(64))
    account_id: Mapped[str | None] = mapped_column(String(64))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Persona(Base, TimestampMixin):
    """角色设定与人格版本。切换人格不自动继承他人私聊。"""

    __tablename__ = "personas"
    __table_args__ = (
        CheckConstraint(
            "typing_chars_per_second BETWEEN 0.1 AND 100", name="ck_personas_typing_speed"
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    name: Mapped[str] = mapped_column(String(64), default="ling")
    display_name: Mapped[str] = mapped_column(String(64), default="ling")
    system_prompt: Mapped[str] = mapped_column(Text, default="")
    traits: Mapped[dict] = mapped_column(JSON, default=dict)
    boundaries: Mapped[list] = mapped_column(JSON, default=list)
    profile: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # 场景覆盖：只存**写过的那些场景**，没写的不落库，读时回落到
    # `domains/persona/scenarios.py` 的内置默认。存"生效文本"会把默认值
    # 复制进每一行——以后想改默认，已有的人设永远收不到。
    scenario_prompts: Mapped[dict] = mapped_column(
        JSON, default=dict, server_default=sa.text("'{}'::json")
    )
    published: Mapped[bool] = mapped_column(Boolean, default=True)
    typing_chars_per_second: Mapped[float] = mapped_column(Float, server_default="10")
    # 对话层开关。三列独立存布尔，缺列/旧行由迁移补 false，
    # 老 API 省略字段时沿用原值；它们只增加提示层约束，不改变权限与工具裁决。
    anti_prompt_injection: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=sa.false()
    )
    anti_prompt_leak: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=sa.false()
    )
    deny_ai_assistant: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=sa.false()
    )


class PersonaAppearanceRow(Base):
    """Private image-generation inputs. Never part of a dialogue persona projection."""

    __tablename__ = "persona_appearance"

    persona_id: Mapped[str] = mapped_column(ForeignKey("personas.id", ondelete="CASCADE"), primary_key=True)
    character_prompt: Mapped[str] = mapped_column(Text, default="")
    reference_png: Mapped[bytes | None] = mapped_column(sa.LargeBinary, nullable=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)


class PersonaProfileDraft(Base, TimestampMixin):
    """Owner-scoped editing state and source provenance for a persona profile."""

    __tablename__ = "persona_profile_drafts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    author_user_id: Mapped[str] = mapped_column(String(64), index=True)
    author_subject_id: Mapped[str] = mapped_column(String(64))
    forget_generation: Mapped[int] = mapped_column(Integer)
    persona_id: Mapped[str | None] = mapped_column(
        ForeignKey("personas.id", ondelete="CASCADE"), index=True, nullable=True,
    )
    base_revision: Mapped[int | None] = mapped_column(Integer)
    revision: Mapped[int] = mapped_column(Integer)
    published_revision: Mapped[int | None] = mapped_column(Integer)
    display_name: Mapped[str] = mapped_column(String(64))
    profile: Mapped[dict] = mapped_column(JSON)
    import_state: Mapped[dict] = mapped_column(JSON, default=dict)
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PersonaProfileVersion(Base):
    __tablename__ = "persona_profile_versions"

    persona_id: Mapped[str] = mapped_column(ForeignKey("personas.id", ondelete="CASCADE"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    display_name: Mapped[str] = mapped_column(String(64))
    profile: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ActorEvent(Base):
    """权威角色事件时间线（ActorSequencer 唯一写入）。"""

    __tablename__ = "actor_events"
    __table_args__ = (
        Index("ix_actor_events_actor_time", "actor_id", "occurred_at"),
        UniqueConstraint("actor_id", "revision", name="uq_actor_event_revision"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    persona_id: Mapped[str] = mapped_column(String(64))
    subject_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    window_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    scene_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    type: Mapped[str] = mapped_column(String(64), index=True)
    origin: Mapped[str] = mapped_column(String(32))
    visibility: Mapped[str] = mapped_column(String(32))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    causation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    # Only set on ambiguous or displaced legacy events. References use the immutable id.
    original_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)


# ------------------------------------------------------------------ conversation


class GroupIdentity(Base, TimestampMixin):
    """The shared group survives receiver changes. No sender permission lives on this row."""

    __tablename__ = "group_identities"
    __table_args__ = (
        Index("uq_group_external", "actor_id", "namespace", "external_id", unique=True,
              postgresql_where=sa.text("ended_at IS NULL")),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    namespace: Mapped[str] = mapped_column(String(160))
    external_id: Mapped[str] = mapped_column(String(128))
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    primary_window: Mapped[str | None] = mapped_column(String(64))
    paused: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa.false())
    settings: Mapped[dict] = mapped_column(JSONB, default=dict, server_default="{}")
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class GroupAssignment(Base):
    """A change of the responsible route never changes an earlier receipt."""

    __tablename__ = "group_assignments"
    __table_args__ = (
        Index("uq_active_group_assignment", "group_id", unique=True,
              postgresql_where=sa.text("ended_at IS NULL")),
        Index("ix_group_assignment_time", "group_id", "started_at"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    group_id: Mapped[str] = mapped_column(ForeignKey("group_identities.id", ondelete="CASCADE"))
    primary_window: Mapped[str | None] = mapped_column(String(64))
    fingerprint: Mapped[str] = mapped_column(String(64))
    receivers: Mapped[dict] = mapped_column(JSONB)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class GroupArrival(Base):
    """A per-route receipt and, only with independent evidence, a shared event claim."""

    __tablename__ = "group_arrivals"
    __table_args__ = (
        Index("uq_group_event_claim", "group_id", "event_key", unique=True,
              postgresql_where=sa.text("event_key IS NOT NULL AND admitted")),
        Index("ix_group_arrival_native", "window_id", "native_id"),
        Index("ix_group_arrival_event", "group_id", "event_key"),
        Index("ix_group_arrival_time", "window_id", "occurred_at"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    group_id: Mapped[str] = mapped_column(ForeignKey("group_identities.id", ondelete="CASCADE"))
    assignment_id: Mapped[str] = mapped_column(ForeignKey("group_assignments.id", ondelete="CASCADE"))
    window_id: Mapped[str] = mapped_column(ForeignKey("windows.id", ondelete="CASCADE"))
    message_id: Mapped[str | None] = mapped_column(
        ForeignKey("messages.id", ondelete="SET NULL"), unique=True,
    )
    native_id: Mapped[str | None] = mapped_column(String(128))
    event_key: Mapped[str | None] = mapped_column(String(64))
    receiver: Mapped[str] = mapped_column(String(128))
    generation: Mapped[int | None] = mapped_column(Integer)
    admitted: Mapped[bool] = mapped_column(Boolean)
    reason: Mapped[str] = mapped_column(String(32))
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    recalled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class GroupSource(Base, TimestampMixin):
    """Non-overlapping, inclusive intervals of one original conversation."""

    __tablename__ = "group_sources"
    __table_args__ = (
        Index("uq_group_current_source", "window_id", unique=True,
              postgresql_where=sa.text("through_sequence IS NULL")),
        UniqueConstraint("window_id", "from_sequence", name="uq_group_source_start"),
        CheckConstraint("from_sequence >= 0 AND (through_sequence IS NULL OR through_sequence >= from_sequence)",
                        name="ck_group_source_interval"),
        Index("ix_group_sources_group", "group_id", "window_id"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    group_id: Mapped[str] = mapped_column(ForeignKey("group_identities.id", ondelete="CASCADE"))
    window_id: Mapped[str] = mapped_column(ForeignKey("windows.id", ondelete="CASCADE"))
    receiver: Mapped[str] = mapped_column(String(128))
    instance: Mapped[str | None] = mapped_column(String(16))
    reference: Mapped[str] = mapped_column(String(256))
    evidence: Mapped[str] = mapped_column(String(20))
    generation: Mapped[int | None] = mapped_column(Integer)
    excluded: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa.false())
    from_sequence: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    through_sequence: Mapped[int | None] = mapped_column(BigInteger)
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Window(Base, TimestampMixin):
    """会话窗口：一个 subject 与角色的一段连续对话。"""

    __tablename__ = "windows"
    __table_args__ = (
        ForeignKeyConstraint(
            ["origin_scope", "origin_instance_id"],
            ["connector_instances.scope", "connector_instances.instance_id"],
            name="fk_windows_origin_connector_instance",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "(origin_status = 'known' AND origin_scope IS NOT NULL "
            "AND origin_scope NOT IN ('access', 'web') AND origin_scope = channel "
            "AND origin_instance_id IS NOT NULL) OR "
            "(origin_status IN ('unknown', 'not_applicable') "
            "AND origin_scope IS NULL AND origin_instance_id IS NULL)",
            name="ck_window_origin_identity",
        ),
        CheckConstraint(
            "(channel = 'web' AND origin_status = 'not_applicable') OR "
            "(channel <> 'web' AND origin_status <> 'not_applicable')",
            name="ck_window_origin_web_only",
        ),
        CheckConstraint(
            "(recovery_owner_subject_id IS NULL AND left(subject_id, 8) <> 'qrecwin:' "
            "AND NOT (channel = 'onebot' AND visibility = 'admin_only' "
            "AND coalesce(connector_window_ref LIKE 'recovery/%', false))) OR "
            "(recovery_owner_subject_id IS NOT NULL AND subject_id = 'qrecwin:' || id "
            "AND channel = 'onebot' AND visibility = 'admin_only' "
            "AND connector_window_ref IS NOT NULL AND connector_window_ref LIKE 'recovery/%' "
            "AND left(recovery_owner_subject_id, 8) <> 'qrecwin:')",
            name="ck_windows_recovery_acl",
        ),
        Index(
            "ix_windows_recovery_owner", "actor_id", "recovery_owner_subject_id",
            postgresql_where=text("recovery_owner_subject_id IS NOT NULL"),
        ),
        Index(
            "ix_windows_connector_ref",
            "actor_id",
            "channel",
            "connector_window_ref",
        ),
        Index("uq_windows_platform_identity", "platform_identity", unique=True),
        Index(
            "ix_windows_origin_instance",
            "origin_scope",
            "origin_instance_id",
            "origin_status",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    persona_id: Mapped[str] = mapped_column(String(64))
    subject_id: Mapped[str] = mapped_column(String(64), index=True)
    # Set only by a verified recovery route. The subject_id on these windows
    # cannot be authenticated, even by older readers.
    recovery_owner_subject_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    title: Mapped[str] = mapped_column(String(128), default="新的对话")
    display_name_override: Mapped[str | None] = mapped_column(String(60), nullable=True)
    manual_order: Mapped[int | None] = mapped_column(Integer, nullable=True)
    group_reply_max_parts: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tool_grants: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    external_tools_paused: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa.false())
    external_tools_revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    onebot_defer_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa.false())
    channel: Mapped[str] = mapped_column(String(32), default="web")
    visibility: Mapped[str] = mapped_column(String(32), default="subject_private")
    connector_window_ref: Mapped[str | None] = mapped_column(String(256), nullable=True)
    platform_identity: Mapped[str | None] = mapped_column(String(64), nullable=True)
    platform_account_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    historical_parent_id: Mapped[str | None] = mapped_column(
        ForeignKey("windows.id", name="fk_windows_historical_parent", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    origin_scope: Mapped[str | None] = mapped_column(String(16), nullable=True)
    origin_instance_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    origin_status: Mapped[str] = mapped_column(
        String(24), default=_window_origin_status_default, server_default="unknown"
    )
    origin_manually_bound: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.false()
    )
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    message_count: Mapped[int] = mapped_column(Integer, default=0)
    last_message_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_read_sequence: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 角色打开平台会话时的消息末尾。独立于后台浏览者及逐条原文的查看证据。
    actor_read_sequence: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # 置顶时刻（迁移 0059）。``NULL`` = 没置顶。
    #
    # 为什么存"时刻"而不是 ``pinned: bool``：多个置顶之间也有先后——先置顶的
    # 应该更靠上。只存布尔值，三个置顶会话之间就只能退化成按 ``updated_at``
    # 排，于是"我刚置顶的那个"会因为它刚好也很活跃而排到第二，用户会觉得
    # 置顶没生效。时刻把"是否置顶"和"置顶先后"两件事一起表达了。
    #
    # 为什么不复用 ``updated_at``：那是"这条会话有没有新消息"的时间轴。改它
    # 会让"最近活跃"失真（置顶一下，会话就跳到最近活跃第一条）。
    pinned_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # 平台侧这个联系还在不在（迁移 0090）。``NULL`` = 不知道。
    #
    # 为什么不是 ``archived``：归档是**用户**说"这个对话我收起来了"，
    # 联系状态是**平台**说"这个群/这个人不在了"。两者的处置也不同——
    # 归档不显示，不在的联系仍要显示（用户得能翻旧记录，像 QQ/微信那样）。
    #
    # 为什么必须落库而不是每次现查：群状态只能从 ``notice.group_decrease``
    # 学到（见 connectors/onebot/connector.py 的 ``_contact_change_from_notice``），
    # 那条事件来一次就过去了，不存下来就永远不知道。好友那边虽然有
    # ``get_friend_list`` 可查，读侧也只在**确认成功**时才覆盖，见
    # ``api/routes/sessions.py::_friend_details``。
    #
    # 为什么是字符串而不是布尔：要区分"主动退出"和"被踢"——它们对"能不能
    # 再加回去"的含义不同，且日志要说得清。取值见 ``ContactAvailability``
    # 契约枚举，库里存它的值，空串表示"不知道"（不放空串，用 NULL）。
    contact_unavailable_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    contact_unavailable_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    @property
    def contact_unavailable(self) -> bool:
        """平台侧联系已经不在了（群被退/被踢、好友已删）。

        重新入群时，原因清空，时间留作最近一条成员变动的记录。
        """
        return self.contact_unavailable_reason is not None

    @property
    def platform_reference(self) -> str:
        """平台窗口使用独立引用，历史窗口继续使用原来的标题。"""
        if self.connector_window_ref is not None:
            return self.connector_window_ref
        return str(self.title or "")

    @property
    def onebot_receive_only(self) -> bool:
        return (self.channel == "onebot" and self.visibility == "admin_only"
                and (self.connector_window_ref or "").startswith("recovery/"))

    @property
    def trusted_instance_key(self) -> tuple[str, str] | None:
        """只返回已持久化的可信实例身份。"""
        if self.origin_status == "known" and self.origin_scope and self.origin_instance_id:
            return self.origin_scope, self.origin_instance_id
        return None


class WindowDialogueOverride(Base):
    """会话级逐字段对话设置；缺少的键继承上级配置。"""

    __tablename__ = "window_dialogue_overrides"
    __table_args__ = (
        CheckConstraint("revision > 0", name="ck_window_dialogue_overrides_revision"),
        CheckConstraint(
            "jsonb_typeof(overrides) = 'object' AND "
            "overrides - ARRAY['persona_id', 'private_may_stay_silent', "
            "'group_mention_requires_reply', 'group_attention_deferred', "
            "'group_turn_budget', 'rest_may_skip'] = '{}'::jsonb",
            name="ck_window_dialogue_overrides_supported_keys",
        ),
    )

    window_id: Mapped[str] = mapped_column(
        ForeignKey("windows.id", ondelete="CASCADE"), primary_key=True
    )
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    overrides: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    updated_by: Mapped[str] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class InstanceDialogueOverride(Base):
    """可信平台实例的逐字段对话设置覆盖。"""

    __tablename__ = "instance_dialogue_overrides"
    __table_args__ = (
        ForeignKeyConstraint(
            ["scope", "instance_id"],
            ["connector_instances.scope", "connector_instances.instance_id"],
            name="fk_instance_dialogue_overrides_connector_instance",
            ondelete="RESTRICT",
        ),
        CheckConstraint("revision > 0", name="ck_instance_dialogue_overrides_revision"),
        CheckConstraint(
            "scope IN ('onebot', 'qqbot')",
            name="ck_instance_dialogue_overrides_scope",
        ),
        CheckConstraint(
            "jsonb_typeof(overrides) = 'object' AND "
            "overrides - ARRAY['persona_id', 'private_may_stay_silent', "
            "'group_mention_requires_reply', 'group_attention_deferred', "
            "'group_turn_budget', 'rest_may_skip'] = '{}'::jsonb",
            name="ck_instance_dialogue_overrides_supported_keys",
        ),
    )

    scope: Mapped[str] = mapped_column(String(16), primary_key=True)
    instance_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    overrides: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    updated_by: Mapped[str] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DialogueConfigGuard(Base):
    """全局配置与会话覆盖的短事务互斥点。"""

    __tablename__ = "dialogue_config_guard"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    generation: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class Turn(Base):
    """一轮用户输入 → 角色回复。状态由服务端裁决，浏览器不参与。"""

    __tablename__ = "turns"
    __table_args__ = (UniqueConstraint("window_id", "client_turn_id", name="uq_turn_client"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    window_id: Mapped[str] = mapped_column(
        ForeignKey("windows.id", ondelete="CASCADE"), index=True
    )
    client_turn_id: Mapped[str] = mapped_column(String(128))
    state: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    speech_endpoint: Mapped[str | None] = mapped_column(String(160), nullable=True)
    group_interest: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    model_label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    config_revision: Mapped[int] = mapped_column(Integer, default=0)
    error_code: Mapped[str | None] = mapped_column(String(48), nullable=True)
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class ConversationAttemptSnapshot(Base):
    """每个生成尝试实际解析出的公开来源元数据，不保存提示词或消息正文。"""

    __tablename__ = "conversation_attempt_snapshots"
    __table_args__ = (
        ForeignKeyConstraint(
            ["instance_scope", "instance_id"],
            ["connector_instances.scope", "connector_instances.instance_id"],
            name="fk_conversation_attempt_connector_instance",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "(origin_status = 'known' AND instance_scope IS NOT NULL "
            "AND instance_scope NOT IN ('access', 'web') AND instance_id IS NOT NULL) OR "
            "(origin_status IN ('unknown', 'not_applicable') "
            "AND instance_scope IS NULL AND instance_id IS NULL)",
            name="ck_conversation_attempt_instance_identity",
        ),
        CheckConstraint(
            "origin_status IN ('known', 'unknown', 'not_applicable')",
            name="ck_conversation_attempt_origin_status",
        ),
        CheckConstraint(
            "jsonb_typeof(effective_values) = 'object' AND "
            "effective_values - ARRAY['private_may_stay_silent', "
            "'group_mention_requires_reply', 'group_attention_deferred', "
            "'group_turn_budget', 'rest_may_skip'] = '{}'::jsonb AND "
            "effective_values ?& ARRAY['private_may_stay_silent', "
            "'group_mention_requires_reply', 'group_attention_deferred', "
            "'group_turn_budget', 'rest_may_skip']",
            name="ck_conversation_attempt_effective_values",
        ),
        CheckConstraint(
            "jsonb_typeof(field_sources) = 'object' AND "
            "field_sources - ARRAY['persona_id', 'private_may_stay_silent', "
            "'group_mention_requires_reply', 'group_attention_deferred', "
            "'group_turn_budget', 'rest_may_skip'] = '{}'::jsonb AND "
            "field_sources ?& ARRAY['persona_id', 'private_may_stay_silent', "
            "'group_mention_requires_reply', 'group_attention_deferred', "
            "'group_turn_budget', 'rest_may_skip']",
            name="ck_conversation_attempt_field_sources",
        ),
        CheckConstraint("attempt > 0", name="ck_conversation_attempt_number"),
        CheckConstraint(
            "global_revision >= 0 AND instance_revision >= 0 "
            "AND session_revision >= 0 AND impact_epoch >= 0 "
            "AND (persona_revision IS NULL OR persona_revision >= 0)",
            name="ck_conversation_attempt_revisions",
        ),
    )

    turn_id: Mapped[str] = mapped_column(
        ForeignKey("turns.id", ondelete="CASCADE"), primary_key=True
    )
    attempt: Mapped[int] = mapped_column(Integer, primary_key=True)
    global_revision: Mapped[int] = mapped_column(Integer)
    test_mode: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=sa.false())
    instance_scope: Mapped[str | None] = mapped_column(String(16), nullable=True)
    instance_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    instance_revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    session_revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    impact_epoch: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    origin_status: Mapped[str] = mapped_column(String(24))
    persona_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    persona_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    effective_values: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    field_sources: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Message(Base):
    """窗口内的可见消息。sequence 单调递增，用于稳定排序。"""

    __tablename__ = "messages"
    # `ix_messages_unseen` 是 0034 建的**偏索引**，必须在这里显式声明：
    # 缺了它就等于告诉 autogenerate「这个索引该删」，下一个迁移会真的把它删掉，
    # 注意力轮询会从「索引上顺序取 N 条」退化成「扫窗口后回表过滤」。
    # 定义必须与 0034_unseen_partial_index.py 逐字一致。
    __table_args__ = (
        Index("ix_messages_window_seq", "window_id", "sequence"),
        Index(
            "ix_messages_unseen",
            "window_id",
            "sequence",
            postgresql_where=sa.text("attention_state = 'unseen' AND role = 'user'"),
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    window_id: Mapped[str] = mapped_column(
        ForeignKey("windows.id", ondelete="CASCADE"), index=True
    )
    turn_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    role: Mapped[str] = mapped_column(String(16))  # user | actor | system
    # 这条消息是谁说的（subject）。**群聊里必须记**：
    # 一个群窗口是多个人的，消息本身不带发言人，事后就再也分不清
    # 「刚才那句话是谁说的」——既没法回指（"你刚问的那个"），
    # 也没法按人用关系/熟悉度。actor 自己说的话留空。
    sender_subject_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True
    )
    attachment_display: Mapped[str | None] = mapped_column(Text, nullable=True)
    platform_mentions: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    platform_received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reply_to_message_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("messages.id", ondelete="SET NULL", name="fk_messages_reply_to_message_id"),
        nullable=True,
        index=True,
    )
    attachments_json: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    text: Mapped[str] = mapped_column(Text, default="")
    recovery_record_only: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa.false())
    output_modality: Mapped[str] = mapped_column(String(16), default="text", server_default="text")
    audio_asset_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    speech_state: Mapped[str] = mapped_column(String(24), default="none", server_default="none")
    speech_delivery_state: Mapped[str | None] = mapped_column(String(24), nullable=True)
    # 同一 turn 的第几次尝试：重试不删除旧文本，靠 attempt 区分"上一段未完成"
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    state: Mapped[str] = mapped_column(String(32), default="completed")
    sequence: Mapped[int] = mapped_column(Integer, default=0)
    origin: Mapped[str] = mapped_column(String(32), default="user_statement")
    error_code: Mapped[str | None] = mapped_column(String(48), nullable=True)
    model_label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 她**看见之后**怎么处置这条消息。和"回了什么"是两件事：
    # `ignored` 表示"看到了，选择不回"——消息仍在库里，仍然算她见过。
    # 没有这个字段时，"她选择不回"和"她根本没收到"在外部完全一样。
    #
    # 取值目前只有 replied / ignored。noted / deferred / acted 需要意图层
    # 真的有对应的落点，不能先编出来。
    # 她**看没看见**这条消息。与 handled_as 是两件事：
    #   attention_state=unseen    待处理；先看过再等补充时 seen_at 已有值
    #   attention_state=seen      看过了（进过决策上下文）
    #   attention_state=missed    错过了（过时或查看前已被规则跳过），不再调度
    #
    # 第三个状态是必须的。只有 seen/unseen 时，"她忙了一下午所以没回"
    # 和"她看到了但选择不回"在数据上完全一样——而这正是用户反复强调要
    # 能分开的两件事。
    # 混用会让"没看见"和"看见但没回"再次无法区分——正是这个项目反复要防的。
    attention_state: Mapped[str | None] = mapped_column(String(24), nullable=True)
    seen_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    handled_as: Mapped[str | None] = mapped_column(String(24), nullable=True)
    handled_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 对方在平台上**撤回了**这条消息（迁移 0055）。
    #
    # 非空之后：原文不再进任何模型上下文（历史 / 摘要素材 / 提示词），
    # 但**行不删**——她当时为什么没接那句话、记忆为什么缺一块，都要能追溯。
    # 幂等靠条件更新 `WHERE retracted_at IS NULL`，不靠进程内去重。
    #
    # 为什么不用 `state='retracted'`：`state` 描述的是**这一轮的处理状态**
    # （completed/failed/stopped…），撤回是**消息在平台上被收回**，两件事
    # 可以同时成立（她已回复完，对方随后撤回）。挤进同一列会让"这轮失败了"
    # 和"对方撤回了"互相覆盖。
    retracted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 撤回**发生时**她是否已经看过这条（迁移 0056）。
    #
    # 只有 `retracted_at` 不够：用户要求分两种情况——
    #
    # - 已经看过（`attention_state='seen'` / `handled_as` 已定）：撤回不能把
    #   她见过的事实抹掉，上下文里保留原文并附注「（这条消息后来被撤回了）」，
    #   已经发出的回复也不回滚；
    # - 还没看过：`retracted_at` 打上，且**不进任何模型上下文**（等同没看见）。
    #
    # 为什么要**落一列**而不是读取时再推：`attention_state` 会变（`missed`
    # 就是"一直没机会看"），读取时推等于用**今天**的状态去解释**撤回那一刻**
    # 的事实。判定必须在撤回那一刻做完并存下来——这也是排障时唯一能回答
    # "当时到底看没看见"的东西。
    #
    # NULL 只出现在"没有撤回"的行上；撤回过的行一定是 true/false。
    retracted_after_seen: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # --- 出站撤回：**她自己**把自己说过的话收回来（迁移 0057）---
    #
    # 与上面的 `retracted_at` 是**两件事**：那个是"对方收回了"，这个是
    # "她收回自己的话"。撤回方不同，窗口/频次/回执也都不同，所以列必须分开
    # （见 `migrations/versions/0057_outbound_recall.py` 的说明）。
    #
    # `recalled_at` 只有平台回执 == recalled 时才写；`uncertain` 只写
    # `recall_attempted_at`——把"试过"当成"成了"会让一次超时被永久记成功。
    memory_hidden_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    context_sources: Mapped[list[str] | None] = mapped_column(ARRAY(String), nullable=True)
    recalled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    recall_state: Mapped[str | None] = mapped_column(String(24), nullable=True)
    recall_receipt_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    delivery_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    platform_event_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    group_feedback_binding: Mapped[str | None] = mapped_column(String(64))
    # 分段发送只确认了前缀。未确认的原计划密文不进入会话正文。
    pending_group_delivery: Mapped[str | None] = mapped_column(Text)
    recall_attempted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class MessageReaction(Base):
    """消息上的表情回应（每个主体对同一消息的同一 emoji 最多一条）。"""

    __tablename__ = "message_reactions"
    __table_args__ = (
        UniqueConstraint("message_id", "subject_id", "emoji", name="uq_message_reactions_msg_subj_emoji"),
        Index("ix_message_reactions_window_msg", "window_id", "message_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    window_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("windows.id", ondelete="CASCADE"), index=True
    )
    message_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("messages.id", ondelete="CASCADE"), index=True
    )
    subject_id: Mapped[str] = mapped_column(String(64), nullable=False)
    emoji: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class WindowContext(Base):
    """窗口短记忆：话题、引用、未答问题。闲置过期，不进入长期记忆。"""

    __tablename__ = "window_contexts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    window_id: Mapped[str] = mapped_column(String(64), index=True, unique=True)
    topic: Mapped[str | None] = mapped_column(Text, nullable=True)
    open_questions: Mapped[list] = mapped_column(JSON, default=list)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Same short-term expiry as topic/open questions. Never stores attachment bodies.
    read_observations: Mapped[list[dict] | None] = mapped_column(JSON, nullable=True)
    # --- 分层上下文（设计文档 §6.2：短时窗口上下文 + 滚动摘要）---
    # 已滚出原文窗口的早期对话摘要。由 Conversation 域维护，不是长期记忆。
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    context_sources: Mapped[list[str] | None] = mapped_column(ARRAY(String), nullable=True)
    # 摘要覆盖到哪条消息 sequence（含）。用于增量摘要与失效判断。
    summary_through_sequence: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 摘要生成时依据的消息条数，便于解释"摘要了什么"
    summary_message_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class PromptSnapshot(Base):
    """一次回复**实际发给模型**的上下文快照（对话页「查看本次提示词」）。

    为什么要有：她说的每句话都由一大段注入内容决定（人设、记忆、摘要、
    历史、媒体描述…）。没有快照时，"她为什么这么说"只能靠猜——而所有
    注入来源都写着"尽力而为"，所以出问题时连"当时到底注入了什么"都拿不到。

    ## 三条硬约束

    1. **一轮一份**：``turn_id`` 唯一。重试（attempt+1）**覆盖**同一行，
       不按 attempt 追加——否则这张表会随重试次数膨胀，而且同一轮的旧
       提示词既没人看、又多一份泄漏面。
    2. **写快照绝不阻塞出话**：捕获点用**独立事务**写入，任何异常只记日志。
    3. **单条 ≤ ``PROMPT_SNAPSHOT_MAX_BYTES``**（见 ``kernel/turn.py``）：
       超了就丢中间段、保留 system 与最后 N 条，并置 ``truncated=True``。

    ## 保留期

    ``expires_at`` = 写入时刻 + 7 天。到期后 ``payload`` 由维护任务清空
    （``size_bytes=0``，行本身作为"这一轮**曾经**有过快照"的墓碑短暂保留），
    再放一段时间才真删。这样读接口才能把「过期」与「从没存下来」分开——
    把两者混成一种，等于把"内容按保留期清掉了"报成"从来没有过"。

    ``message_id`` 可空：快照在**回复落库之前**就写了（比消息更早），
    回复落库后由 ``TurnCoordinator._finalize`` 回填。不加外键：快照的写入
    与消息生命周期无关，重试删旧消息时也不该因为外键把快照挡住。
    """

    __tablename__ = "prompt_snapshots"
    __table_args__ = (
        UniqueConstraint("turn_id", name="uq_prompt_snapshots_turn"),
        CheckConstraint("size_bytes >= 0", name="ck_prompt_snapshots_size_bytes"),
        CheckConstraint("schema_version >= 1", name="ck_prompt_snapshots_schema_version"),
        CheckConstraint("expires_at > created_at", name="ck_prompt_snapshots_expiry"),
        Index("ix_prompt_snapshots_actor_created", "actor_id", "created_at"),
        # 读接口按消息反查快照；清理任务扫过期时间。名字必须与
        # `0053_prompt_snapshots.py` 逐字一致（否则 autogenerate 会把它当成
        # "该删的索引"，下一个迁移就真删了）。
        Index("ix_prompt_snapshots_message", "message_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    turn_id: Mapped[str] = mapped_column(String(64))
    window_id: Mapped[str] = mapped_column(String(64))
    message_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # payload 的**结构**版本（不是契约 v1）。结构变了就升它，老行照原样读，
    # 读侧按版本决定怎么渲染——不要把老快照读崩。
    schema_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    truncated: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # 真正要发出去的那份 messages（+ 每条的语义块标签与 token 估算）。
    # 到期后由维护任务清空正文，只留 model / token_total 这类非内容元数据；
    # 这里**不存**原始用户输入之外的任何东西（输入本来就在 messages 里）。
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class HandoffCapsuleRow(Base):
    """同人跨端交接胶囊。默认 30 分钟，仅本人已绑定私聊端。"""

    __tablename__ = "handoff_capsules"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject_id: Mapped[str] = mapped_column(String(64), index=True)
    source_window_id: Mapped[str] = mapped_column(String(64))
    source_message_id: Mapped[str | None] = mapped_column(
        ForeignKey("messages.id", ondelete="CASCADE", name="fk_handoff_source_message"),
    )
    target_window_id: Mapped[str | None] = mapped_column(
        ForeignKey("windows.id", ondelete="CASCADE", name="fk_handoff_target_window"),
    )
    recent_topic: Mapped[str | None] = mapped_column(Text, nullable=True)
    open_questions: Mapped[list] = mapped_column(JSON, default=list)
    short_quote: Mapped[str | None] = mapped_column(Text, nullable=True)
    visibility: Mapped[str] = mapped_column(String(32), default="subject_private")
    consent_revision: Mapped[int] = mapped_column(Integer, default=0)
    publish_consent_revision: Mapped[int | None] = mapped_column(Integer)
    # 领取群接话后，原有效期仅用于该回复的发送复核。旧读取端依然按 expires_at 截止。
    delivery_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


# ------------------------------------------------------------------ settings / models


class ConfigRevision(Base):
    """唯一权威配置修订：draft → validated → published → rolled_back。"""

    __tablename__ = "config_revisions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, index=True)
    state: Mapped[str] = mapped_column(String(32), default="draft", index=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    validation_errors: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class LegacyGroupLimitSource(Base):
    """仅供迁移 0169 回退时还原旧配置中缺省或空值的形态。"""

    __tablename__ = "legacy_group_limit_sources"

    revision_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("config_revisions.id", ondelete="CASCADE"), primary_key=True
    )
    dialogue_kind: Mapped[str] = mapped_column(Text)
    null_limit: Mapped[bool] = mapped_column(Boolean)


class ProviderCredential(Base):
    """供应商凭据：密文 + 后四位 + 指纹。原文永不回传浏览器/日志。"""

    __tablename__ = "provider_credentials"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    provider_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    ciphertext: Mapped[str] = mapped_column(Text)
    last4: Mapped[str] = mapped_column(String(8), default="")
    fingerprint: Mapped[str] = mapped_column(String(64), default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


#: 每个 scope 的那个"存量折叠出来的"实例的 id。
#:
#: 升级前每个 scope 只有一份配置，迁移把它折成 `(scope, 'default')`。
#: 读取方在**还没引入实例参数**的位置一律用它——那些位置对应"这个 scope
#: 现在生效的配置"，而在单实例部署里那就是默认实例。
#:
#: 注意这是**回落值**，不是"所有实例都叫 default"：存量部署若已把
#: `LING_*_INSTANCE_ID` 改成别的值，迁移会把它作为实例 id（见 0067 的推导逻辑），
#: 此时 `default` 只是"没有实例上下文"时的兜底。
DEFAULT_INSTANCE_ID = "default"


class ConnectorInstance(Base):
    """一个连接器实例的**身份**（同一 scope 可以有多个）。

    这是本次多实例改造引入的新概念：以前"实例"只以配置字段
    ``LING_ONEBOT_INSTANCE_ID`` 的形式存在，没有生命周期、不能枚举、
    也无法表达"已删除"；而 ``connector_config_heads`` 只在首次保存时才建行，
    所以"建了实例但还没保存过配置"在库里根本不存在。

    **身份与命名空间是两件事**（这是最容易混的一处）：

    - 本表的 ``(scope, instance_id)`` 是实例的**稳定身份**，建后不可变；
    - ``LING_ONEBOT_INSTANCE_ID`` 那个字段现在叫 **actor 命名空间**，决定
      "两个机器人下同一个 QQ 号算不算同一个人"，它是实例的**配置内容**，
      改它不会变成另一个实例。

    软删（``deleted_at``）而不是真删：修订链与审计要留着可查。
    """

    __tablename__ = "connector_instances"
    __table_args__ = (
        Index(
            "uq_connector_instance_display_name", "scope", "display_name", unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        CheckConstraint(
            "scope ~ '^[a-z][a-z0-9_-]{0,15}$'",
            name="ck_connector_instance_scope",
        ),
        Index("ix_connector_instance_scope_deleted", "scope", "deleted_at"),
    )

    scope: Mapped[str] = mapped_column(String(16), primary_key=True)
    #: 实例身份。与 scope 组成主键——两个 scope 可以各有一个 ``default``。
    instance_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    custom_config: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))


class LiveSessionRow(Base):
    """One bounded, stage-owned broadcast run."""

    __tablename__ = "live_sessions"
    __table_args__ = (
        Index(
            "uq_live_session_active_actor", "actor_id", unique=True,
            postgresql_where=text("state IN ('preview', 'starting', 'live', 'stopping')"),
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    connector_id: Mapped[str] = mapped_column(String(16))
    room_id: Mapped[str] = mapped_column(String(128))
    window_id: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    runtime: Mapped[dict] = mapped_column(JSON, default=dict)


class DesktopDeviceRow(Base):
    """One operator-paired Windows companion for an actor."""

    __tablename__ = "desktop_devices"

    # A desktop connection is independent of a Notepad or QQ heartbeat. Only a
    # re-pair changes the pairing revision. A reconnect changes just the epoch.
    pairing_rev: Mapped[int] = mapped_column(Integer, server_default="0")
    computer_epoch: Mapped[int] = mapped_column(Integer, server_default="0")
    computer_link: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    computer_input: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))

    # Explicit QQ device/account/operation grant; never inherited from a desktop workshop grant.
    qq_grant: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)

    actor_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(64))
    token_hash: Mapped[str | None] = mapped_column(String(64))
    paused: Mapped[bool] = mapped_column(Boolean, server_default=sa.true())
    ready: Mapped[bool] = mapped_column(Boolean, server_default=sa.false())
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    activity_grant: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)


class DesktopTaskRow(Base):
    """Persist a single attempt plus the steps actually reported by the companion."""

    __tablename__ = "desktop_tasks"
    __table_args__ = (
        UniqueConstraint("activity_id", name="uq_desktop_tasks_activity_id"),
        UniqueConstraint("intent_id", name="uq_desktop_tasks_intent_id"),
        Index("ix_desktop_tasks_history", "actor_id", "created_at"),
        Index(
            "uq_desktop_tasks_active_actor", "actor_id", unique=True,
            postgresql_where=text("state IN ('queued', 'running')"),
        ),
    )

    actor_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("desktop_devices.actor_id"), primary_key=True,
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    text: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(16))
    step: Mapped[str | None] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(String(32))
    lease_hash: Mapped[str | None] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source: Mapped[str] = mapped_column(String(16), server_default="manual")
    activity_id: Mapped[str | None] = mapped_column(String(64))
    intent_id: Mapped[str | None] = mapped_column(String(64))
    source_segment_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    authorized_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class LiveViewerRow(Base):
    """An explicitly saved, room-scoped public note."""

    __tablename__ = "live_viewers"

    connector_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    room_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    account_ref: Mapped[str] = mapped_column(String(128), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(128))
    note: Mapped[str] = mapped_column(Text)


class ConnectorConfigRevision(Base):
    """接入器配置的**候选/已生效修订**（OneBot / QQBot / 白名单）。

    为什么不复用 ``config_revisions``：那张表的 ``payload`` 是可读 JSON，装的是
    "模型怎么跑"这类与发布/回滚绑定的配置；接入器修订里含**渠道密钥**，
    必须逐字段密文存储，而且它的生效方式完全不同（重建长连接实例，不是发布
    新配置给下一次请求）。混进同一张表会让"回滚模型配置"顺手改掉入站凭据。

    状态机：``pending``（已校验、等激活）→ ``activating``（正在切换实例）
    → ``active``（全部副本确认）；失败落 ``rolled_back``（已回到上一版）；
    回退本身也失败才是 ``degraded``（**必须可观测**，不能报成功）。
    """

    __tablename__ = "connector_config_revisions"
    __table_args__ = (
        Index("ix_connector_config_revisions_scope_state", "scope", "state"),
        Index(
            "ix_connector_config_revisions_scope_instance_state",
            "scope",
            "instance_id",
            "state",
        ),
        Index("ix_connector_config_revisions_created", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # onebot | qqbot | access
    scope: Mapped[str] = mapped_column(String(16), index=True)
    #: 这条修订属于哪个实例。实例身份见 ``ConnectorInstance``。
    instance_id: Mapped[str] = mapped_column(
        String(16), default="default", server_default="default"
    )
    # 上一版（用于回退时读"旧的有效覆盖集合"）。为空表示这是该 scope 的第一版。
    parent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    state: Mapped[str] = mapped_column(
        String(24), default="pending", index=True, server_default="pending"
    )
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    activated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 稳定错误码（不携带原始异常字符串：它可能带 URL / Authorization）。
    error_code: Mapped[str | None] = mapped_column(String(48), nullable=True)
    # 可以安全展示给 owner 的一句话（不含值、不含异常原文）。
    error_safe: Mapped[str | None] = mapped_column(Text, nullable=True)


class ConnectorOverrideValue(Base):
    """某个修订里的一项覆盖值（每个 scope 的完整覆盖集合快照里的一个成员）。

    **不出现的 key = 回退到 env**，不写空串哨兵：空串在密钥上是"没设过"、
    在文本上是"显式空值"，用哨兵表达"没有覆盖"会把这两件事混成一件。

    CHECK 约束保证"密钥只存密文、非密钥只存规范化值"：
    ``kind='secret'`` 时 ``ciphertext`` 非空且 ``plain_value`` 为空；
    其余 ``plain_value`` 非空且 ``ciphertext`` 为空。这条约束的价值在于
    它防的是**未来某次改动的疏忽**（比如有人图省事把密钥写进可读列），
    而且是被数据库拒绝，不依赖代码评审。
    """

    __tablename__ = "connector_override_values"
    __table_args__ = (
        UniqueConstraint("revision_id", "field_key", name="uq_connector_override_key"),
        CheckConstraint(
            "value_kind IN ('secret', 'text', 'switch', 'list')",
            name="ck_connector_override_kind",
        ),
        CheckConstraint(
            "(value_kind = 'secret' AND ciphertext IS NOT NULL AND plain_value IS NULL)"
            " OR (value_kind <> 'secret' AND plain_value IS NOT NULL AND ciphertext IS NULL)",
            name="ck_connector_override_secret_shape",
        ),
        Index("ix_connector_override_revision", "revision_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision_id: Mapped[str] = mapped_column(String(64))
    # 注册表里的固定 key（迁移不从请求动态生成 schema，见 settings/connector_fields.py）
    field_key: Mapped[str] = mapped_column(String(64))
    value_kind: Mapped[str] = mapped_column(String(16))
    # 非密钥的规范化值：JSON 标量或数组
    # （文本 → str，开关 → "1"/"0"，名单 → list[str] 且**保留前导零**）。
    # 不做成 `dict`：这里的值从来不是对象，标注成 dict 会逼调用方到处
    # `type: ignore`，也会让人以为里面能放结构化内容。
    plain_value: Mapped[Any] = mapped_column(JSON, nullable=True)
    # 密钥：SecretBox（AES-GCM）密文，逐字段加密
    ciphertext: Mapped[str | None] = mapped_column(Text, nullable=True)
    # UI 元数据（前 N 字符 + 固定遮罩）。不是解密依据，也不参与认证。
    preview: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 审计指纹（带域分离的 HMAC 截断），不参与认证与连接
    audit_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ConnectorConfigHead(Base):
    """**每个实例**一行的**指针**：现在生效的是哪一版、正在激活的是哪一版。

    独立成行（而不是"查 state=active 的最新一条"）的原因：回退时需要在
    同一事务里原子地把指针从候选拨回旧版；用查询表达"最新 active"会让
    并发下的指针漂移变成一次静默的重排。

    主键是 ``(scope, instance_id)`` 而不是 ``scope``：``generation`` 本来就是
    **每实例**递增的（它同时是客户端的 ``If-Match`` 与 ACK 的依据），
    单列主键装不下同一 scope 的两个实例各停在自己那一代。
    """

    __tablename__ = "connector_config_heads"

    scope: Mapped[str] = mapped_column(String(16), primary_key=True)
    #: 实例身份。与 scope 组成主键。
    #:
    #: 两层默认值都必要：``default`` 让 ORM 构造 ``ConnectorConfigHead(scope=...)``
    #: 时不传也有值；``server_default`` 让绕过 ORM 的裸 SQL 插入也拿到值。
    #: 少了前者，`connector_service.py` 里"首次保存时建行"那条路径会写进 NULL
    #: 并撞 NOT NULL 约束（实测过）。
    instance_id: Mapped[str] = mapped_column(
        String(16),
        primary_key=True,
        default=DEFAULT_INSTANCE_ID,
        server_default=DEFAULT_INSTANCE_ID,
    )
    active_revision_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    candidate_revision_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 单调递增的代际号：客户端的 If-Match 与副本 ACK 都以它为准
    generation: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class ConnectorRuntimeAck(Base):
    """副本对某代际的确认（``(scope, instance_id, generation, replica_id)`` 唯一）。

    单副本部署里它就是"本地切换完成"的证据；多副本时只有**全部**存活副本
    ACK 才把 head 指向新修订，失联副本不能无限阻塞（有界超时后回退）。
    """

    __tablename__ = "connector_runtime_acks"
    __table_args__ = (
        # 唯一键必须带 scope：onebot 与 qqbot 可以同时停在"第 1 代"，
        # 少了 scope 这一列，第二个 scope 生效时会被唯一约束挡住。
        #
        # 同理必须带 instance_id：两个 onebot 实例都从 0 开始计代，
        # 少了它，实例 A 的第 3 代会挡住实例 B 的第 3 代——表现为
        # "切换成功但没 ACK"，而不是报错，属于最难查的那类。
        UniqueConstraint(
            "scope",
            "instance_id",
            "generation",
            "replica_id",
            name="uq_connector_ack_generation",
        ),
        Index("ix_connector_ack_generation", "generation"),
        Index("ix_connector_ack_scope", "scope"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(16))
    #: 这条 ACK 是哪个实例的。
    instance_id: Mapped[str] = mapped_column(
        String(16), default="default", server_default="default"
    )
    generation: Mapped[int] = mapped_column(Integer)
    replica_id: Mapped[str] = mapped_column(String(64))
    # prepared | activated | failed
    phase: Mapped[str] = mapped_column(String(16), default="prepared", server_default="prepared")
    # ok | degraded | unknown —— 与 phase 分开：切过去了但远端没连上是 degraded
    health: Mapped[str] = mapped_column(String(16), default="unknown", server_default="unknown")
    error_safe: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class ProviderTokenUsage(Base):
    """供应商当日已用 token。一行 = 一家供应商 + 一个本地日。

    ## 为什么单独一张表，而不是塞进 config_revisions 的 payload

    用量是**运行事实**，不是配置。塞进修订里会让每次调用都写一条新修订，
    修订历史会被用量刷成噪音，而回滚一份旧修订会连带把用量"回滚"掉。

    ## 为什么主键是 (provider_id, day)

    额度是"这家今天能用多少"。按职责分行会让同一家出现五行，加起来才是真实
    消耗——而任何一行单独看都不完整，超限判断必须先求和，那是每轮调用都要
    多一次聚合。用复合主键让"读一次就是全部"。

    ## 为什么 day 是 DATE 而不是时间戳

    额度按**本地日历日**清零（`ling.models.quota.local_day`）。存日期而不是
    时间戳，是为了让"跨天"这件事只是一次主键失配，不需要任何清理任务。

    ``estimated=True`` 表示这一格里有调用没拿到供应商的 usage 回执，数值来自
    本地估算。显示时必须区分，否则用户会把估算值当成账单。
    """

    __tablename__ = "provider_token_usage"
    __table_args__ = (
        UniqueConstraint("provider_id", "day", name="uq_provider_token_day"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    provider_id: Mapped[str] = mapped_column(String(64), index=True)
    day: Mapped[date] = mapped_column(sa.Date, index=True)
    tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    estimated: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Per-profile counters within this provider's total. No message, model or credential data.
    profile_usage: Mapped[dict[str, dict[str, int | bool]]] = mapped_column(
        JSONB, default=dict, server_default=sa.text("'{}'::jsonb")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, server_default=sa.text("now()")
    )


# ------------------------------------------------------------------ ops


class Operation(Base, TimestampMixin):
    """受控外部动作。计划不是结果，只有真实回执才能标完成。"""

    __tablename__ = "operations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(64), index=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    subject_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    state: Mapped[str] = mapped_column(String(32), default="proposed", index=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(48), nullable=True)


class DeliveryReceiptRow(Base):
    action_evidence: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    __tablename__ = "delivery_receipts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    operation_id: Mapped[str] = mapped_column(String(64), index=True)
    channel: Mapped[str] = mapped_column(String(32))
    state: Mapped[str] = mapped_column(String(32))
    platform_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class IdempotencyKey(Base):
    """入站事件去重：connector_instance + external_event_id 唯一。"""

    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint("scope", "key", name="uq_idempotency_scope_key"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(64))
    key: Mapped[str] = mapped_column(String(256))
    result_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OutboxEvent(Base):
    """同库事务 outbox：worker 至少一次处理，消费者按 id 去重。"""

    __tablename__ = "outbox_events"
    diag_trace: Mapped[str | None] = mapped_column(String(64), default=current_trace)
    diag_operation: Mapped[str | None] = mapped_column(String(64), default=current_operation)
    __table_args__ = (Index("ix_outbox_events_subject_state", "subject_id", "state"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    topic: Mapped[str] = mapped_column(String(64), index=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    state: Mapped[str] = mapped_column(String(24), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 哪个实例/进程处理的（多副本时诊断"谁做了这件事"）
    processed_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 这条事件属于哪个主体（可空：与主体无关的维护任务没有主体）。
    #
    # 为什么冗余到列上而不是从 payload 里取：取消时要按主体过滤，而 payload
    # 是 JSON，各 topic 的键名不同（`memory.extract` 用 `subject_id`，其它
    # topic 未必有）。在 JSON 上过滤既慢又不可靠。
    subject_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 入队时该主体的遗忘代次。消费者写库前比对：代次不一致 = 期间发生过
    # 遗忘请求，这次写入必须**静默作废**（不是报错——那是预期行为）。
    #
    # 只把 outbox 置成 cancelled 抓不住"已认领、正在跑"的任务：它们已经
    # 不在 pending 里了。代次是唯一能堵住"边删边写"的办法。
    forget_generation: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0"
    )


class ArchiveReview(Base):
    """An owner's replacement proof applies solely to the signed set of originals."""

    __tablename__ = "archive_reviews"
    __table_args__ = (
        Index("uq_subject_archive_review", "subject_id", "batch", unique=True,
              postgresql_where=sa.text("ended_at IS NULL")),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject_id: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[str] = mapped_column(String(64))
    actor_id: Mapped[str] = mapped_column(String(64))
    persona_id: Mapped[str] = mapped_column(String(64))
    batch: Mapped[str] = mapped_column(String(64))
    owner: Mapped[str] = mapped_column(String(32))
    source_account: Mapped[str] = mapped_column(String(160))
    source_id: Mapped[str] = mapped_column(String(64))
    source_holder: Mapped[str] = mapped_column(String(64))
    claim_id: Mapped[str] = mapped_column(String(64))
    proof_id: Mapped[str] = mapped_column(String(64))
    proof_version: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    target_window: Mapped[str | None] = mapped_column(String(64))
    target_stamp: Mapped[str | None] = mapped_column(String(64))
    request: Mapped[str] = mapped_column(String(64))
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ArchiveReviewItem(Base):
    __tablename__ = "archive_review_items"
    review_id: Mapped[str] = mapped_column(ForeignKey("archive_reviews.id", ondelete="CASCADE"), primary_key=True)
    memory_id: Mapped[str] = mapped_column(
        ForeignKey("memories.id", ondelete="CASCADE"), primary_key=True,
    )
    fingerprint: Mapped[str] = mapped_column(String(64))

    __table_args__ = (Index("ix_review_memory", "memory_id"),)


class MemoryGistDecision(Base):
    """A content-free fence against restoring an older, superseded understanding."""

    __tablename__ = "memory_gist_decisions"
    __table_args__ = (Index("ix_gist_decision_sources", "sources", postgresql_using="gin"),)

    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    batch_id: Mapped[str] = mapped_column(String(64))
    subject_id: Mapped[str] = mapped_column(String(64), index=True)
    window_id: Mapped[str] = mapped_column(String(64))
    through: Mapped[int] = mapped_column(Integer)
    superseded_through: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    action: Mapped[str] = mapped_column(String(16))
    sources: Mapped[list[str]] = mapped_column(ARRAY(String(64)))
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MemorySourceForgetMarker(Base):
    """Content-free record that survives clearing the original transcript."""

    __tablename__ = "memory_source_forget_markers"

    message_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject_id: Mapped[str] = mapped_column(String(64))
    window_id: Mapped[str] = mapped_column(String(64))
    turn_id: Mapped[str] = mapped_column(String(64))
    forgotten_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MemoryImportAlias(Base):
    """A secondary content-free key for the same original document."""

    __tablename__ = "memory_import_aliases"
    __table_args__ = (Index("ix_memory_import_aliases_source", "source_key"),)

    alias_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_key: Mapped[str] = mapped_column(String(64))


class MemoryImportForgetMarker(Base):
    """A content-free archive record key, independent of its destination account."""

    __tablename__ = "memory_import_forget_markers"

    source_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject_id: Mapped[str] = mapped_column(String(64))
    forgotten_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MemoryPurgeTombstone(Base):
    """一次记忆真删请求的墓碑。**不含任何正文**。

    用户要求「真删：原文和派生数据都从库里清掉」。清完之后必须留下痕迹，
    否则两件事做不到：

    1. **备份恢复后的防复活**：从旧备份恢复会把已删内容带回来。
       墓碑记录"这个主体在 T 时刻删过到第 N 代"，恢复后重放墓碑即可再删一次。
    2. **异步删除的进度**：删除要处理多张表与在途任务，不可能在一个请求里
       做完。前端要能答"删到哪一步了、删掉了多少"，而不是只说"已提交"。

    只存数字计数，不存被删的文本、不存来源 id：墓碑本身不能变成新的泄漏点。
    """

    __tablename__ = "memory_purge_tombstones"
    __table_args__ = (
        CheckConstraint(
            "state IN ('pending', 'running', 'done', 'failed')",
            name="ck_memory_purge_tombstones_state",
        ),
        CheckConstraint("generation >= 1", name="ck_memory_purge_tombstones_generation"),
        Index("ix_memory_purge_tombstones_subject", "subject_id", "requested_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # 发起人（后台管理页的操作者）。审计用，可空：系统触发的清理没有操作者。
    requested_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 请求时的代次。完成后与 `subjects.forget_generation` 相等；
    # 不等说明期间又有新请求，本行是"旧代次"的收尾记录。
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    # pending → running → done | failed
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    memories_deleted: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    episodes_deleted: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    core_deleted: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    awareness_deleted: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    events_cancelled: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    embeddings_deleted: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    entities_deleted: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 检索日志的删除数**必须单独记**：`memory_retrieval_logs.query` 存的是用户
    # 原话，是整条链上最容易漏、也最需要"能证明删过"的一张表。混进别的计数里，
    # 就答不出"那句原话到底清了没有"。
    retrieval_logs_deleted: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0"
    )
    # 历史事件 payload 的脱敏数（done/dead/cancelled 里残留的原文）。
    events_scrubbed: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 失败原因码（不存异常正文：异常里常常带着被删数据的片段）
    error_code: Mapped[str | None] = mapped_column(String(48), nullable=True)


class ActorState(Base):
    """角色权威版本栅栏。提交前检查 revision，避免旧草稿覆盖新状态。"""

    __tablename__ = "actor_states"

    actor_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    # Migration provenance for restoring an untouched counter on downgrade.
    original_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    repaired_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    persona_id: Mapped[str] = mapped_column(String(64))
    last_event_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class BodyEpisode(Base):
    """A private attempt and one resulting observation in the role's simulated world."""

    __tablename__ = "body_episodes"
    __table_args__ = (Index("ix_body_actor_time", "actor_id", "occurred_at"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    persona_id: Mapped[str] = mapped_column(String(64))
    segment_id: Mapped[str] = mapped_column(String(64))
    activity_id: Mapped[str | None] = mapped_column(String(64))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    proposal: Mapped[dict] = mapped_column(JSONB)
    result: Mapped[dict] = mapped_column(JSONB)
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PresenceState(Base, TimestampMixin):
    """同一角色的社交负担、饱腹和模拟身体状态。

    由时间和实际事件共同推进，与每次事件递增的 ActorState 版本栅栏分开。
    """

    __tablename__ = "presence_states"
    __table_args__ = (
        CheckConstraint(
            "satiety BETWEEN 0 AND 100", name="ck_presence_states_satiety"
        ),
    )

    actor_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # 仅保留历史列；业务不再读取或更新，也不从旧值推测体感。
    energy: Mapped[int | None] = mapped_column(Integer)
    # 0-100。社交负担只提供交流背景，不能推断是否忙碌或睡着。
    social_load: Mapped[int] = mapped_column(Integer, default=20, server_default="20")
    # 0-100 饱腹（模拟值，不是生理指标）。与社交负担共用同一个 `settled_at`
    # 惰性结算：不另起"饥饿 tick"。默认 70 是**模拟初值**，不伪造过去的餐食。
    satiety: Mapped[int] = mapped_column(
        Integer, default=70, server_default=sa.text("70")
    )
    body: Mapped[dict] = mapped_column(
        JSONB, default=dict, server_default=sa.text("'{}'::jsonb")
    )
    # 上次结算时间：按经过时间衰减，避免"每次读都扣一次"
    settled_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class ActorRoutineRow(Base):
    """角色的软作息：几点醒、几点歇。

    **软**的意思是：它是活动可以发生的宽窗口，不是"到点必须执行"。
    用户来聊天可以打断，被打断的活动可以恢复。

    与 ``CommitmentRow`` 明确分开：那是**对用户的硬承诺**（"周五提醒我"），
    这里是角色自己的节奏。两者混在一起会导致"角色没按作息起床"
    和"答应了用户却没做到"被当成同一类失信。
    """

    __tablename__ = "actor_routines"

    actor_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # IANA 时区。角色自己的晨晚边界按它算，绝不从服务器时区推断
    timezone: Mapped[str] = mapped_column(
        String(64), default="Asia/Shanghai", server_default="Asia/Shanghai"
    )
    # 0-1439。允许 wake > rest 表达跨午夜（例如凌晨 2 点睡、10 点起）
    wake_minute: Mapped[int] = mapped_column(Integer, default=8 * 60, server_default="480")
    rest_minute: Mapped[int] = mapped_column(Integer, default=23 * 60, server_default="1380")
    # configured（用户/人格设定） / default
    source: Mapped[str] = mapped_column(String(16), default="default", server_default="default")
    revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class AgendaPlanRow(Base, TimestampMixin):
    """角色自己的一件小事（"上午读会儿书"）。

    硬规则：
    - ``commitment_level`` 区分 tentative / confirmed。
      tentative 只能在相关话题出现，不能说成"约好了"
    - 计划**永远不能**被写成已完成 —— 完成必须来自 ``ActivityRow``
      且有完成证据
    """

    __tablename__ = "agenda_plans"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(32))
    title: Mapped[str] = mapped_column(String(120))
    # The owner-only name never enters legacy agenda text.
    calendar_title: Mapped[str | None] = mapped_column(String(120), nullable=True)
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    timezone: Mapped[str] = mapped_column(
        String(64), default="Asia/Shanghai", server_default="Asia/Shanghai"
    )
    # tentative（可能）/ confirmed（已确认）
    commitment_level: Mapped[str] = mapped_column(
        String(16), default="tentative", server_default="tentative"
    )
    # planned / active / done / cancelled / skipped
    state: Mapped[str] = mapped_column(
        String(16), default="planned", index=True, server_default="planned"
    )
    place_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_event_ids: Mapped[list] = mapped_column(
        JSON, default=list, server_default=sa.text("'[]'::json")
    )
    revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class SceneCommitRow(Base):
    """角色的"此刻在做什么"——短时、可中断、有有效期。

    设计要点（参照 `runtime_scene_resolver` 的 commit/valid_until 思路，
    但**不照抄它的进程内字典**）：
    - 带 ``valid_until``：过期就不能当现状说，避免"我还在读书"说了三天
    - 带 ``origin``：区分模拟生活与真实回执，模拟的不能冒充现实
    - ``source_event_ids`` 只存事件 id，不存原文，读时再经受众裁决
    """

    __tablename__ = "scene_commits"

    actor_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # chat / focus / rest / errand / unknown
    state: Mapped[str] = mapped_column(String(16), default="unknown", server_default="unknown")
    activity_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    place_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # simulated（模拟生活） / tool_receipt（有真实回执） / user_stated
    origin: Mapped[str] = mapped_column(String(24), default="simulated", server_default="simulated")
    source_event_ids: Mapped[list] = mapped_column(
        JSON, default=list, server_default=sa.text("'[]'::json")
    )
    committed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    # 过了这个时刻就不能再作为现状自述
    valid_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class OpsAlertState(Base):
    """告警去重状态：同一告警在间隔内只推一次。

    不做去重的话，worker 挂一小时会推几百条，很快让人开始忽略通知——
    真正需要处理的那条就淹在噪声里。状态恢复时删行，下次能立刻再推。
    """

    __tablename__ = "ops_alert_state"

    fingerprint: Mapped[str] = mapped_column(String(128), primary_key=True)
    last_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class EntityRow(Base, TimestampMixin):
    """实体：人、地点、项目、宠物等可被反复提到的对象。

    为什么需要：现在记忆只记录"用户有什么属性"，没有实体概念。
    用户问"我妈提过的那个人后来怎样"时，只能指望文本碰巧命中，
    而不是沿实体关系定位。

    ``aliases`` 存同一实体的不同叫法（妈/母亲/老妈）——
    没有别名归并，"换个叫法就串不起来"仍然成立。
    """

    __tablename__ = "entities"
    __table_args__ = (
        UniqueConstraint("subject_id", "source_key", name="uq_entities_subject_source"),
        Index(
            "uq_entities_legacy_name", "subject_id", "name", unique=True,
            postgresql_where=sa.text("source_key IS NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject_id: Mapped[str] = mapped_column(String(64), index=True)
    name: Mapped[str] = mapped_column(String(64))
    source_key: Mapped[str | None] = mapped_column(String(96), nullable=True)
    kind: Mapped[str] = mapped_column(String(24), default="other", server_default="other")
    # 同一实体的其他叫法（小写归一化后比对）
    aliases: Mapped[list] = mapped_column(JSON, default=list, server_default=sa.text("'[]'::json"))


class MemoryEntityRow(Base):
    """记忆 ↔ 实体 的关联（多对多）。

    ``role`` 说明这条记忆与实体是什么关系（about/with/about_family…），
    让"沿实体找相关记忆"能带语义而不只是全量关联。
    """

    __tablename__ = "memory_entities"
    __table_args__ = (
        Index("ix_memory_entities_entity", "entity_id"),
        CheckConstraint("record_type IN ('memory', 'experience')", name="ck_memory_entities_record_type"),
    )

    memory_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    entity_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    record_type: Mapped[str] = mapped_column(String(16), primary_key=True, server_default="memory")
    role: Mapped[str] = mapped_column(String(24), default="about", server_default="about")
    source_reference: Mapped[str | None] = mapped_column(String(200), nullable=True)
    source_label: Mapped[str | None] = mapped_column(String(64), nullable=True)


class MemoryEmbeddingRow(Base):
    """记忆的稠密向量（可选能力，未配置 embedding 时不写）。

    单独成表而不是给 ``memories`` 加列：
    - 换 embedding 模型时要整体重建，独立表可以直接 truncate 重建
    - 不是每条记忆都需要向量（Episode 与 Assertion 择需）
    - 向量体积大，不该拖慢主表扫描

    没有 pgvector 扩展，检索时在候选集上算余弦（个人规模够用；
    上万条时应改用 pgvector 或外部向量库）。
    """

    __tablename__ = "memory_embeddings"
    __table_args__ = (
        Index("ix_memory_embeddings_model", "model_id"),
    )

    # 主键必须是 (memory_id, model_id) 复合：换 embedding 模型时要能并存
    # 多套向量。只用 memory_id 作主键时，新模型写向量会撞主键冲突，
    # 且异常被吞后事务失效，后续召回报 PendingRollbackError（实测）。
    memory_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    model_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    dim: Mapped[int] = mapped_column(Integer)
    # 向量用 JSON 存：避免依赖 pgvector；缺点是占空间、无索引加速
    vector: Mapped[list] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class CoreMemoryRow(Base, TimestampMixin):
    """核心记忆按标签保存，每轮按受众、优先级和上下文容量选取。

    边界、称呼、重要约定等内容可直接参与当轮选择，无需先命中长期记忆检索。
    保存条数不设固定上限。未入选的条目仍可用于后续轮次。

    ``label`` 是稳定标识（称呼/边界/禁忌/约定/重要日期…），同一 subject 下同名
    label 只一条，避免"关于边界记了十条互相矛盾"。
    """

    __tablename__ = "core_memories"
    __table_args__ = (
        UniqueConstraint("subject_id", "label", name="uq_core_memories_subject_label"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject_id: Mapped[str] = mapped_column(String(64), index=True)
    label: Mapped[str] = mapped_column(String(64))
    text: Mapped[str] = mapped_column(Text)
    # 优先级：预算不够时先保留优先级高的（数字越小越先保留）
    priority: Mapped[int] = mapped_column(Integer, default=100, server_default="100")
    # 来源：manual（用户显式要求记住）/ derived（从长期记忆提升）
    origin_kind: Mapped[str] = mapped_column(String(24), default="manual", server_default="manual")
    # 归属作用域：private 只在该 subject 的私聊；group 在群里也生效
    scope: Mapped[str] = mapped_column(String(24), default="private", server_default="private")
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True, server_default="true")
    source_memory_id: Mapped[str | None] = mapped_column(
        ForeignKey("memories.id", name="fk_core_memories_source_memory", ondelete="CASCADE"),
        nullable=True, unique=True,
    )


# ------------------------------------------------------------------ 跨实例协调（多进程部署）


class TurnControlRow(Base):
    """轮次停止信号（跨实例）。

    单进程时 stop 只需内存令牌；多实例时"在实例 A 点停止、轮次跑在实例 B"
    必须能传递。这里用一张极小的表 + 定期轮询实现，不引入 Redis。

    **主键是 (turn_id, attempt)，不是 turn_id**：停止信号属于"这一轮"，
    而"这一轮"的标识是 ``turn_id + attempt``。retry 复用同一个 turn_id
    （只把 attempt 加一），若信号只按 turn_id 绑定，上一轮留下的停止标记
    会让**每一次重试出来的新一轮立刻被停掉**——实测在 0.5s 轮询间隔下，
    重试后的新一轮首次检查就命中旧标记，直接收敛成 stopped，
    重试多少次都一样（用户看到"重试永远没回复"）。

    按 attempt 隔离后：旧标记只对旧 attempt 生效（旧轮次照样停得下来），
    新一轮查的是自己那一行，天然不命中。
    """

    __tablename__ = "turn_controls"

    turn_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # 与 Turn.attempt 对齐。存量行默认 1：既兼容旧数据，
    # 又让"上一轮留下的幽灵标记"在 retry（attempt≥2）后自然失效。
    attempt: Mapped[int] = mapped_column(Integer, primary_key=True, default=1, server_default="1")
    stop_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class SpeakLeaseRow(Base):
    """发言仲裁租约（跨实例）。actor_id 唯一 → 同一角色同时只在一个窗口说话。

    用 ``INSERT ... ON CONFLICT DO UPDATE ... WHERE 过期或同窗口`` 实现原子获取，
    不需要分布式锁服务。租约到期自动可被抢占，避免实例崩溃后永久锁死。
    """

    __tablename__ = "speak_leases"

    actor_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    window_id: Mapped[str] = mapped_column(String(64))
    turn_id: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    # 排队 key 列表（window#turn），让提升顺序在实例间一致
    queue: Mapped[list] = mapped_column(JSON, default=list, server_default=sa.text("'[]'::json"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


# ------------------------------------------------------------------ 会话隔离与跨会话意识


class PrivateContinuity(Base):
    """A bounded legacy endpoint set plus explicit, directed choices by this person."""

    __tablename__ = "private_continuity"
    subject_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    original: Mapped[dict] = mapped_column(JSON, default=dict)
    choices: Mapped[dict] = mapped_column(JSON, default=dict)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class SessionPolicyRow(Base, TimestampMixin):
    """每个 subject 的会话隔离模式（ADR-0004）。

    为什么放在这里而不是 config revision：这是**用户隐私选择**，不是模型配置；
    也不能放窗口上——同一人在不同窗口必须看到一致的模式。
    """

    __tablename__ = "session_policies"

    subject_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # sealed | per_window | continuous
    mode: Mapped[str] = mapped_column(String(24), default="per_window", server_default="per_window")
    # 切换模式时的修订号，便于审计与"切换后旧派生是否失效"的判断
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")


class UserPreferenceRow(Base, TimestampMixin):
    """每个 subject 的**用户自己的**偏好（当前只有时区）。

    为什么单独一张表、而不是塞进 `config_revisions.payload`：

    - 它是**用户的事实**，不是模型/行为配置。修订的语义是"我们怎么跑"，
      回滚到旧修订不该把"我在东八区"一起回滚掉。
    - 它决定"今天"的边界（总览日程、主动联系日限额）与勿扰时段落在哪几小时。
      落进修订意味着改它要走一次发布，而发布失败会让勿扰时段整段算错。

    参照 `SessionPolicyRow` 的做法：按 subject 主键、独立成表、不进修订。

    ``timezone`` 为空 = **没设过**（不是"设成了空字符串"）。解析优先级见
    ``ling/settings/user_preferences.py``：偏好 → 环境变量 → 默认
    ``Asia/Shanghai``。这个区分必须保留，否则"清掉偏好、回退默认"会变成
    一次隐式写入。
    """

    __tablename__ = "user_preferences"

    subject_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # IANA 名（如 Asia/Shanghai）。写入前已校验；读取时仍再校验一次，
    # 因为库里可能有手工改过的值。
    timezone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 改动次数。便于回答"这人的时区什么时候被改过"，与 SessionPolicyRow 对齐。
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    # 视频读取模式：``frames``（抽帧，默认）/ ``native``（原生视频输入）。
    # 为空 = 没设过，读侧按 ``frames`` 处理（见 settings/user_preferences.py）。
    # **用户偏好**，不是模型配置：换个模型不该把"我怎么看视频"重置掉。
    video_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    share_paused: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa.false())
    share_paused_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AwarenessItemRow(Base):
    """跨会话意识条目：派生投影，不是原文（ADR-0004 §3）。

    只存"事实与事件"，绝不存对话状态（上一句、指代、未答问题）。
    """

    __tablename__ = "awareness_items"
    __table_args__ = (Index("ix_awareness_subject_kind", "subject_id", "kind"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject_id: Mapped[str] = mapped_column(String(64), index=True)
    # actor_activity | subject_fact | group_event
    kind: Mapped[str] = mapped_column(String(32))
    # 第三人称中性摘要，不含任何原话
    text: Mapped[str] = mapped_column(Text)
    # actor_private | subject_scoped | group_scoped | public
    audience: Mapped[str] = mapped_column(String(32), index=True)
    source_window_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_visibility: Mapped[str] = mapped_column(
        String(32), default="window_private", server_default="window_private"
    )
    origin: Mapped[str] = mapped_column(
        String(32), default="user_statement", server_default="user_statement"
    )
    # 溯源：原事实被纠正/撤回时，派生条目必须能级联失效（此前实现的问题缺这列）
    source_event_ids: Mapped[list] = mapped_column(
        JSON, default=list, server_default=sa.text("'[]'::json")
    )
    consent_revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    policy_revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    invalidated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# ------------------------------------------------------------------ W2 记忆域


# Only preference facts intentionally identify several values in one turn.
MEMORY_PREFERENCE_VALUE_SLOTS = ("likes", "dislikes")
# Match PostgreSQL's reflected expression, not SQL shorthand that the server
# rewrites (IN -> ANY and trim(value) -> TRIM(BOTH FROM value)). Match the
# reflected CASE line breaks too: Alembic compares them. Keep in sync with 0109.
_MEMORY_TURN_VALUE_KEY = (
    "\nCASE\n"
    "    WHEN slot::text = ANY (ARRAY['likes'::text, 'dislikes'::text]) "
    "THEN COALESCE(TRIM(BOTH FROM value), ''::text)\n"
    "    ELSE ''::text\n"
    "END"
)


class MemoryRow(Base, TimestampMixin):
    """长期记忆：情节/断言/技能。必须有证据、来源、受众与保留策略。

    ``(turn_id, text)`` 唯一：同一轮提取出的同一条断言只落一次。
    worker 至少一次处理，重试不能重复长记忆。
    """

    __tablename__ = "memories"
    __table_args__ = (
        Index("ix_memories_subject_kind", "subject_id", "kind"),
        Index("ix_private_import_batch", "subject_id", "import_batch",
              postgresql_where=sa.text("import_batch IS NOT NULL")),
        # The rendered assertion is never a key. A preference uses its
        # structured value; other slots still get one record per turn/phase.
        Index(
            "uq_memories_turn_slot_phase_value",
            "turn_id", "slot", "fact_phase", sa.text(f"({_MEMORY_TURN_VALUE_KEY})"),
            unique=True,
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(24))  # episode | assertion | procedure
    text: Mapped[str] = mapped_column(Text)
    origin: Mapped[str] = mapped_column(String(32))
    visibility: Mapped[str] = mapped_column(String(32))
    confidence: Mapped[float] = mapped_column(Float, default=0.5)
    source_event_ids: Mapped[list] = mapped_column(JSON, default=list)
    source_message_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    import_source: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    import_key: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    import_batch: Mapped[str | None] = mapped_column(String(64))
    import_proof: Mapped[str | None] = mapped_column(String(96))
    # 来源窗口与来源可见范围：跨受众过滤必须能判断"这是哪个群说的"
    # 没有这两列就只能按 visibility 粗过滤，"群 A 的内容进群 B" 拦不住。
    source_window_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # 产生这条记忆的**渠道账号**（如 "napcat-2:10001"）。
    #
    # 为什么不能只存 subject_id：同一自然人可以挂多个账号（QQ 大号/小号/
    # 微信），合并成同一个 subject 之后，"这条记忆是哪个号说的"就无从得知。
    # 合并可无损拆分的前提就是这一列——拆分时按它把记忆还回原来的账号。
    # 群窗口是多人的，事后按窗口反推不出来，所以必须在写入时就记下。
    source_account: Mapped[str | None] = mapped_column(
        String(160), nullable=True, index=True
    )
    # 产生这条记忆的轮次（幂等键；手工创建的记忆为 NULL）
    turn_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # 提取器的语义槽位（name / likes / lives_in / ...）。
    # 与文本无关，所以改措辞或换模板不会绕过去重。
    slot: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # 槽位的**值**本身（不含模板文字）。压缩级联要把同槽位的多条并成一条，
    # 靠解析 text 反推值既脆弱又容易错，所以直接存。
    value: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fact_phase: Mapped[str] = mapped_column(String(16), default="current", server_default="current")
    fact_operation: Mapped[str] = mapped_column(String(16), default="assert", server_default="assert")
    # 产生时的可见范围（subject_private / window_private / group_scope / public）
    source_visibility: Mapped[str] = mapped_column(
        String(32), default="subject_private", index=True, server_default="subject_private"
    )
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consent_revision: Mapped[int] = mapped_column(Integer, default=0)
    retracted: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    retract_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    retracted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    supersedes: Mapped[str | None] = mapped_column(String(64), nullable=True)
    superseded_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    embedding_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    retention_days: Mapped[int] = mapped_column(Integer, default=365)
    # 保留期到期后归档：不再参与检索，但**不物理删除**。
    # 理由：superseded_by 链、Episode.source_event_ids 都引用 id，
    # 物理删除会断链；备份恢复也可能让已删内容复活（DESIGN §10 墓碑检查）。
    archived_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    archive_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 最近一次被召回的时间（用于"长期不用"的判断；只在不常写的路径更新）
    last_recalled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # **实际注入**统计（区别于"被检索到"）：
    # 参照实现强调只有真正进入提示词的记忆才更新强化分——
    # 否则"检索到但被预算截掉"的记忆会被反复强化，越挤越优先，形成马太效应。
    access_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_injected_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class MemoryEpisode(Base, TimestampMixin):
    """情节记忆：谁、何时、何地、发生何事及证据。

    ``turn_id`` 唯一：同一轮次只允许一条情节。
    这是 worker 幂等的**数据库级**保证——重试时插入冲突即代表已写过，
    不需要 handler 自己做"先查后写"（那样仍有竞态）。
    """

    __tablename__ = "memory_episodes"
    __table_args__ = (
        UniqueConstraint("turn_id", name="uq_memory_episodes_turn"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject_id: Mapped[str] = mapped_column(String(64), index=True)
    window_id: Mapped[str] = mapped_column(String(64), index=True)
    # 产生这条情节的轮次（幂等键）
    turn_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # 来源窗口的可见范围：群里的情节不能当成私聊事实被召回
    source_visibility: Mapped[str] = mapped_column(
        String(32), default="subject_private", index=True, server_default="subject_private"
    )
    summary: Mapped[str] = mapped_column(Text)
    origin: Mapped[str] = mapped_column(String(32))
    visibility: Mapped[str] = mapped_column(String(32))
    source_event_ids: Mapped[list] = mapped_column(JSON, default=list)
    source_message_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    previous_message_id: Mapped[str | None] = mapped_column(
        ForeignKey("messages.id", ondelete="SET NULL", name="fk_memory_episodes_previous_message"), index=True,
    )
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    consent_revision: Mapped[int] = mapped_column(Integer, default=0)
    # 情节也会归档（不物理删除：source_event_ids 与后续断言引用它）
    archived_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )


class MemoryGistSweep(Base):
    """A resumable high-water mark. Transcript text never enters the job."""

    __tablename__ = "memory_gist_sweeps"

    subject_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16))
    through: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    selection: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    cursor_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cursor_id: Mapped[str | None] = mapped_column(String(64))
    queued: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[int] = mapped_column(Integer, default=0)
    step: Mapped[int] = mapped_column(Integer, default=0)


class MemoryGistBatch(Base, TimestampMixin):
    """A bounded slice of one conversation, a derived impression or a confirmed gist."""

    __tablename__ = "memory_gist_batches"
    __table_args__ = (
        Index("ix_gist_scope", "subject_id", "window_id", "last_sequence"),
        Index("ix_gist_messages", "message_ids", postgresql_using="gin"),
        Index("ix_gist_imports", "import_ids", postgresql_using="gin"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject_id: Mapped[str] = mapped_column(String(64))
    window_id: Mapped[str] = mapped_column(ForeignKey("windows.id", ondelete="CASCADE"))
    actor_id: Mapped[str] = mapped_column(String(64))
    visibility: Mapped[str] = mapped_column(String(32))
    persona_id: Mapped[str] = mapped_column(String(64))
    channel: Mapped[str] = mapped_column(String(32))
    account_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    identity_ref: Mapped[str | None] = mapped_column(String(64), nullable=True)
    access_revision: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(16), default="live", server_default="live")
    basis: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    message_ids: Mapped[list[str]] = mapped_column(ARRAY(String(64)))
    import_ids: Mapped[list[str]] = mapped_column(ARRAY(String(64)), default=list, server_default="{}")
    fingerprints: Mapped[dict] = mapped_column(JSONB, default=dict)
    version: Mapped[int] = mapped_column(Integer, default=1)
    processed: Mapped[int] = mapped_column(Integer, default=0)
    sealed: Mapped[bool] = mapped_column(Boolean, default=False)
    last_sequence: Mapped[int] = mapped_column(BigInteger)
    last_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    valid_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    recent: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    recent_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MemoryGist(Base, TimestampMixin):
    """A revisable event. The parent records *all* inputs, including uncited context."""

    __tablename__ = "memory_gists"
    __table_args__ = (Index("ix_gist_cues", "cues", postgresql_using="gin"),)

    cues: Mapped[list[str] | None] = mapped_column(ARRAY(Text))

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    batch_id: Mapped[str] = mapped_column(
        ForeignKey("memory_gist_batches.id", ondelete="CASCADE"), index=True,
    )
    title: Mapped[str] = mapped_column(String(120))
    gist: Mapped[str] = mapped_column(Text)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    evidence: Mapped[dict] = mapped_column(JSONB)
    mentioned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    edited: Mapped[bool] = mapped_column(Boolean, default=False)
    muted: Mapped[bool] = mapped_column(Boolean, default=False)


class MemoryGraphEventRow(Base, TimestampMixin):
    """一个由来源记录组成的可展开事件节点。

    这张表只保存**来源编排**，不把推测写成新的事实。`summary` 是从仍然
    可用的情节/记忆文本拼出的短句，`summary_origin` 记录它没有经过模型推理。
    来源失效时，重建任务会移除对应节点；原始记忆表仍是唯一事实来源。
    """

    __tablename__ = "memory_graph_events"
    __table_args__ = (
        UniqueConstraint("subject_id", "dedupe_key", name="uq_memory_graph_events_dedupe"),
        Index("ix_memory_graph_events_subject_time", "subject_id", "occurred_start"),
        Index("ix_memory_graph_events_subject_state", "subject_id", "state"),
        CheckConstraint(
            "state IN ('active', 'invalidated')",
            name="ck_memory_graph_events_state",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject_id: Mapped[str] = mapped_column(String(64), index=True)
    summary: Mapped[str] = mapped_column(Text)
    summary_origin: Mapped[str] = mapped_column(
        String(32), default="source_compilation", server_default="source_compilation"
    )
    visibility: Mapped[str] = mapped_column(String(32))
    source_visibility: Mapped[str] = mapped_column(String(32), index=True)
    source_window_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    occurred_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    occurred_end: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    source_event_ids: Mapped[list] = mapped_column(
        JSON, default=list, server_default=text("'[]'::json")
    )
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    dedupe_key: Mapped[str] = mapped_column(String(128))
    state: Mapped[str] = mapped_column(String(16), default="active", server_default="active")
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MemoryGraphEventSourceRow(Base):
    """事件节点到原始记忆/情节的有序边。"""

    __tablename__ = "memory_graph_event_sources"
    __table_args__ = (
        PrimaryKeyConstraint("event_id", "source_kind", "source_id"),
        Index("ix_memory_graph_event_sources_source", "source_kind", "source_id"),
    )

    event_id: Mapped[str] = mapped_column(
        ForeignKey("memory_graph_events.id", ondelete="CASCADE"),
    )
    source_kind: Mapped[str] = mapped_column(String(16))
    source_id: Mapped[str] = mapped_column(String(64))
    position: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class MemoryGraphThemeRow(Base, TimestampMixin):
    """由多个独立事件共同支撑的时期主题节点。"""

    __tablename__ = "memory_graph_themes"
    __table_args__ = (
        UniqueConstraint("subject_id", "dedupe_key", name="uq_memory_graph_themes_dedupe"),
        Index("ix_memory_graph_themes_subject_time", "subject_id", "period_start"),
        CheckConstraint(
            "state IN ('active', 'invalidated')",
            name="ck_memory_graph_themes_state",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject_id: Mapped[str] = mapped_column(String(64), index=True)
    summary: Mapped[str] = mapped_column(Text)
    summary_origin: Mapped[str] = mapped_column(
        String(32), default="topic_compilation", server_default="topic_compilation"
    )
    visibility: Mapped[str] = mapped_column(String(32))
    source_visibility: Mapped[str] = mapped_column(String(32), index=True)
    source_window_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    topic_terms: Mapped[list] = mapped_column(JSON, default=list, server_default=text("'[]'::json"))
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    dedupe_key: Mapped[str] = mapped_column(String(128))
    state: Mapped[str] = mapped_column(String(16), default="active", server_default="active")
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MemoryGraphThemeMemberRow(Base):
    """时期主题到独立事件节点的边。"""

    __tablename__ = "memory_graph_theme_members"
    __table_args__ = (
        PrimaryKeyConstraint("theme_id", "event_id"),
        Index("ix_memory_graph_theme_members_event", "event_id"),
    )

    theme_id: Mapped[str] = mapped_column(
        ForeignKey("memory_graph_themes.id", ondelete="CASCADE"),
    )
    event_id: Mapped[str] = mapped_column(
        ForeignKey("memory_graph_events.id", ondelete="CASCADE"),
    )
    position: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class SharedArrangement(Base):
    __tablename__ = "shared_arrangements"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    window_id: Mapped[str] = mapped_column(ForeignKey("windows.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SharedArrangementEvidence(Base):
    __tablename__ = "shared_arrangement_evidence"
    __table_args__ = (
        CheckConstraint(
            "(action IN ('proposed', 'rescheduled') AND scheduled_time IS NOT NULL AND place IS NOT NULL)"
            " OR (action IN ('confirmed', 'cancelled', 'completed') AND scheduled_time IS NULL AND place IS NULL)",
            name="ck_shared_arrangement_contribution",
        ),
    )

    message_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    arrangement_id: Mapped[str] = mapped_column(
        ForeignKey("shared_arrangements.id", ondelete="CASCADE"), index=True,
    )
    previous_id: Mapped[str | None] = mapped_column(String(64))
    subject_id: Mapped[str] = mapped_column(String(64), index=True)
    connector_instance: Mapped[str] = mapped_column(String(64))
    account_ref: Mapped[str] = mapped_column(String(128))
    turn_id: Mapped[str | None] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(16))
    scheduled_time: Mapped[str | None] = mapped_column(String(32))
    place: Mapped[str | None] = mapped_column(String(48))
    sequence: Mapped[int] = mapped_column(Integer)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SelfExperienceRow(Base, TimestampMixin):
    """角色**自己**的经历（"今天做了什么"）。

    为什么不复用 ``MemoryEpisode``：后者永远是
    ``(subject_id, window_id, turn_id)`` 形状——"我跟某人在某个窗口的一轮对话"。
    自我经历是 ``(actor_id, 来源活动)`` 形状，没有对话方、没有窗口、没有轮次。
    硬塞进一张表意味着每个查询都要带类型过滤、并且把三个非空列改成可空；
    出错时很难发现（一条缺 subject 的 episode 会被当成"和某人的记忆"召回）。

    证据规则：**只能由已完成且有证据的活动派生**。
    计划、打算、想象都不能写成经历——那是编造人生。
    """

    __tablename__ = "self_experiences"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_self_experiences_dedupe"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    # activity / scene / milestone
    kind: Mapped[str] = mapped_column(String(24), default="activity", server_default="activity")
    summary: Mapped[str] = mapped_column(Text)
    # 来源事件（activity:<id> 等）。用于追溯，也用于去重
    source_event_ids: Mapped[list] = mapped_column(
        JSON, default=list, server_default=sa.text("'[]'::json")
    )
    dedupe_key: Mapped[str] = mapped_column(String(192))
    origin: Mapped[str] = mapped_column(String(24), default="simulated", server_default="simulated")
    visibility: Mapped[str] = mapped_column(
        String(32), default="actor_private", server_default="actor_private"
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
    archived_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class MemoryRetrievalLog(Base):
    """检索审计：管理员可解释"为什么想起/没想起"。"""

    __tablename__ = "memory_retrieval_logs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    window_id: Mapped[str] = mapped_column(String(64), index=True)
    query: Mapped[str] = mapped_column(Text)
    hit_ids: Mapped[list] = mapped_column(JSON, default=list)
    filtered_out: Mapped[int] = mapped_column(Integer, default=0)
    strategy: Mapped[str] = mapped_column(String(48), default="fulltext+structured")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ------------------------------------------------------------------ W2 关系/情绪域


class RelationshipEvent(Base):
    """人际互动事件（有归因）。关系投影由事件驱动，不靠模型自述。

    ``(turn_id, kind)`` 唯一：同一轮同一类互动只记一次，
    保证 worker 重试不会重复放大关系数值。
    """

    __tablename__ = "relationship_events"
    __table_args__ = (
        UniqueConstraint("turn_id", "kind", name="uq_relationship_events_turn_kind"),
        Index("ix_relationship_group_review", "target_group_id", "kind", "occurred_at",
              postgresql_where=sa.text("target_group_id IS NOT NULL")),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    subject_id: Mapped[str] = mapped_column(String(64), index=True)
    # For group reviews subject_id preserves the original window for legacy lookups.
    # A group ID is never a person's identity or permission to read another route.
    target_group_id: Mapped[str | None] = mapped_column(ForeignKey("group_identities.id", ondelete="SET NULL"))
    # 产生这条事件的轮次（幂等键）
    turn_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(48))  # warmth|conflict|repair|boundary|shared
    weight: Mapped[float] = mapped_column(Float, default=0.1)
    origin: Mapped[str] = mapped_column(String(32))
    source_event_ids: Mapped[list] = mapped_column(JSON, default=list)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RelationshipState(Base, TimestampMixin):
    """关系投影：熟悉度/信任度/边界。可重算。"""

    __tablename__ = "relationship_states"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    subject_id: Mapped[str] = mapped_column(String(64), index=True, unique=True)
    familiarity: Mapped[float] = mapped_column(Float, default=0.0)
    trust: Mapped[float] = mapped_column(Float, default=0.0)
    boundaries: Mapped[list] = mapped_column(JSON, default=list)
    last_interaction_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class RelationshipPreference(Base, TimestampMixin):
    """A participant's topic boundary or an expression awaiting their approval."""

    __tablename__ = "relationship_preferences"
    __table_args__ = (
        UniqueConstraint("actor_id", "subject_id", "scope", "kind", "key", name="uq_relationship_preference"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    subject_id: Mapped[str] = mapped_column(String(64))
    scope: Mapped[str] = mapped_column(String(64))  # private or one group window ID
    kind: Mapped[str] = mapped_column(String(16))  # boundary | expression
    proactive_only: Mapped[bool | None] = mapped_column(Boolean)  # null for legacy rules and expressions
    key: Mapped[str] = mapped_column(String(160))
    text: Mapped[str] = mapped_column(String(160))
    state: Mapped[str] = mapped_column(String(16))  # pending | active | disabled
    source_message_id: Mapped[str | None] = mapped_column(
        ForeignKey("messages.id", ondelete="CASCADE", name="fk_relationship_preference_source"),
    )


class AffectState(Base):
    """短时情绪：强度 + 衰减。可以影响用词，不能放宽权限。

    ``(actor, emotion, scope, window_id)`` 唯一：并发 nudge 靠它做 upsert，
    否则两个事务会同时 INSERT 同一条情绪记录。
    """

    __tablename__ = "affect_states"
    __table_args__ = (
        UniqueConstraint(
            "actor_id", "emotion", "scope", "window_id", name="uq_affect_actor_emotion_scope"
        ),
        CheckConstraint(
            "valence IS NULL OR valence BETWEEN -1 AND 1",
            name="ck_affect_states_valence",
        ),
        CheckConstraint(
            "arousal IS NULL OR arousal BETWEEN -1 AND 1",
            name="ck_affect_states_arousal",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    emotion: Mapped[str] = mapped_column(String(32))  # calm|warm|tired|curious|uneasy
    intensity: Mapped[float] = mapped_column(Float, default=0.0)
    decay_per_hour: Mapped[float] = mapped_column(Float, default=0.15)
    # 作用域（ADR-0004 修正）：global = 可跨窗口的粗粒度语气趋势；
    # window = 只属于某个窗口（带具体原因，绝不跨窗口）。
    scope: Mapped[str] = mapped_column(
        String(16), default="global", index=True, server_default="global"
    )
    # global 作用域存空串而非 NULL：PostgreSQL 中 NULL 互不相等，
    # 会让 (actor, emotion, scope, window_id) 唯一约束对 global 行失效。
    window_id: Mapped[str] = mapped_column(String(64), default="", index=True, server_default="")
    # 最后产生/刷新这条情绪记录的轮次。worker 幂等的依据：
    # 同一 turn 对同一 (emotion, scope, window) 只调整一次，
    # 否则重复处理会不断叠加强度（此前实现的缺陷）。
    last_turn_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    cause: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Russell 二维连续状态（-1..1）。**可空**：旧行保留 NULL，由读取层按
    # `emotion` 标签映射；下一次写入才填。不在这里换衰减公式——
    # 调研建议指数衰减，但源码实际是线性，换公式会让旧情绪突然变长/变短。
    valence: Mapped[float | None] = mapped_column(Float, nullable=True)
    arousal: Mapped[float | None] = mapped_column(Float, nullable=True)


# ------------------------------------------------------------------ W2 世界/活动/目标


class WorldPlace(Base, TimestampMixin):
    """模拟地点。虚拟世界变量，不是现实地理位置。"""

    __tablename__ = "world_places"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    name: Mapped[str] = mapped_column(String(64))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    items: Mapped[list] = mapped_column(JSON, default=list)


class PhoneStateRow(Base, TimestampMixin):
    """她跟手机的关系：上次什么时候看、下次什么时候看、此刻在不在看。

    ## 为什么单独一张表

    不用 `activities.checkpoint` 塞：那是**某个活动自己的进度快照**，
    生命周期跟着活动走（活动结束就冻结）。看手机是**跨活动**的持续状态——
    写日记时也在看手机，出去吃饭时也在看手机，它不属于任何一个活动。

    ## 为什么"下次"要单独存，而不是算出来

    因为它**不是**"上次 + 固定间隔"。规则是：这次看完了才开始计时，
    而且在忙、在睡、刚聊完都会改间隔。存下来才能回答界面上那句
    「下次看手机 17:05」——现算的话每次刷新数字都不一样，人会看出来假。

    ## 状态机

    ``idle``（没在看）→ 到点了 / 被 @ 叫醒 → ``watching``（在看）
    → 收起 → 回到 ``idle``，**并把下次时间从现在起算**。
    """

    __tablename__ = "phone_states"

    actor_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # idle | watching
    state: Mapped[str] = mapped_column(String(16), default="idle", server_default="idle")
    # 在看的时候在看哪个应用/哪个窗口（"QQ · 摸鱼群"）；不看的时候为空
    watching_app: Mapped[str | None] = mapped_column(String(48), nullable=True)
    watching_ref: Mapped[str | None] = mapped_column(String(64), nullable=True)
    watching_since: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_looked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    next_look_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    # 上一轮看的时候有没有接话（给界面显示「没接话」/「回了谁」）
    last_result: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 那段时间本来在做什么（"在写日记"），界面上用来解释为什么是这个间隔
    last_context: Mapped[str | None] = mapped_column(String(128), nullable=True)
    opportunity: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=sa.text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, server_default=sa.text("now()")
    )


class ActivityRow(Base, TimestampMixin):
    """活动进程状态机：proposed → running → paused/completed/failed/cancelled。"""

    __tablename__ = "activities"
    __table_args__ = (
        UniqueConstraint("intent_id", name="uq_activities_intent_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(48))
    state: Mapped[str] = mapped_column(String(24), default="proposed", index=True)
    place_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    checkpoint: Mapped[dict] = mapped_column(JSON, default=dict)
    attention: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completion_evidence: Mapped[str | None] = mapped_column(Text, nullable=True)
    simulation_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    simulation_action: Mapped[str | None] = mapped_column(String(120))
    intent_id: Mapped[str | None] = mapped_column(String(64))
    # 来源计划（可空：临时起意没有计划）
    plan_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # simulated（模拟生活）/ tool_receipt（真实回执）/ user_stated
    origin: Mapped[str] = mapped_column(String(24), default="simulated", server_default="simulated")
    source_event_ids: Mapped[list] = mapped_column(
        JSON, default=list, server_default=sa.text("'[]'::json")
    )
    # 谁能知道。私聊促成的活动默认不进群聊
    visibility: Mapped[str] = mapped_column(
        String(32), default="subject_private", server_default="subject_private"
    )
    # 这条活动由哪个日程段（叶段）启动。可空 = 临时起意/历史活动。
    # **不复用 `plan_id`**：那一个字符串已经指 `agenda_plans`，
    # 让同一个字段指两张表会同时失去外键与审计能力。
    schedule_segment_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("schedule_segments.id", name="fk_activities_schedule_segment"),
        nullable=True,
        index=True,
    )


class ActivityForeground(Base):
    """The last witnessed attention switch for one actor."""

    __tablename__ = "activity_foregrounds"

    actor_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    target_ref: Mapped[str] = mapped_column(String(160))
    receipt_ref: Mapped[str] = mapped_column(String(240))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ActivityCompletionNotice(Base):
    """她已在原会话答应，在这项活动完成后告诉对方。"""

    __tablename__ = "activity_completion_notices"
    __table_args__ = (UniqueConstraint("activity_id", "window_id", name="uq_activity_notice_recipient"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    activity_id: Mapped[str] = mapped_column(ForeignKey("activities.id", ondelete="CASCADE"))
    window_id: Mapped[str] = mapped_column(ForeignKey("windows.id", ondelete="CASCADE"))
    message_id: Mapped[str] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"))
    subject_id: Mapped[str] = mapped_column(String(64))
    target_fingerprint: Mapped[str] = mapped_column(String(64))
    not_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    amended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class GoalRow(Base, TimestampMixin):
    """角色目标（自己的长期项目/短期打算）。"""

    __tablename__ = "goals"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    title: Mapped[str] = mapped_column(String(200))
    horizon: Mapped[str] = mapped_column(String(24), default="short")  # short|long
    state: Mapped[str] = mapped_column(String(24), default="active")
    progress: Mapped[float] = mapped_column(Float, default=0.0)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class CommitmentRow(Base, TimestampMixin):
    """对人的承诺（提醒/约定）。到期必须有真实投递状态。"""

    __tablename__ = "commitments"
    __table_args__ = (
        CheckConstraint("reserved_until IS NULL OR reserved_until >= due_at", name="ck_commitments_reservation"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    subject_id: Mapped[str] = mapped_column(String(64), index=True)
    window_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    text: Mapped[str] = mapped_column(Text)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    previous_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Legacy duration unknown / reminder at a point / interval with an explicit end.
    reserved_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reminder_event_id: Mapped[str | None] = mapped_column(String(64))
    timezone: Mapped[str] = mapped_column(String(64), default="Asia/Shanghai")
    state: Mapped[str] = mapped_column(String(24), default="active", index=True)
    delivery_operation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    delivery_state: Mapped[str | None] = mapped_column(String(24), nullable=True)
    source_event_ids: Mapped[list] = mapped_column(JSON, default=list)
    # 取消原因（用户撤回承诺时记录；撤回本身也是需要可解释的事实）
    cancel_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class SpeechSynthesisJob(Base):
    """一次消息合成的持久意图与本地字符预算，不冒充厂商计费单位。"""

    __tablename__ = "speech_synthesis_jobs"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    message_id: Mapped[str] = mapped_column(String(64), unique=True)
    provider_id: Mapped[str] = mapped_column(String(64), index=True)
    model_id: Mapped[str] = mapped_column(String(200))
    config_revision: Mapped[int] = mapped_column(Integer)
    voice_config_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    text_hash: Mapped[str] = mapped_column(String(64))
    input_characters: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(24))
    usage_source: Mapped[str] = mapped_column(String(24), default="unknown")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ProactiveOpportunity(Base):
    """主动机会：有时效、需过勿扰/限额/可达性硬门。"""

    __tablename__ = "proactive_opportunities"
    # 0027 里是「部分唯一索引」：只对非空 dedupe_key 去重。
    # 这里必须写成 Index(unique=True) + where，不能写成 UniqueConstraint：
    # 后者是整列唯一约束（含 NULL 语义差异），且 autogenerate 会认成两回事。
    __table_args__ = (
        Index(
            "ux_proactive_dedupe",
            "dedupe_key",
            unique=True,
            postgresql_where=sa.text("dedupe_key IS NOT NULL"),
        ),
        Index(
            "ix_proactive_actor_subject_created",
            "actor_id",
            "subject_id",
            "created_at",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    subject_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(48))
    reason: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(24), default="candidate", index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # 实际送达时间。每日限额按它计日，不按 created_at——
    # 23:50 创建、00:10 发送的机会不该占掉前一天的额度。
    sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    rejected_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 生成好的开场白。**NULL 表示还没生成**，不是"生成了空字符串"。
    #
    # `reason` 不能直接当消息发：那是内部推理（"问对方手机上聊天指什么项目"），
    # 发出去很怪。必须过一次生成，并把结果留在这里让人能先看到。
    draft_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    output_modality: Mapped[str] = mapped_column(String(16), default="text", server_default="text")

    # --- 阶段 4：因果来源与结构化原因 ---
    # 没有来源的机会不是"关心"，是随机打扰。
    # 纯"到八点了"只能触发检查，不能生成问候内容。
    source_event_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    related_memory_id: Mapped[str | None] = mapped_column(String(64))
    target_window_id: Mapped[str | None] = mapped_column(String(64))
    source_consent_revision: Mapped[int | None] = mapped_column(Integer)
    source_target_fingerprint: Mapped[str | None] = mapped_column(String(64))
    acknowledged_message_id: Mapped[str | None] = mapped_column(
        ForeignKey("messages.id", ondelete="SET NULL", name="fk_proactive_acknowledged_message"),
    )
    acknowledgement: Mapped[str | None] = mapped_column(String(16))
    # 同源同类型只允许一条：避免同一件事反复生成候选
    # 唯一性由上面的 `ux_proactive_dedupe` 偏索引保证（NULL 不去重）
    dedupe_key: Mapped[str | None] = mapped_column(String(192), nullable=True)
    # 结构化原因码（不是给用户看的文案）
    reason_code: Mapped[str | None] = mapped_column(String(48), nullable=True)
    # 最早可以说 / 最晚还值得说
    not_before: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    best_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 谁能知道这件事（机会本身也可能带隐私）
    visibility: Mapped[str] = mapped_column(
        String(32), default="subject_private", server_default="subject_private"
    )
    # 是否期待对方回应。生活分享默认 False——不能因为没人回就追问
    reply_expected: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    channel_hint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    delivery_operation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    delivery_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 最近一次由调度器实际执行的门控，不从当前配置推测旧记录。
    last_gate_allowed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_gate_reasons: Mapped[list | None] = mapped_column(JSON, nullable=True)
    last_gate_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ProactiveDraftBinding(Base):
    """主动草稿的目标与生成认领，不存人格正文或密钥。"""

    __tablename__ = "proactive_draft_bindings"
    __table_args__ = (
        CheckConstraint(
            "state IN ('preparing', 'generating', 'ready', 'uncertain', 'cancelled')",
            name="ck_proactive_draft_binding_state",
        ),
    )

    opportunity_id: Mapped[str] = mapped_column(
        ForeignKey("proactive_opportunities.id", ondelete="CASCADE"), primary_key=True
    )
    claim_token: Mapped[str] = mapped_column(String(32))
    state: Mapped[str] = mapped_column(String(16))
    target_window_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ------------------------------------------------------------------ W2 知识/设备/语音


class KnowledgeItem(Base, TimestampMixin):
    """外部知识与来源时效。来源必须可核验。"""

    __tablename__ = "knowledge_items"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    topic: Mapped[str] = mapped_column(String(200), index=True)
    claim: Mapped[str] = mapped_column(Text)
    source_url: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    source_kind: Mapped[str] = mapped_column(String(32), default="verified_source")
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    confidence: Mapped[float] = mapped_column(Float, default=0.5)
    # 归属：NULL = 公共知识（任何人可读）；非 NULL = 该 subject 私有。
    # 必须有这一层：source_kind 可以是 user_statement（"用户说他住在杭州"），
    # 这种条目如果全局可见，就是把一个人的自述喂给另一个人。
    owner_subject_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True
    )
    visibility: Mapped[str] = mapped_column(
        String(32), default="subject_private", server_default="subject_private"
    )
    # An older "public" selection did not mention use in ongoing work.
    work_granted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DeviceRow(Base, TimestampMixin):
    """已配对设备（手机/VR/桌面）。有独立权限与撤销。"""

    __tablename__ = "devices"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(32))  # phone|vr|desktop|robot
    name: Mapped[str] = mapped_column(String(64), default="设备")
    capabilities: Mapped[list] = mapped_column(JSON, default=list)
    permissions: Mapped[dict] = mapped_column(JSON, default=dict)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SpeechSegment(Base):
    """语音分段结果。partial 只用于字幕，final 才进主链。"""

    __tablename__ = "speech_segments"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    window_id: Mapped[str] = mapped_column(String(64), index=True)
    turn_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    kind: Mapped[str] = mapped_column(String(16), default="final")  # partial|final
    text: Mapped[str] = mapped_column(Text, default="")
    audio_ref: Mapped[str | None] = mapped_column(String(256), nullable=True)
    model_label: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ConsentRule(Base, TimestampMixin):
    """授权范围与有效期。撤权后派生投影必须失效。"""

    __tablename__ = "consent_rules"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject_id: Mapped[str] = mapped_column(String(64), index=True)
    scope: Mapped[str] = mapped_column(String(64))  # memory.cross_device|camera|location|publish
    granted: Mapped[bool] = mapped_column(Boolean, default=False)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class MessageAttachment(Base):
    __tablename__ = "message_attachments"
    __table_args__ = (UniqueConstraint("message_id", "ordinal", name="uq_attachment_message_ordinal"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    message_id: Mapped[str] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"))
    actor_id: Mapped[str] = mapped_column(String(64))
    window_id: Mapped[str] = mapped_column(String(64))
    ordinal: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(16))
    display_name: Mapped[str | None] = mapped_column(String(200))
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    platform_ref: Mapped[dict] = mapped_column(JSON)
    evidence_id: Mapped[str | None] = mapped_column(ForeignKey("media_evidence.id", ondelete="SET NULL"))
    read_state: Mapped[str] = mapped_column(String(32), server_default="not_requested", default="not_requested")
    read_reason: Mapped[str | None] = mapped_column(String(48))
    text_excerpt: Mapped[str | None] = mapped_column(Text)
    text_chars_total: Mapped[int | None] = mapped_column(Integer)
    content_sha256: Mapped[str | None] = mapped_column(String(64))
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class MediaEvidenceRow(Base, TimestampMixin):
    """媒体证据：一段图片/音频**被看到或被推断出**什么。

    为什么单独一张表而不是塞进 memory：媒体引用的生命周期比记忆短得多
    （``expires_at``），而且它的可信度决定它能不能进事实。混进 memory
    会丢掉"这是猜的还是看到的"这个区分。

    两条硬规则：

    1. **只在授权窗口被描述**。记录绑定 ``window_id``，别的窗口读不到；
       是否能描述由 ``media.inbound`` 授权决定，默认拒绝。
    2. **图像猜测不写事实**。``origin=model_inference`` 的描述永远
       ``fact_eligible=False``——模型看图说"这是一只猫"只是猜测，
       不能变成"用户养了一只猫"这样的记忆。
    """

    __tablename__ = "media_evidence"
    __table_args__ = (
        # 去重**按窗口**：同一张图在两个窗口里是两条独立证据
        # （各自的描述、各自的有效期）。只锁 dedupe_key 的话，后一个窗口
        # 拿到的是前一个窗口的证据，消息里引用的就不是用户刚发的那张。
        UniqueConstraint("dedupe_key", "window_id", name="uq_media_evidence_dedupe"),
        Index("ix_media_evidence_actor_window", "actor_id", "window_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    # 上传者的 subject；角色自己产生的素材为空
    subject_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    window_id: Mapped[str] = mapped_column(String(64), index=True)
    # image / audio / video / emoji
    kind: Mapped[str] = mapped_column(String(16), default="image", server_default="image")
    # 外部引用（对象存储 key、URL、本地相对路径），不存二进制
    media_ref: Mapped[str] = mapped_column(String(2048))
    # user_upload / camera / model_generated
    origin: Mapped[str] = mapped_column(
        String(24), default="user_upload", server_default="user_upload"
    )
    visibility: Mapped[str] = mapped_column(
        String(32), default="window_private", server_default="window_private"
    )
    # 保留授权主体与修订，避免两个人恰好采用相同版本号。
    consent_subject_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    consent_revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 看见了什么/推断出什么。**可能是猜的**，看 origin。
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 描述是谁产生的：human / model_inference
    description_origin: Mapped[str | None] = mapped_column(String(24), nullable=True)
    # **描述失败终态**：引用本身不可用（越界/超限/形式不支持）时写下时间与原因。
    #
    # 为什么需要一列而不是只靠内存里的一个"可重试"标志：`pending()` 只按
    # `description IS NULL` 过滤，没有任何地方消费"可重试"。所以只要一条
    # 引用永久不可用，它每一轮（每 60 秒）都会被重新捞出来重试，永远重试
    # 不完，日志里一条"下载失败"重复到把真问题淹掉。要真的停下来，终态
    # 必须**落库**。
    #
    # 不写进 `description` 的原因：那会把"没看到"伪装成"看到了但没内容"，
    # 既污染证据，又让 `fact_eligible` / 上下文装配误判。
    describe_failed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 失败原因（截断到 200 字）。给运维看，不参与判定。
    describe_failed_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # Temporary download faults pause automatic work only. An explicit read can still succeed.
    download_failures: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    download_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    vision_failures: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    vision_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    source_event_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    dedupe_key: Mapped[str] = mapped_column(String(192))
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )


class MediaReadJob(Base):
    """一次**视频后台取证**作业（`media.video.read`，迁移 0058）。

    裁决见 `docs/ASYNC-TOOL-DECISION.md` §3：后台读取必须是一个**有主键、能被
    查询、能取消、能在崩溃后对账**的领域作业，而不是进程内的一个 task。

    ## 为什么不是 `operations` 表加个 type

    `operations` 记的是**投递**（一个 part 发到平台、拿到回执），它的状态词表
    围绕"发没发出去"；而这个作业的状态围绕"读没读到、能不能再花钱"。硬塞进
    去会让两边共享一套 `state` 字符串，而它们的合法转移完全不同——合成一张表
    之后，两边的状态机只能有一个活下来。

    ## 字段分四组

    1. **身份**：`call_id` 主键 + `actor/subject/window/evidence`。窗口用于
       "同窗口鉴权"，evidence 决定读谁。
    2. **因果**：`source_message_id/source_turn_id/source_attempt` 记"是谁在
       哪一轮要求的"。裁决明确**不从自然语言猜**用户想不想等，所以这个来源只
       用于审计与事后解释，**不作为**准入判据。
    3. **协议**：`request_key`（幂等键）+ `tool_version` + `mode` +
       `feedback_mode` + `authorization_ref`（登记时生效的那条授权修订）。
    4. **状态**：`state` + `error_code` + `result_ref` + 时间戳 + 租约。

    ## 约束

    - `UNIQUE(actor_id, window_id, request_key)`：同一个人在同一窗口里重发
      同一个 `request_key` 必须命中**同一个**作业，而不是排第二个。跨窗口不
      合并——两个窗口的授权与可见性不同，合并等于让 A 窗口的读取结果进 B 窗口。
    - **部分唯一索引** `(evidence_id, tool_version) WHERE state IN
      ('pending','running')`：同一证据同一版本最多一个在途作业。为什么是部分
      索引而不是普通唯一约束：终态之后**允许**再排一次（用户可能想再读一遍，
      或上次失败想重试），只是不允许"同一个证据同时有两个在途读取"——那会
      两次视觉调用、两次收费，而结果写的是同一行证据。
    """

    __tablename__ = "media_read_jobs"
    __table_args__ = (
        CheckConstraint(
            "state IN ('pending', 'running', 'succeeded', 'failed', 'timeout', 'unknown', "
            "'cancelled', 'expired', 'budget_denied')",
            name="ck_media_read_jobs_state",
        ),
        UniqueConstraint(
            "actor_id", "window_id", "request_key", name="uq_media_read_job_request"
        ),
        # 在途互斥（PostgreSQL 部分唯一索引）。
        Index(
            "uq_media_read_job_active_evidence",
            "evidence_id",
            "tool_version",
            unique=True,
            postgresql_where=text("state IN ('pending', 'running')"),
        ),
        Index("ix_media_read_jobs_actor_window", "actor_id", "window_id"),
        # 清理任务（第 3 步）按 state + deadline 扫过期/失联作业。
        Index("ix_media_read_jobs_state_deadline", "state", "deadline"),
        Index("ix_media_read_jobs_lease", "lease_owner", "lease_until"),
    )

    call_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    subject_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    window_id: Mapped[str] = mapped_column(String(64), index=True)
    evidence_id: Mapped[str] = mapped_column(String(64), index=True)

    # --- 因果：谁在什么时候要求的（**只用于审计，不作准入判据**）---
    source_message_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_turn_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 同一轮的第几次尝试。重试不删除已交付文本（与 messages.attempt 同语义）。
    source_attempt: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # --- 协议 ---
    request_key: Mapped[str] = mapped_column(String(128))
    # 工具版本：改行为就要改它。部分唯一索引按它分组。
    tool_version: Mapped[str] = mapped_column(String(64))
    # 首期只有 `video`（这个作业只读视频）。留字段是为了将来扩展时不用迁移。
    mode: Mapped[str] = mapped_column(String(24), default="video", server_default="video")
    # **首期固定 `evidence_only`**：只把结果写成证据，不主动补话。
    feedback_mode: Mapped[str] = mapped_column(
        String(32), default="evidence_only", server_default="evidence_only"
    )
    # 登记时生效的授权修订（`consent_revisions`）。撤权后据此判"这条还该不该读"。
    # 存的是**哪一条授权**，不是布尔：撤权审计时要指回具体的人。
    authorization_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # --- 状态机 ---
    # 取值见 `domains/media/jobs.py::JobState`。迁移里有 CHECK 约束兜底。
    state: Mapped[str] = mapped_column(
        String(24), default="pending", index=True, server_default="pending"
    )
    # 稳定错误码（`model_unavailable` / `download_failed` / ...），人话在接口里映射。
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 结果引用：成功时指向 **evidence_id**（描述写进那条证据，不另存一份副本）。
    # 为什么不是复制描述正文：证据是唯一的事实载体，复制一份就有两个"最新描述"。
    result_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    result_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)

    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=sa.text("now()")
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 排队截止：登记 + 15 分钟。超过还没开始 → 清理任务终结为 expired。
    deadline: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cancel_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 模型**可能已经调用**的时间。`unknown` 的判据：有它、但没有终态。
    model_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # --- 租约（第 3 步的执行栅栏）---
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 每次抢占 +1。结果提交时带 `WHERE lease_generation = :gen`，旧代次的提交
    # 更新行数为 0——这是"被接管的作业不会写出两份结果"的唯一保证。
    lease_generation: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class ActorIntentNote(Base):
    """A private note, not a fact about the world or a message to someone."""
    __tablename__ = "actor_intent_notes"
    intent_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    text: Mapped[str] = mapped_column(Text)
    source_ref: Mapped[str] = mapped_column(String(128))
    window_id: Mapped[str | None] = mapped_column(String(64))
    subject_id: Mapped[str | None] = mapped_column(String(64))
    visibility: Mapped[str] = mapped_column(String(32))
    state: Mapped[str] = mapped_column(String(24))


class IntentRow(Base, TimestampMixin):
    """她自己产生的「想做什么」——一个跨轮的待办念头。

    为什么要独立于 agenda / activity：

    - ``agenda_plans`` 是**日程**：有明确起止时间的安排
    - ``ActivityRow`` 是**实际在做的事**
    - 这里是**念头**：「等她上线要说这个」「回头问问那件事」

    三者混在一起会让"没按日程做"和"没想起来说"变成同一类失信。
    念头不是承诺，到期没做只是自动失效，不需要道歉。

    ``rationale`` 必须记下**为什么会有这个念头**，且引用具体来源。
    没有来源的意图不允许产生——"凭空想打个招呼"正是路线图明确排除的假自主。
    """

    __tablename__ = "intents"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_intents_dedupe"),
        Index("ix_intents_state_due", "state", "not_before"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    subject_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # 产生时的窗口：决定可见性上限，不能用来跨窗口
    window_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # The default TTL bounds the wait for a handoff; an explicit deadline also bounds the work.
    explicit_deadline: Mapped[bool] = mapped_column(Boolean, server_default=sa.true())
    # reply | note | act | reach_out
    kind: Mapped[str] = mapped_column(String(24), default="reach_out", server_default="reach_out")
    # 想达成什么（不是最终文案）
    goal: Mapped[str] = mapped_column(Text)
    # 为什么有这个念头。**必须引用具体来源**
    rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    # message / self / event
    source_kind: Mapped[str] = mapped_column(
        String(24), default="message", server_default="message"
    )
    source_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # For a private follow-up, [] means no extra relationship material was used.
    # NULL means the original choice predates source tracking.
    followup_sources: Mapped[list[str] | None] = mapped_column(ARRAY(Text))

    origin: Mapped[str] = mapped_column(
        String(32), default="model_inference", server_default="model_inference"
    )
    visibility: Mapped[str] = mapped_column(
        String(32), default="subject_private", server_default="subject_private"
    )

    # V1 handoffs retain legacy states on old rows; the new consumer only sets handed_off.
    handoff_ref: Mapped[str | None] = mapped_column(String(160), nullable=True)
    # open | consumed | dropped | expired
    state: Mapped[str] = mapped_column(
        String(24), default="open", index=True, server_default="open"
    )
    # 不到点不试
    not_before: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 过期就放弃，**不补发**
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    confidence: Mapped[float] = mapped_column(Float, default=0.5, server_default="0.5")
    dedupe_key: Mapped[str] = mapped_column(String(192))


class InteractionLoadRow(Base, TimestampMixin):
    """某个范围内的交互负担（"回烦了"的量化）。

    为什么不复用 ``ActorStateRow.social_load``：那是**整体**负担，
    跨窗口累计。而"被这个群烦到"和"被那个人烦到"是两件不同的事，
    混在一起会立刻变成跨受众泄露——群里的烦躁不该影响对私聊对象的态度。

    所以这里按 ``scope_key`` 隔离（用窗口 id），
    并且**按时间惰性衰减**：读的时候用时间戳推算，不需要定时任务。

    它只影响"要不要回、回多长"。**语气由人设决定，不由这个数值决定。**
    """

    __tablename__ = "interaction_load"
    __table_args__ = (
        UniqueConstraint("actor_id", "scope_key", name="uq_interaction_load_scope"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    # 作用域：窗口 id。跨受众的累计在这里是被禁止的
    scope_key: Mapped[str] = mapped_column(String(128))
    local_load: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    # 上次结算时间。衰减从这里推算，不靠后台任务
    settled_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class GroupIntentionRow(Base):
    """同一群只保留一份短期打算，清除时保留版本以拒绝旧决定。"""

    __tablename__ = "group_intentions"
    __table_args__ = (Index("ix_group_intentions_expiry", "expires_at"),)

    window_id: Mapped[str] = mapped_column(ForeignKey("windows.id", ondelete="CASCADE"), primary_key=True)
    version: Mapped[int] = mapped_column(BigInteger)
    binding: Mapped[str | None] = mapped_column(String(64))
    persona_id: Mapped[str | None] = mapped_column(String(64))
    note: Mapped[str | None] = mapped_column(String(160))
    scope: Mapped[str | None] = mapped_column(String(16))
    source_ids: Mapped[list[str] | None] = mapped_column(ARRAY(String(64)))
    source_proof: Mapped[str | None] = mapped_column(String(64))
    decision_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AttentionCursorRow(Base, TimestampMixin):
    """注意力调度游标：下次什么时候看这个窗口。

    与 ``Message.attention_state`` 是两件事：

    - 消息状态是**事实**（她看没看见这一条），逐条可审计
    - 调度状态是**计划**（下次何时看），每窗口一行

    混在一起要么每次轮询扫全部未读推算时间，要么把计划写进消息行——
    两者都会把简单查询变成全表更新。

    ``lease_until`` 配合 ``SKIP LOCKED`` 防多 worker 重复处理同一窗口。
    ``focused_until`` 是"正在看这个群"的租约——**带 TTL 的状态，不是事件**。
    """

    __tablename__ = "attention_cursor"
    # 索引名以 0035 迁移为准；`index=True` 会自动派生成
    # `ix_attention_cursor_next_due_at`，与既有索引对不上
    __table_args__ = (Index("ix_attention_cursor_due", "next_due_at"),)

    window_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    next_due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # 已处理到的消息序（只用于调度，不替代逐条的 attention_state）
    last_sequence: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    wait_context: Mapped[str | None] = mapped_column(String(64), nullable=True)
    focus_context: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 上次**真的调了模型**的时间。NULL 表示从没调过。
    # 不能拿 updated_at 代替：游标刚建出来时它等于现在，
    # 第一次轮询会被自己的冷却挡住。
    last_call_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    focused_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # @ 之后等补正文的硬截止
    mention_deadline: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class AttentionTicketRow(Base, TimestampMixin):
    """私聊的「待看票据」：消息已经收下、还没进她的决策（docs/ATTENTION-DESIGN.md §3）。

    一张票据 = 同一窗口里**一段还没看的消息**。两种等待共用它：

    - **连发合并**：有空时最后一条到达后再等一小会儿（默认 1 秒，从第一条起
      最多 3 秒 / 4 条），把连着发的几条当成一段话一起看、只回一次；
    - **忙时先放着**：她在忙/休息/睡觉时，票据推迟到她「瞄一眼通知」或忙完
      的时刻；期间新来的消息并进同一张票据。

    票据只表示「会去看」，**不是已经看见**：到期后由 API 进程的票据循环按
    最后一条消息重新走正常入站链路（与语音转写续跑同一条路），那时才把消息
    标成 ``seen``。

    同一窗口同时最多一张 ``pending``（部分唯一索引）；正在处理（``claimed``）
    期间新来的消息开一张新票据，交给下一次处理。
    """

    __tablename__ = "attention_tickets"
    __table_args__ = (
        Index(
            "uq_attention_tickets_pending_window",
            "window_id",
            unique=True,
            postgresql_where=text("state = 'pending' AND group_address IS NULL"),
        ),
        Index("ix_attention_tickets_state_due", "state", "due_at"),
        CheckConstraint(
            "state IN ('pending', 'claimed', 'done', 'cancelled')",
            name="ck_attention_tickets_state",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    window_id: Mapped[str] = mapped_column(String(64), index=True)
    subject_id: Mapped[str] = mapped_column(String(64))
    # 按到达顺序的本地消息 id；最后一个是续跑时的「当前这条」。
    message_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    latest_message_id: Mapped[str] = mapped_column(String(64))
    # 最后一条消息的入站信封（续跑时复用：回复目标、发送人称呼、事件 id）。
    envelope: Mapped[dict[str, Any]] = mapped_column(JSON)
    channel: Mapped[str] = mapped_column(String(32))
    # 可信实例身份 {"scope", "instance_id"}；旧式命名空间连接器为 NULL。
    trusted_instance: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    first_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # 为什么在等：burst（等对方说完）/ busy（她在忙，等她瞄一眼或忙完）
    wait_reason: Mapped[str] = mapped_column(String(16), default="burst")
    wait_context: Mapped[str | None] = mapped_column(String(64), nullable=True)
    group_address: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # 可向普通对话说明的等待类型（ok:kind）；旧的无来源标签不再讲述。
    busy_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # 她忙完的时刻（已知时）。瞄一眼之后仍在忙、选择先放着，就推到这里。
    free_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    state: Mapped[str] = mapped_column(String(16), default="pending")
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claim_generation: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 处理时被「仍在休息」推迟过几次（防止无限推迟，见 tickets.MAX_POSTPONES）
    postponed: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(String(200), nullable=True)


class AttentionPollLogRow(Base):
    """一次轮询的结论与成本。给"她的判断像不像人"提供可查的历史。

    记的是**每次轮询**而不是每条消息。**不存消息正文**：
    统计不需要正文，存了等于把私聊内容多复制一份到审计表。
    """

    __tablename__ = "attention_poll_log"
    # 窗口索引名以 0036 迁移为准（`ix_attention_poll_log_window`）；
    # polled_at 的 index=True 生成的 `ix_attention_poll_log_polled_at` 与迁移一致
    __table_args__ = (Index("ix_attention_poll_log_window", "window_id"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    window_id: Mapped[str] = mapped_column(String(64))
    polled_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
    unseen_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    llm_calls: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 影子基线：如果每条消息各调一次会调几次
    baseline_calls: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    decision: Mapped[str] = mapped_column(String(24))
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class TogetherSessionRow(Base, TimestampMixin):
    """共处会话（共读/共看/一起听）。

    原先是纯内存字典，重启即全丢、多 worker 互相看不见。
    共处是"正在一起做一件事"的状态，丢了用户只看到"刚才那个共读没了"，
    还没有任何错误提示——那是数据丢失，不是性能问题。
    """

    __tablename__ = "together_sessions"
    # 索引名以 0037 迁移为准（`ix_together_sessions_host`）
    __table_args__ = (Index("ix_together_sessions_host", "host_subject_id"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    title: Mapped[str] = mapped_column(String(200))
    host_subject_id: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16), default="active", server_default="active")
    # 每个参与者各自的上报位置。**服务端不猜"看到哪了"**——
    # 进度只能来自客户端真实回报。
    progress: Mapped[dict] = mapped_column(JSON, default=dict, server_default=sa.text("'{}'::json"))


class TogetherParticipantRow(Base):
    __tablename__ = "together_participants"
    # 索引名以 0037 迁移为准（`ix_together_participants_session`）
    __table_args__ = (
        UniqueConstraint("session_id", "subject_id", name="uq_together_participant"),
        Index("ix_together_participants_session", "session_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("together_sessions.id", ondelete="CASCADE"),
    )
    subject_id: Mapped[str] = mapped_column(String(64))
    display_name: Mapped[str] = mapped_column(String(128))
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# W2 需要新表时由对应批次提交迁移，主智能体协调 schema owner。


# ------------------------------------------------------------------ 她的一天（日程时间轴）
#
# 一条硬边界写在最前面：**计划是意向，不是事实**。这里的段只表达"想做什么/
# 若无新事可能怎样"，完成必须来自 `activities` 的完成证据，梦也不能回灌成经历。
#
# 三层（block/hour/minute）都是意向，父子段有意重叠；只有叶段可用于启动活动。
# 内部时间一律左闭右开 `[start_at, end_at)`，UTC after 入库，展示时由 IANA
# 时区投影。两个"日"的定义见 `domains/agenda/timeline.py`：
#   - 展示日：[D 00:00, D+1 00:00)（用户有效时区）
#   - 计划日：[D 04:00, D+1 04:00)（角色规范时区，以起点日期 D 命名）

DAY_PLAN_STATES: tuple[str, ...] = ("pending", "ready", "degraded")
SEGMENT_LAYERS: tuple[str, ...] = ("block", "hour", "minute")
SEGMENT_STATUSES: tuple[str, ...] = ("current", "superseded", "cancelled")
SEGMENT_ANCHOR_KINDS: tuple[str, ...] = ("", "sleep", "commitment")
SEGMENT_SOURCES: tuple[str, ...] = ("model", "rule", "baseline", "user")
BEHAVIOR_CALL_STATES: tuple[str, ...] = ("reserved", "committed", "failed", "expired")
DREAM_STATUSES: tuple[str, ...] = ("ready", "failed", "missed", "no_dream")

# ------------------------------------------------------------ 长程意向（§3A/§6）
#
# 意向是"有目标日期区间、**没有**执行时段"的目标，和 `day_plans` 的段是两种东西：
# `confirmed` 只代表"用户对这个目标/日期作过明确确认"，**不是**某时段的承诺。
# 硬锚点只能来自 commitments / confirmed agenda_plans / 周期规则 occurrence。
INTENTION_STATES: tuple[str, ...] = (
    "proposed",
    "planned",
    "confirmed",
    "completed",
    "missed",
    "abandoned",
    "expired_unknown",
)
INTENTION_TERMINAL_STATES: tuple[str, ...] = (
    "completed",
    "missed",
    "abandoned",
    "expired_unknown",
)
# 模型只能创 `proposed`；`user`/`actor`/`recurrence` 才允许带来源的 `planned`。
INTENTION_SOURCE_KINDS: tuple[str, ...] = ("model", "user", "actor", "recurrence")
# 意向类别：与段的活动类别同一套标签，另加 `travel`/`other`。**不含 sleep**：
# 睡眠只由作息锚点产生，不能靠一条"想睡觉"的意向变成时间轴上的段。
INTENTION_KINDS: tuple[str, ...] = (
    "meal",
    "work",
    "study",
    "reading",
    "exercise",
    "walk",
    "chore",
    "errand",
    "leisure",
    "social",
    "hobby",
    "rest",
    "commute",
    "travel",
    "free",
    "other",
)
# 周期规则**本批只建表、不做展开**（设计 §6：等夜间输入装配那一批再接）。
RECURRENCE_RULE_STATES: tuple[str, ...] = ("active", "paused", "cancelled")


def _in_check(column: str, values: tuple[str, ...], *, name: str) -> CheckConstraint:
    """生成 ``column IN ('a','b')`` 的 CHECK。

    枚举取值在 Python 侧同时导出（上面那几个常量），**服务和数据库各判一次**：
    只靠 DB 会让"未知取值"在写入时才炸；只靠服务层则手工改库/旧代码能绕过。
    """
    joined = ", ".join(f"'{value}'" for value in values)
    return CheckConstraint(f"{column} IN ({joined})", name=name)


class DayPlanRow(Base, TimestampMixin):
    """一个**计划日**的版本头（D 04:00 → D+1 04:00）。

    ``UNIQUE(actor_id, plan_day)`` 是日界幂等的唯一凭据：同一天只能有一行，
    所有并发 worker 都在这行上用 CAS ``revision`` 提交，重复调度只增版本、
    不增日期行。
    """

    __tablename__ = "day_plans"
    __table_args__ = (
        UniqueConstraint("actor_id", "plan_day", name="uq_day_plans_actor_day"),
        # 复合 FK 的目标：`schedule_segments` 用它保证"段和计划属于同一个 actor"。
        UniqueConstraint("id", "actor_id", name="uq_day_plans_id_actor"),
        Index("ix_day_plans_actor_window", "actor_id", "window_start_at"),
        CheckConstraint("revision >= 0", name="ck_day_plans_revision"),
        CheckConstraint(
            "window_end_at > window_start_at", name="ck_day_plans_window"
        ),
        _in_check("state", DAY_PLAN_STATES, name="ck_day_plans_state"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    # 计划日的起点日期（本地 D 04:00 那天），不是 UTC 日期
    plan_day: Mapped[date] = mapped_column(Date)
    # 生成这一版时用的角色规范时区与来源（preference/env/default）
    timezone: Mapped[str] = mapped_column(String(64), default="Asia/Shanghai")
    timezone_source: Mapped[str] = mapped_column(
        String(16), default="default", server_default="default"
    )
    # 排程快照版本：时区**或**作息变化时 +1。幂等键用它，
    # 让"换了时区要重排"与"同一天重复调度不重排"能区分开。
    timezone_revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    routine_revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    window_start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    window_end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # pending（还没生成）/ ready（模型或规则大纲已提交）/ degraded（兜底生成）
    state: Mapped[str] = mapped_column(
        String(16), default="pending", index=True, server_default="pending"
    )
    # model / rule / baseline：这一版大纲的可信来源。规则兜底必须能一眼看出来。
    generation_source: Mapped[str] = mapped_column(
        String(16), default="rule", server_default="rule"
    )
    # None follows the routine. An explicit open night differs from a missing choice.
    night: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    calendar_refresh_required: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa.false())
    # Owner-only projection of the latest accepted outline. No model reasoning or original prompts.
    outline: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # 最近一次失败/降级的确定性原因码（不含正文、不含路径）
    last_error_code: Mapped[str | None] = mapped_column(String(48), nullable=True)
    # 最近一次模型大纲成功提交的时间；旧数据与只有规则兜底时为未知。
    last_model_outline_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class ScheduleIntentionRow(Base, TimestampMixin):
    """一条**有目标日期区间、没有执行时段**的长程意向（设计 §3A）。

    ## 三个对象必须分清

    - ``day_plans(D)``：某一天可修订的候选时间轴；
    - ``schedule_intentions``：指向未来日期区间的**有来源目标**，尚无时段；
    - ``commitments`` / confirmed ``agenda_plans`` / 周期 occurrence：才可能提供
      D 的**不可移动时间锚点**。

    所以 ``state='confirmed'`` **不是**"某个时段已经约好"：它只表示用户对这个
    目标/日期作过明确确认，仍然是高优先**软偏好**。把 `confirmed` 当硬占用会
    让"周五想旅行"凭空堵掉整周的时间轴。

    本表也**不承载**完成事实：``completed`` 只保存证据引用，事实入库仍归
    ``activities`` + 完成证据链，绝不写 ``self_experiences``。

    ## 唯一性与幂等

    ``UNIQUE(actor_id, source_kind, source_ref, target_start_day, target_end_day)``
    是"同一来源重放返回原 ID"的凭据。**不用**标题或 JSON 做唯一性：标题会改，
    JSON 在 PostgreSQL 里没有稳定的相等语义。

    ## 状态与证据

    - ``proposed`` 模型/歧义候选，``planned`` 有明确来源的愿望，``confirmed``
      有**独立确认来源**（CHECK 要求 ``confirmation_source_ref`` 非空）；
    - 终态 ``completed/missed/abandoned/expired_unknown`` 不可复活；
    - 终态必须带证据引用，**只有** ``expired_unknown`` 例外——"过期 = 不知道"，
      没有证据就不能写成 ``missed``。

    ## 两个版本号

    ``revision`` 是写入方的乐观锁（每次变更 +1）；``horizon_rev`` 只跟**展望
    投影**相关的变更走（状态/目标区间/priority/准备依赖/可见范围），夜间
    D+1…D+7 输入快照用它做 CAS。反复进入 prompt/展望**不构成升级证据**，也不会
    改动这两个值。

    ## 保留期（本批只写约定，清理任务不实现）

    终态正文 90 天后归档为"ID/状态/来源哈希/时间"的审计摘要，审计摘要至少留
    1 年；被计划段或决定引用的行不提前删。
    """

    __tablename__ = "schedule_intentions"
    __table_args__ = (
        UniqueConstraint(
            "actor_id",
            "source_kind",
            "source_ref",
            "target_start_day",
            "target_end_day",
            name="uq_schedule_intentions_source",
        ),
        Index(
            "ix_schedule_intentions_actor_horizon",
            "actor_id",
            "target_start_day",
            "state",
        ),
        CheckConstraint(
            "target_end_day >= target_start_day",
            name="ck_schedule_intentions_window",
        ),
        CheckConstraint(
            "(prep_due_day IS NULL) = (prep_source_ref IS NULL)",
            name="ck_schedule_intentions_prep_pair",
        ),
        CheckConstraint(
            "prep_due_day IS NULL OR prep_due_day < target_start_day",
            name="ck_schedule_intentions_prep_due",
        ),
        CheckConstraint(
            "state != 'confirmed' OR confirmation_source_ref IS NOT NULL",
            name="ck_schedule_intentions_confirmed_source",
        ),
        CheckConstraint("priority BETWEEN 0 AND 100", name="ck_schedule_intentions_priority"),
        CheckConstraint("revision >= 1", name="ck_schedule_intentions_revision"),
        CheckConstraint("horizon_rev >= 1", name="ck_schedule_intentions_horizon_rev"),
        _in_check("state", INTENTION_STATES, name="ck_schedule_intentions_state"),
        _in_check(
            "source_kind",
            INTENTION_SOURCE_KINDS,
            name="ck_schedule_intentions_source_kind",
        ),
        _in_check("kind", INTENTION_KINDS, name="ck_schedule_intentions_kind"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    # 目标区间用 `target_timezone` 的**本地日期**表达（与 plan_day 同为午夜日），
    # 不是 UTC 日期：解析/展示都按 IANA 时区投影，不能拿服务器时区推断。
    target_start_day: Mapped[date] = mapped_column(Date)
    target_end_day: Mapped[date] = mapped_column(Date)
    target_timezone: Mapped[str] = mapped_column(
        String(64), default="Asia/Shanghai", server_default="Asia/Shanghai"
    )
    # 类别（受 INTENTION_KINDS 白名单约束）；标题只是短主题，不参与唯一性。
    kind: Mapped[str] = mapped_column(String(32), default="other", server_default="other")
    title: Mapped[str] = mapped_column(String(120))
    state: Mapped[str] = mapped_column(String(24), default="proposed", server_default="proposed")
    # model / user / actor / recurrence
    source_kind: Mapped[str] = mapped_column(String(16))
    # 来源 ID：turn_id / commitment_id / recurrence_rule_id / 上游 intention_id。
    # 撤回时按它递归传播（下游意向用 `source_ref=<上游 intention_id>` 表示派生）。
    source_ref: Mapped[str] = mapped_column(String(160))
    # 授权/证据引用：`confirm()` 写确认来源；终态写完成/失败/撤回的依据。
    # 终态会覆盖确认时的值，所以**确认来源另存** `confirmation_source_ref`。
    resolution_evidence_ref: Mapped[str | None] = mapped_column(String(160), nullable=True)
    confirmation_source_ref: Mapped[str | None] = mapped_column(
        String(160), nullable=True
    )
    confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 前置依赖（§3A）：只有**另有来源**的准备依据才允许落准备段；二者同空或同非空。
    # 用户确认"目标"不顺带确认模型猜的准备事项。
    prep_source_ref: Mapped[str | None] = mapped_column(String(160), nullable=True)
    prep_due_day: Mapped[date | None] = mapped_column(Date, nullable=True)
    # 0-100。展望排序在同状态内用它打破平手，不改变状态优先级。
    priority: Mapped[int] = mapped_column(Integer, default=50, server_default="50")
    calendar_selected_day: Mapped[date | None] = mapped_column(Date)
    calendar_duration_minutes: Mapped[int | None] = mapped_column(Integer)
    observation_refs: Mapped[list] = mapped_column(JSON, default=list, server_default=sa.text("'[]'::json"))
    horizon_rev: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    # actor_private / subject_private / window_private / group_scope / public
    visibility: Mapped[str] = mapped_column(
        String(32), default="actor_private", server_default="actor_private"
    )
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")


class ScheduleRecurrenceRuleRow(Base, TimestampMixin):
    """用户确认的周期规则：**精确本地时段 + 有效期**（设计 §6）。

    展开由 agenda.calendar 完成：

    - 只在**用户确认了精确时段和有效期**后建 ``active``（`confirmation_source_ref`
      必填且每 actor 唯一）；
    - 按 ``weekday`` 在角色本地墙钟展开到 D 窗口，跨午夜拆成各计划日内的片段；
    - 从不让"通常周四上课"这种软习惯自动变成硬锚点。

    ``end_local_minute`` 允许到 1440（本地 24:00），表示"到当天结束"；跨午夜
    请建两条规则，而不是写 ``end < start``——那会让 DST/日界换算失去唯一定义。
    """

    __tablename__ = "schedule_recurrence_rules"
    __table_args__ = (
        UniqueConstraint(
            "actor_id",
            "confirmation_source_ref",
            name="uq_schedule_recurrence_rule_source",
        ),
        CheckConstraint("weekday BETWEEN 0 AND 6", name="ck_schedule_recurrence_weekday"),
        CheckConstraint(
            "start_local_minute BETWEEN 0 AND 1439 AND "
            "end_local_minute BETWEEN 1 AND 1440",
            name="ck_schedule_recurrence_minutes",
        ),
        CheckConstraint(
            "end_local_minute > start_local_minute",
            name="ck_schedule_recurrence_range",
        ),
        CheckConstraint(
            "effective_end_day >= effective_start_day",
            name="ck_schedule_recurrence_effective",
        ),
        _in_check("state", RECURRENCE_RULE_STATES, name="ck_schedule_recurrence_state"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    # 规则属于谁（可空：单角色部署里是角色自己的固定安排）
    subject_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 0=周一 … 6=周日（与设计 §6 一致；Python 的 weekday() 同一口径）
    weekday: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(120), default="固定作息", server_default="固定作息")
    start_local_minute: Mapped[int] = mapped_column(Integer)
    end_local_minute: Mapped[int] = mapped_column(Integer)
    timezone: Mapped[str] = mapped_column(
        String(64), default="Asia/Shanghai", server_default="Asia/Shanghai"
    )
    effective_start_day: Mapped[date] = mapped_column(Date)
    effective_end_day: Mapped[date] = mapped_column(Date)
    # active / paused / cancelled
    state: Mapped[str] = mapped_column(String(16), default="active", server_default="active")
    # 用户确认的凭据（消息/确认记录 ID）。**不是**模型输出，模型无权建 active 规则。
    confirmation_source_ref: Mapped[str] = mapped_column(String(160))
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    visibility: Mapped[str] = mapped_column(
        String(32), default="subject_private", server_default="subject_private"
    )


class ScheduleRecurrenceExceptionRow(Base):
    """Change or skip one occurrence, keyed by its original local date."""

    __tablename__ = "schedule_recurrence_exceptions"
    __table_args__ = (
        CheckConstraint(
            "(start_minute IS NULL AND end_minute IS NULL) OR "
            "(start_minute IS NOT NULL AND end_minute IS NOT NULL "
            "AND start_minute >= 0 AND end_minute <= 1440 AND start_minute < end_minute)",
            name="ck_schedule_recurrence_exception_minutes",
        ),
    )

    rule_id: Mapped[str] = mapped_column(
        ForeignKey("schedule_recurrence_rules.id", ondelete="CASCADE"), primary_key=True
    )
    occurrence_day: Mapped[date] = mapped_column(Date, primary_key=True)
    # Both absent means skip. Both present override the interval on this date.
    start_minute: Mapped[int | None] = mapped_column(Integer)
    end_minute: Mapped[int | None] = mapped_column(Integer)


class ScheduleCalendarChangeRow(Base):
    """A confirmed edit to one calendar, or the receipt for a repeated notice.

    The ordered edits retain the template and exceptions as they were known at
    the time. A new school term never rewrites the history of the previous one.
    """

    __tablename__ = "schedule_calendar_changes"
    __table_args__ = (
        Index(
            "uq_calendar_change_revision", "actor_id", "schedule_id", "revision",
            unique=True, postgresql_where=sa.text("action <> 'replay'"),
        ),
        UniqueConstraint("actor_id", "schedule_id", "notice_id", name="uq_calendar_notice"),
        CheckConstraint("revision > 0", name="ck_calendar_change_revision"),
        _in_check(
            "action", ("save", "cancel", "adjust", "restore", "replay"),
            name="ck_calendar_change_action",
        ),
        CheckConstraint(
            "(adjustment_id IS NOT NULL) = (action IN ('adjust', 'restore', 'replay'))",
            name="ck_calendar_change_adjustment",
        ),
    )

    actor_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    request_key: Mapped[str] = mapped_column(String(36), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    subject_id: Mapped[str] = mapped_column(String(64))
    schedule_id: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(16))
    adjustment_id: Mapped[str | None] = mapped_column(String(64))
    notice_id: Mapped[str | None] = mapped_column(String(120))
    payload: Mapped[dict] = mapped_column(JSONB)
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ScheduleSegmentRow(Base, TimestampMixin):
    """日程时间轴上的一个段（大块 / 小时 / 分钟）。

    ## 为什么父子段允许重叠

    大块是"想做什么"，子段是"若无新事可能怎样做"。它们不是并列任务，
    拿"段与段不许重叠"一刀切会把父子关系判成冲突。

    ## 为什么 `parent_key` 是非空字符串

    PostgreSQL 的 UNIQUE 对 NULL 互不相等：根段若把 `parent_id` 写成 NULL，
    根段的唯一约束就失效。只有独立确认的约定能用不同来源区分同一起点。
    所以根段用空串（与 `affect_states.window_id` 同一个理由）。

    ## 重叠防护分两层

    - 服务层（`agenda/timeline.py`）在事务里校验：叶段互不重叠、子段落在父段内、
      不压不可移动锚点；
    - 数据库层（迁移里，若能装 `btree_gist`）：同 actor 的 `current` 叶段加
      `EXCLUDE USING gist (actor_id WITH =, tstzrange(start_at,end_at,'[)') WITH &&)`。
      exclusion **只防叶段**，不限制父子、也不限制历史 superseded 行。
    """

    __tablename__ = "schedule_segments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["plan_id", "actor_id"],
            ["day_plans.id", "day_plans.actor_id"],
            name="fk_schedule_segments_plan_actor",
        ),
        # 复合自引用：子段的 parent 必须属于**同一个 plan**。
        # 只写 parent_id 单列 FK 时，模型给一个别的 plan 的段 ID 也能通过。
        UniqueConstraint("id", "plan_id", name="uq_schedule_segments_id_plan"),
        ForeignKeyConstraint(
            ["parent_id", "plan_id"],
            ["schedule_segments.id", "schedule_segments.plan_id"],
            name="fk_schedule_segments_parent_plan",
        ),
        ForeignKeyConstraint(
            ["place_id"],
            ["world_places.id"],
            name="fk_schedule_segments_place",
        ),
        # 长程扩展（§6）：为某条意向准备的段。单列 FK 足够——意向属于 actor，
        # 服务层再校验"段与意向同 actor"，没有复合键可借。
        ForeignKeyConstraint(
            ["intention_id"],
            ["schedule_intentions.id"],
            name="fk_schedule_segments_intention",
        ),
        UniqueConstraint(
            "plan_id",
            "revision_created",
            "layer",
            "start_at",
            "parent_key",
            "anchor_source_key",
            name="uq_schedule_segments_rev",
        ),
        CheckConstraint(
            "anchor_kind = 'commitment' OR anchor_source_key = ''",
            name="ck_schedule_segments_source_key",
        ),
        Index("ix_schedule_segments_actor_window", "actor_id", "start_at", "end_at"),
        Index("ix_schedule_segments_plan_rev", "plan_id", "revision_created"),
        Index("ix_schedule_segments_intention_status", "intention_id", "status"),
        CheckConstraint("end_at > start_at", name="ck_schedule_segments_order"),
        # 根段 ``parent_id IS NULL`` 且 ``parent_key = ''``；子段两者都非空。
        # **不能**写成 ``length(parent_key) > 0``：那会把根段（空串是唯一键的
        # 防 NULL 手段）全部拒收，而空串正是设计 §6 规定的根段取值。
        CheckConstraint(
            "(parent_id IS NULL AND parent_key = '')"
            " OR (parent_id IS NOT NULL AND length(parent_key) > 0)",
            name="ck_schedule_segments_parent_key",
        ),
        _in_check("layer", SEGMENT_LAYERS, name="ck_schedule_segments_layer"),
        _in_check("status", SEGMENT_STATUSES, name="ck_schedule_segments_status"),
        _in_check(
            "anchor_kind", SEGMENT_ANCHOR_KINDS, name="ck_schedule_segments_anchor"
        ),
        _in_check("source", SEGMENT_SOURCES, name="ck_schedule_segments_source"),
        CheckConstraint(
            "commitment_level IN ('tentative', 'confirmed')",
            name="ck_schedule_segments_commitment",
        ),
        # `intention_id` 与 `preparation_for_day` 同空或同非空：只有"为某目标日
        # 准备的段"才引用意向，普通段不能只挂一半的关联。
        CheckConstraint(
            "(intention_id IS NULL) = (preparation_for_day IS NULL)",
            name="ck_schedule_segments_preparation_pair",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    plan_id: Mapped[str] = mapped_column(String(64), index=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    parent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 根段为 ''（见类注释：NULL 会绕过唯一约束）
    parent_key: Mapped[str] = mapped_column(String(64), default="", server_default="")
    # Independent appointments can coincide. Keep their audiences and durations separate.
    anchor_source_key: Mapped[str] = mapped_column(String(160), default="", server_default="")
    detail: Mapped[str | None] = mapped_column(String(120), nullable=True)
    attention: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    # block / hour / minute
    layer: Mapped[str] = mapped_column(String(8), default="block")
    # 活动类别（meal/work/leisure/...）。受服务层白名单约束。
    kind: Mapped[str] = mapped_column(String(32))
    title: Mapped[str] = mapped_column(String(120))
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    place_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    commitment_level: Mapped[str] = mapped_column(
        String(16), default="tentative", server_default="tentative"
    )
    # current / superseded / cancelled。**不物理删除**：旧段要能被审计/解释。
    status: Mapped[str] = mapped_column(
        String(16), default="current", index=True, server_default="current"
    )
    # 只有叶段可以启动活动
    is_leaf: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    # '' 表示可变段；sleep/commitment 是**不可移动锚点**
    anchor_kind: Mapped[str] = mapped_column(String(16), default="", server_default="")
    # model / rule / baseline / user
    source: Mapped[str] = mapped_column(String(16), default="model", server_default="model")
    # 这个段属于哪一版（与 day_plans.revision 对齐）
    revision_created: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 在哪一版被结束（superseded 时填）；NULL = 仍是当前版本
    revision_ended: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_event_ids: Mapped[list] = mapped_column(JSON, default=list)
    # 长程扩展（§6）：这条段是为哪条意向/哪个目标日做准备。旧段保持 NULL，
    # **不猜来源**；两列由 CHECK 保证同空或同非空。
    intention_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    preparation_for_day: Mapped[date | None] = mapped_column(Date, nullable=True)
    # 受众范围。新建准备段时由服务层取来源里**最严**的那个（见
    # `domains/agenda/intents.strictest_visibility`）；旧段为 NULL（未知，不猜）。
    visibility: Mapped[str | None] = mapped_column(String(32), nullable=True)


class ScheduleChangeRequestRow(Base, TimestampMixin):
    """一次"临时提议 → 局部重排"的决定记录（阶段 3 才会写）。

    阶段 1 建表是为了让重排链路有地方落审计，**不提前实现决定逻辑**。
    不存聊天原文：只存 turn/window/计划 id 与决定和原因码。
    """

    __tablename__ = "schedule_change_requests"
    __table_args__ = (
        UniqueConstraint(
            "actor_id", "source_turn_id", name="uq_schedule_change_actor_turn"
        ),
        Index(
            "ix_schedule_change_actor_created", "actor_id", "created_at"
        ),
        _in_check(
            "decision", ("accept", "decline", "defer"), name="ck_schedule_change_decision"
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    source_turn_id: Mapped[str] = mapped_column(String(64))
    window_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    plan_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("day_plans.id", name="fk_schedule_change_plan"),
        nullable=True,
    )
    base_revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    decision: Mapped[str] = mapped_column(String(16))
    reason_code: Mapped[str | None] = mapped_column(String(48), nullable=True)
    range_start_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    range_end_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    committed_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)


class BehaviorModelCallRow(Base):
    """行为模型调用的预留、租约与用量记录。

    多个工作进程通过 (actor_id, kind, idempotency_key, attempt) 协调同一次调用。
    租约到期后重试使用新的 attempt，旧记录保留。是否检查日配额由调用方指定。
    """

    __tablename__ = "behavior_model_calls"
    __table_args__ = (
        UniqueConstraint(
            "actor_id",
            "kind",
            "idempotency_key",
            "attempt",
            name="uq_behavior_model_calls_attempt",
        ),
        Index(
            "ix_behavior_model_calls_day",
            "actor_id",
            "plan_day",
            "kind",
            "state",
        ),
        Index(
            "ix_behavior_model_calls_window",
            "actor_id",
            "window_id",
            "created_at",
        ),
        _in_check("state", BEHAVIOR_CALL_STATES, name="ck_behavior_model_calls_state"),
        CheckConstraint(
            "reserved_input_tokens >= 0 AND reserved_output_tokens >= 0 "
            "AND (actual_tokens IS NULL OR actual_tokens >= 0)",
            name="ck_behavior_model_calls_tokens",
        ),
        CheckConstraint("attempt >= 1", name="ck_behavior_model_calls_attempt"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    plan_day: Mapped[date] = mapped_column(Date)
    # outline / refine / replan / dream
    kind: Mapped[str] = mapped_column(String(16))
    # 聊天窗口（replan 用）。空串代替 NULL：唯一键/索引里 NULL 互不相等。
    window_id: Mapped[str] = mapped_column(String(64), default="", server_default="")
    idempotency_key: Mapped[str] = mapped_column(String(160))
    attempt: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    state: Mapped[str] = mapped_column(String(16), default="reserved", server_default="reserved")
    reserved_input_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    reserved_output_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    actual_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    provider_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(48), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class DreamReportRow(Base, TimestampMixin):
    """一晚的梦（模拟叙事）。**结构上与事实隔离**。

    不写 `activities` / `self_experiences` / 事实抽取 outbox：梦是虚构叙事，
    检索者漏一次过滤就会把"梦到"说成"做过"。固定 origin/visibility 由 CHECK
    兜底，应用代码写错也进不了事实链。
    """

    __tablename__ = "dream_reports"
    __table_args__ = (
        UniqueConstraint("actor_id", "sleep_date", name="uq_dream_reports_actor_date"),
        _in_check("status", DREAM_STATUSES, name="ck_dream_reports_status"),
        CheckConstraint("origin = 'simulated'", name="ck_dream_reports_origin"),
        CheckConstraint(
            "visibility = 'actor_private'", name="ck_dream_reports_visibility"
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    # 醒来所在本地日期（跨日作息以实际预计醒点定义）
    sleep_date: Mapped[date] = mapped_column(Date)
    # ready / failed / missed / no_dream
    status: Mapped[str] = mapped_column(String(16), default="no_dream", server_default="no_dream")
    title: Mapped[str | None] = mapped_column(String(120), nullable=True)
    narrative: Mapped[str | None] = mapped_column(Text, nullable=True)
    mood: Mapped[str | None] = mapped_column(String(32), nullable=True)
    cue_ids: Mapped[list] = mapped_column(JSON, default=list)
    transform_ids: Mapped[list] = mapped_column(JSON, default=list)
    origin: Mapped[str] = mapped_column(String(16), default="simulated", server_default="simulated")
    visibility: Mapped[str] = mapped_column(
        String(24), default="actor_private", server_default="actor_private"
    )
    plan_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("day_plans.id", name="fk_dream_reports_plan"),
        nullable=True,
    )


class SleepSettlementRow(Base, TimestampMixin):
    """跨夜情绪/状态结算（阶段 4 才会写）。

    唯一键 `(actor_id, sleep_date)` 让"醒来结算"天然幂等；与梦是否成功**无关**
    ——梦失败也要结算（否则一次模型故障会连带把情绪冻住）。
    """

    __tablename__ = "sleep_settlements"

    actor_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    sleep_date: Mapped[date] = mapped_column(Date, primary_key=True)
    bed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    wake_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 睡前/醒后的 global 情绪快照（只存粗粒度标签与强度，不存原文）
    global_affect_before: Mapped[dict] = mapped_column(JSON, default=dict)
    global_affect_after: Mapped[dict] = mapped_column(JSON, default=dict)
    source_routine_revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class AffectSignalRow(Base):
    """日内情绪峰值信号（带 scope 与来源事件），供梦与结算取峰值。

    现有 `affect_states` 只存**当前**衰减值，回看不到"日内峰值"；
    所以单独留一张只追加的信号表。`window` 作用域的信号**不得跨受众注入**：
    表里有 window_id，读侧必须按受众过滤。
    """

    __tablename__ = "affect_signals"
    __table_args__ = (
        UniqueConstraint(
            "actor_id",
            "source_event_id",
            "scope",
            "window_id",
            "emotion",
            name="uq_affect_signals_event",
        ),
        Index("ix_affect_signals_actor_time", "actor_id", "occurred_at"),
        CheckConstraint("intensity >= 0", name="ck_affect_signals_intensity"),
        CheckConstraint(
            "valence IS NULL OR valence BETWEEN -1 AND 1",
            name="ck_affect_signals_valence",
        ),
        CheckConstraint(
            "arousal IS NULL OR arousal BETWEEN -1 AND 1",
            name="ck_affect_signals_arousal",
        ),
        CheckConstraint("scope IN ('global', 'window')", name="ck_affect_signals_scope"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), index=True)
    source_event_id: Mapped[str] = mapped_column(String(64))
    # global（可跨窗口的粗粒度趋势）/ window（只属于某窗口）
    scope: Mapped[str] = mapped_column(String(16), default="global", server_default="global")
    # global 存空串而不是 NULL（同 affect_states）
    window_id: Mapped[str] = mapped_column(String(64), default="", server_default="")
    emotion: Mapped[str] = mapped_column(String(32))
    intensity: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    valence: Mapped[float | None] = mapped_column(Float, nullable=True)
    arousal: Mapped[float | None] = mapped_column(Float, nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


__all__ = [
    "ActivityRow",
    "ActorAccount",
    "AwarenessItemRow",
    "ActorEvent",
    "ActorState",
    "AuthSession",
    "AffectState",
    "CommitmentRow",
    "ConfigRevision",
    "LegacyGroupLimitSource",
    "ConsentRule",
    "AttentionCursorRow",
    "AttentionPollLogRow",
    "TogetherParticipantRow",
    "TogetherSessionRow",
    "IntentRow",
    "InteractionLoadRow",
    "MediaEvidenceRow",
    "DeviceRow",
    "GoalRow",
    "KnowledgeItem",
    "MemoryEpisode",
    "MemoryGraphEventRow",
    "MemoryGraphEventSourceRow",
    "MemoryGraphThemeRow",
    "MemoryGraphThemeMemberRow",
    "MemoryRetrievalLog",
    "MemoryRow",
    "ProactiveOpportunity",
    "PromptSnapshot",
    "RelationshipEvent",
    "RelationshipState",
    "CoreMemoryRow",
    "EntityRow",
    "OpsAlertState",
    "ActorRoutineRow",
    "AgendaPlanRow",
    "ActorRoutineRow",
    "AgendaPlanRow",
    "PresenceState",
    "SceneCommitRow",
    "SelfExperienceRow",
    "MemoryEmbeddingRow",
    "MemoryEntityRow",
    "SessionPolicyRow",
    "SpeakLeaseRow",
    "TurnControlRow",
    "UserPreferenceRow",
    "AffectSignalRow",
    "BehaviorModelCallRow",
    "DayPlanRow",
    "DreamReportRow",
    "ScheduleChangeRequestRow",
    "ScheduleIntentionRow",
    "ScheduleCalendarChangeRow",
    "ScheduleRecurrenceExceptionRow",
    "ScheduleRecurrenceRuleRow",
    "ScheduleSegmentRow",
    "SleepSettlementRow",
    "SpeechSegment",
    "WorldPlace",
    "DeliveryReceiptRow",
    "HandoffCapsuleRow",
    "IdempotencyKey",
    "Message",
    "Operation",
    "OutboxEvent",
    "Persona",
    "ProviderCredential",
    "ProviderTokenUsage",
    "Subject",
    "Turn",
    "User",
    "MediaReadJob",
    "Window",
    "WindowContext",
    "ExternalPluginRow",
    "ExternalPluginStateRow",
    "utcnow",
]

# 避免未使用告警（保留类型导入供后续批次）
_ = (Float,)


class MediaSlotRow(Base):
    """媒体注意力唯一槽位：全系统同时只允许**一个**耗时媒体动作。

    设计见 `docs/MEDIA-EXCLUSIVE-SLOT.md` §3。要点：

    - **单行表**（`resource_key='media.attention'` 是主键），预置一行，永不新增
      第二行。看视频、将来的刷流/看直播都争这一行——`kind` 只说明持有者做什么，
      不划分并发额度。
    - 为什么不是进程内锁/事务级 advisory lock：Web 请求、多个 worker、专用媒体
      worker 可能在不同进程（见设计 §2 第 7–10 条）。会话级 advisory lock 绑
      物理连接，连接池复用会串味。
    - `holder_id` 为 NULL 表示空槽；`generation` 每次占用 +1，用来让**旧持有者
      的晚到写入**失败（栅栏）。没有代次，一个卡了 4 分钟的旧执行者会在租约被
      别人接手后照样把结果写进库。
    - 时间一律用**数据库时间**（`clock_timestamp()`），不用本机时钟：多机部署
      的时钟偏差会让"谁还没过期"判断错乱。
    """

    __tablename__ = "media_slots"
    __table_args__ = (
        CheckConstraint("phase IN ('held', 'active')", name="ck_media_slots_phase"),
    )

    resource_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    holder_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # held：已拿到执行权；active：执行者已就绪、耗时动作真的开始了。
    # 只有 active 才能对外说"她正在看东西"——held 只能说"正在处理媒体请求"。
    phase: Mapped[str] = mapped_column(String(16), default="held", server_default="held")
    kind: Mapped[str] = mapped_column(String(24), default="", server_default="")
    actor_id: Mapped[str] = mapped_column(String(64), default="", server_default="")
    window_id: Mapped[str] = mapped_column(String(64), default="", server_default="")
    subject_id: Mapped[str] = mapped_column(String(64), default="", server_default="")
    call_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    activity_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    lease_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    generation: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")


class MemoryConsolidationRow(Base):
    """睡眠期记忆整理的记录：一晚一行。

    设计见 `docs/SLEEP-MEMORY-CONSOLIDATION.md`。这张表不存记忆内容，
    只记"这一晚做了什么"——整理会归档记忆，用户有权知道发生过什么。

    `state='skipped'` 不是失败：最常见的情况是"到了预计入睡时间，但这晚
    没有可整理的东西"。把它记成 ok 会让"整理了几条"这个数字失去意义。

    `sleep_date` 唯一：同时起两个作业整理同一晚，会把同一批记忆并两遍，
    而且两条摘要会互相覆盖来源链。
    """

    __tablename__ = "memory_consolidations"
    __table_args__ = (
        CheckConstraint("state IN ('ok', 'skipped', 'failed')", name="ck_memory_consolidations_state"),
        UniqueConstraint(
            "actor_id", "subject_id", "sleep_date",
            name="uq_memory_consolidations_night",
        ),
        Index("ix_memory_consolidations_actor_day", "actor_id", "sleep_date"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    subject_id: Mapped[str] = mapped_column(String(64))
    sleep_date: Mapped[date] = mapped_column(Date)
    #: ok = 真的做了事；skipped = 判断过但没有可整理的；failed = 出错
    state: Mapped[str] = mapped_column(String(16), default="skipped")
    #: 为什么是这个状态（人话，给记忆页展示）
    reason: Mapped[str] = mapped_column(String(200), default="", server_default="")
    groups_merged: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    rows_archived: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    review_memory_ids: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    review_bedtime: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class OneBotEffectAttempt(Base):
    """Durable send boundary, independent of the caller's still uncommitted operation."""

    __tablename__ = "onebot_effect_attempts"
    __table_args__ = (
        CheckConstraint(
            "state IN ('dispatching','confirmed','unknown','refused','not_written')",
            name="ck_onebot_effect_state",
        ),
        Index("ix_onebot_effect_state_updated", "state", "updated_at"),
    )
    effect_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    group_route: Mapped[str | None] = mapped_column(String(64), index=True)
    binding: Mapped[str] = mapped_column(String(64))
    operation_id: Mapped[str] = mapped_column(String(64), index=True)
    generation: Mapped[int] = mapped_column(Integer)
    claim: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16))
    evidence: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class DeferredReply(Base):
    """她主动选择"过一会儿再回"（`deferred_replies`，迁移 0063）。

    用户裁决（2026-11-10）：「做，但是只在她主动选择时才延后，且延后多久让她
    自由发挥，上限 5 分钟」。设计见 `docs/MEDIA-WILLINGNESS-DESIGN.md` §4 与
    `src/ling/domains/deferred/`。

    ## 为什么是持久表而不是进程里的 sleep

    三件事都要求它落库：进程重启后"她答应了 45 秒后回"不能凭空消失；两个
    worker 同时到点只能有一个真去生成；期间来了新输入，旧的那句"等会儿"必须
    能被**确定地**撤销资格。

    ## 为什么不是 `operations` 或 `media_read_jobs` 加个 type

    那两张表的状态词表分别围绕"发没发出去"与"读没读到、能不能再花钱"，而这里
    围绕"她答应的那句话还算不算数"。三条状态机的合法转移完全不同，挤进一张表
    只能有一个活下来。

    ## 时长为什么存三个数

    `requested_delay_ms` 是她真正要求的（可能是 999000），`applied_delay_ms` 是
    代码实际用的（≤300000），`clamped` 说明两者不等。只存钳后值等于把"系统上限"
    说成"她选择等这么久"——那与"把槽位忙包装成人格选择"是同一条底线上的伪造。
    界面要能说"她本来想等更久"。
    """

    __tablename__ = "deferred_replies"
    __table_args__ = (
        UniqueConstraint("intent_id", name="uq_deferred_replies_intent_id"),
        CheckConstraint(
            "state IN ('pending', 'claimed', 'delivered', 'cancelled', 'failed', 'uncertain')",
            name="ck_deferred_replies_state",
        ),
        CheckConstraint(
            "applied_delay_ms >= 0 AND applied_delay_ms <= 300000",
            name="ck_deferred_replies_delay_cap",
        ),
        CheckConstraint("hard_deadline_at > chosen_due_at", name="ck_deferred_replies_deadline_order"),
        # 同一轮最多一条延后记录。这是"重复扫描只产生一个轮次"的**库级**保证，
        # 不靠进程内去重（多副本时那种去重等于没有）。
        Index("uq_deferred_replies_source_turn", "source_turn_id", unique=True),
        # 认领扫描的唯一查询形状：到期 + 未终结。
        Index("ix_deferred_replies_state_due", "state", "chosen_due_at"),
        Index("ix_deferred_replies_state_hard_deadline", "state", "hard_deadline_at"),
        Index("ix_deferred_replies_lease", "lease_owner", "lease_until"),
        Index("ix_deferred_replies_window_state", "window_id", "state"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    window_id: Mapped[str] = mapped_column(String(64))
    subject_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # --- 因果 ---
    intent_id: Mapped[str | None] = mapped_column(String(64))
    source_turn_id: Mapped[str] = mapped_column(String(64))
    source_message_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    delivery_target: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    #: 被延后那条用户消息的 `messages.sequence`。抢占判据是
    #: "这个窗口里出现了比它更大的 user 消息序号"，见 `service.input_preempted`。
    #:
    #: 为什么是**派生**栅栏而不是"取消代次"计数器：新输入入口分散在 web 路由、
    #: 入站桥、注意力轮询三处，任何"顺手 +1"的钩子都必然漏一处，而漏掉的表现是
    #: "她插进新话题补了一句"——极难复现。派生没有写入点，也就没有漏写的可能。
    input_sequence: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")

    # --- 时长（三个数，见类注释）---
    requested_delay_ms: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    applied_delay_ms: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    clamped: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    # --- 截止 ---
    #: 到点被 worker 认领。
    chosen_due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    #: 到点之后允许生成多久；到这一刻还没有可交付正文就发兜底短句。
    #: 没有它，"她选了 300 秒"会变成无上界的等待。
    hard_deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    # --- 状态机 ---
    state: Mapped[str] = mapped_column(String(24), default="pending", server_default="pending")
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: 这次交付用的是兜底短句（"刚才想晚点回你，但没能及时整理好"）。
    #: 单独一列是因为"她回了"与"她回的是那句兜底"必须能分开——把兜底记成正常
    #: 交付，就等于声称她当时真的想清楚了。
    fallback_used: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    # --- 交付结果 ---
    delivered_turn_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    delivered_message_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # --- 认领栅栏（与 media_read_jobs 同一套写法）---
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    claim_generation: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    #: 模型**可能已经调用**的时间。`claimed -> pending` 的重排只允许它为空时：
    #: 非空意味着可能已经收了费、用户也可能已经看到内容，自动重跑会二次收费。
    model_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    claimed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

# Durable transcription tasks share the application's metadata.
from ling.infra import asr_jobs as _asr_jobs  # noqa: E402,F401


class ExternalPluginRow(Base):
    """管理员登记的外部插件。端点是配置，不把插件代码加载进宿主进程。"""

    __tablename__ = "external_plugins"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    endpoint: Mapped[str] = mapped_column(String(512), nullable=False)
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    api_version: Mapped[str] = mapped_column(String(32), nullable=False)
    min_host_version: Mapped[str] = mapped_column(String(32), nullable=False)
    max_host_version: Mapped[str] = mapped_column(String(32), nullable=False)
    capabilities: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    events: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    tools: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    commands: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    granted_capabilities: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa.false())
    status: Mapped[str] = mapped_column(String(24), default="registered", server_default="registered")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class ExternalPluginStateRow(Base):
    """插件自己的持久状态；namespace 按 plugin_id 隔离，不含宿主密钥。"""

    __tablename__ = "external_plugin_state"

    plugin_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class InboundDiagnostic(Base):
    """Bounded, content-free operator projection. IDs are internal or scoped digests."""

    __tablename__ = "inbound_diagnostics"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    message_id: Mapped[str | None] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"), unique=True)
    channel: Mapped[str] = mapped_column(String(24))
    is_group: Mapped[bool | None] = mapped_column(Boolean)
    ticket_id: Mapped[str | None] = mapped_column(String(64))
    defer_id: Mapped[str | None] = mapped_column(String(64))
    pending_id: Mapped[str | None] = mapped_column(String(64))
    asr_id: Mapped[str | None] = mapped_column(String(64))
    phases: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class GroupTransfer(Base):
    """A confirmed change of a single group's receiving responsibility and its cutoff."""

    __tablename__ = "group_transfers"
    __table_args__ = (Index("ix_group_transfer_time", "group_id", "at"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    group_id: Mapped[str] = mapped_column(ForeignKey("group_identities.id", ondelete="RESTRICT"))
    user_id: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(24))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[dict] = mapped_column(JSONB)


class OneBotConnection(Base):
    """One physical WS lifetime. Connection identifiers are never account proofs."""

    __tablename__ = "onebot_connections"
    __table_args__ = (Index("ix_onebot_connection_time", "actor_id", "instance_id", "opened_at"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    instance_id: Mapped[str] = mapped_column(String(16))
    receiver: Mapped[str | None] = mapped_column(String(32))
    generation: Mapped[int] = mapped_column(Integer)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str | None] = mapped_column(String(40))
    unprocessed: Mapped[int] = mapped_column(Integer, default=0)


class OneBotRecoveryReceiver(Base):
    """Current owner-confirmed receiver for an opted-in actor/instance."""

    __tablename__ = "onebot_recovery_receivers"
    actor_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    instance_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    owner_subject_id: Mapped[str] = mapped_column(ForeignKey("subjects.id", ondelete="RESTRICT"))
    account_digest: Mapped[str] = mapped_column(String(64))
    epoch: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    # NULL preserves pre-upgrade admission. Binding and policy generations are independent.
    intake_enabled: Mapped[bool | None] = mapped_column(Boolean)
    intake_live: Mapped[bool | None] = mapped_column(Boolean)
    intake_revision: Mapped[int] = mapped_column(BigInteger, server_default="0", default=0)
    intake_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paused_count: Mapped[int] = mapped_column(BigInteger, server_default="0", default=0)
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OneBotIntakeNode(Base):
    """Recent observations of a configuration version, never platform identities."""

    __tablename__ = "onebot_intake_nodes"
    actor_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    node_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    role: Mapped[str] = mapped_column(String(8))
    observed: Mapped[dict] = mapped_column(JSONB)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class OneBotRecoveryRoute(Base):
    """An isolated receive-only window, never inferred from a historic title."""

    __tablename__ = "onebot_recovery_routes"
    __table_args__ = (
        ForeignKeyConstraint(
            ["actor_id", "instance_id"],
            ["onebot_recovery_receivers.actor_id", "onebot_recovery_receivers.instance_id"],
            ondelete="RESTRICT",
        ),
        UniqueConstraint("actor_id", "instance_id", "epoch", "group_id",
                         name="uq_onebot_recovery_route"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    instance_id: Mapped[str] = mapped_column(String(16))
    epoch: Mapped[int] = mapped_column(BigInteger)
    group_id: Mapped[str] = mapped_column(String(32))
    window_id: Mapped[str | None] = mapped_column(
        ForeignKey("windows.id", ondelete="SET NULL"), unique=True
    )


class OneBotRecoveryInput(Base):
    """Committed receipt with short-lived encrypted input and durable tombstone."""

    __tablename__ = "onebot_recovery_inputs"
    __table_args__ = (
        UniqueConstraint("route_id", "platform_id", name="uq_onebot_recovery_platform"),
        Index("ix_onebot_recovery_pending", "route_id", "ordinal",
              postgresql_where=text("status = 'saved'")),
    )
    ordinal: Mapped[int] = mapped_column(BigInteger, sa.Identity(), primary_key=True)
    id: Mapped[str] = mapped_column(String(64), unique=True)
    route_id: Mapped[str] = mapped_column(
        ForeignKey("onebot_recovery_routes.id", ondelete="RESTRICT")
    )
    # NULL on pre-label receipts. Never infer these from the current receiver.
    source_labels: Mapped[dict[str, str | None] | None] = mapped_column(JSON(none_as_null=True))
    # PostgreSQL permits multiple NULLs so unkeyed messages are honestly independent.
    platform_id: Mapped[str | None] = mapped_column(String(128))
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(24))
    ciphertext: Mapped[str | None] = mapped_column(Text)
    message_id: Mapped[str | None] = mapped_column(
        ForeignKey("messages.id", ondelete="SET NULL"), unique=True
    )
    mentions_actor: Mapped[bool | None] = mapped_column(Boolean)
    reason: Mapped[str | None] = mapped_column(String(40))


class ConsoleEvent(Base):
    __tablename__ = "console_events"
    # Each retention scan walks just its own descending cursor range.
    __table_args__ = (
        Index("ix_console_retention_group", "cursor",
              postgresql_where=sa.text("diag_group IS NOT NULL")),
        Index("ix_console_retention_operation", "cursor",
              postgresql_where=sa.text("diag_group IS NULL AND diag_operation IS NOT NULL")),
        Index("ix_console_retention_service", "cursor",
              postgresql_where=sa.text("diag_group IS NULL AND diag_operation IS NULL")),
    )
    diag_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    diag_operation: Mapped[str | None] = mapped_column(String(64), index=True)
    diag_group: Mapped[str | None] = mapped_column(String(32), index=True)
    owner_only: Mapped[bool] = mapped_column(Boolean, server_default=sa.false())

    cursor: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    levelno: Mapped[int] = mapped_column(Integer)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)


class ConsoleMaintenance(Base):
    __tablename__ = "console_maintenance"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner: Mapped[str] = mapped_column(String(64))
    target: Mapped[str] = mapped_column(String(64))
    snapshot: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    status: Mapped[str] = mapped_column(String(16))
    detail: Mapped[str] = mapped_column(Text)


class ModelCallEvidence(Base):
    """A bounded snapshot of routing and transport facts without dialogue or model output."""

    __tablename__ = "model_call_evidence"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))
    reference: Mapped[str] = mapped_column(String(128), index=True)
    attempt: Mapped[int | None] = mapped_column(Integer)
    sources: Mapped[list[str]] = mapped_column(ARRAY(String(64)))
    data: Mapped[dict] = mapped_column(JSON)
    delivery: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class WorkRow(Base, TimestampMixin):
    """One ongoing responsibility. Real activities are linked by work events."""

    __tablename__ = "works"
    __table_args__ = (
        UniqueConstraint("actor_id", "request_key", name="uq_work_request"),
        Index("ix_work_due", "actor_id", "state", "wake_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    subject_id: Mapped[str | None] = mapped_column(String(64), index=True)
    window_id: Mapped[str | None] = mapped_column(String(64))
    request_key: Mapped[str] = mapped_column(String(64))
    fingerprint: Mapped[str] = mapped_column(String(64))
    source: Mapped[dict] = mapped_column(JSONB)
    objective: Mapped[str] = mapped_column(Text)
    requirements: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(default=1)
    epoch: Mapped[int] = mapped_column(default=1)
    cursor: Mapped[int] = mapped_column(default=0)
    state: Mapped[str] = mapped_column(String(32), default="ready")
    wake_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    budget: Mapped[int] = mapped_column()
    spent: Mapped[int] = mapped_column(default=0)
    delivery: Mapped[dict] = mapped_column(JSONB, default=dict)
    progress: Mapped[dict] = mapped_column(JSONB, default=dict)


class WorkEvent(Base):
    __tablename__ = "work_events"
    __table_args__ = (UniqueConstraint("work_id", "command", name="uq_work_command"),)

    work_id: Mapped[str] = mapped_column(ForeignKey("works.id", ondelete="CASCADE"), primary_key=True)
    seq: Mapped[int] = mapped_column(primary_key=True)
    revision: Mapped[int] = mapped_column()
    kind: Mapped[str] = mapped_column(String(40))
    command: Mapped[str | None] = mapped_column(String(64))
    activity_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    data: Mapped[dict] = mapped_column(JSONB)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WorkAttempt(Base):
    """Each reservation owns a unique dispatch key, even on worker restart."""

    __tablename__ = "work_attempts"
    __table_args__ = (Index("ix_work_attempt_state", "work_id", "state"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    work_id: Mapped[str] = mapped_column(ForeignKey("works.id", ondelete="CASCADE"))
    revision: Mapped[int] = mapped_column()
    epoch: Mapped[int] = mapped_column()
    runner: Mapped[str] = mapped_column(String(32))
    state: Mapped[str] = mapped_column(String(32))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    package: Mapped[dict] = mapped_column(JSONB, default=dict)
    receipt: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WorkPolicy(Base):
    __tablename__ = "work_policies"

    actor_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[int] = mapped_column()
    options: Mapped[dict] = mapped_column(JSONB)


class WorkRunnerProbe(Base):
    __tablename__ = "work_runner_probes"

    actor_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    probe_id: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column()
    request_key: Mapped[str] = mapped_column(String(64))
    binding: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(32))
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict] = mapped_column(JSONB)


class AgendaObservationItemRow(Base, TimestampMixin):
    """One explicitly offered, actor-owned fact; never a copy of domain state."""

    __tablename__ = "agenda_observation_items"
    __table_args__ = (
        CheckConstraint(
            "valid_until IS NULL OR valid_from IS NULL OR valid_until > valid_from",
            name="ck_agenda_observation_item_interval",
        ),
        CheckConstraint("revision > 0", name="ck_agenda_observation_item_revision"),
        Index("ix_agenda_observation_item_visible", "actor_id", "enabled", "updated_at"),
    )

    actor_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    content: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=sa.true())
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AgendaObservationControlRow(Base):
    """Independent owner controls for optional decisions, not confirmed duties."""

    __tablename__ = "agenda_observation_controls"

    actor_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    contact_paused: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=sa.false(), nullable=False,
    )
    autonomous_paused: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=sa.false(), nullable=False,
    )
    autonomous_epoch: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)


class AgendaObservationCheckpointRow(Base):
    """Private version cursor for one actor's local planning day."""

    __tablename__ = "agenda_observation_checkpoints"

    actor_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    plan_day: Mapped[date] = mapped_column(Date, primary_key=True)
    stamp: Mapped[str | None] = mapped_column(String(64), nullable=True)
    generation: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    pending_stamp: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AgendaOriginalExpressionRow(Base):
    """Owner-authorized original expression, never material copied from an observation or chat."""

    __tablename__ = "agenda_original_expressions"
    __table_args__ = (
        CheckConstraint("expires_at > starts_at", name="ck_agenda_original_expression_interval"),
        Index("ix_agenda_original_expression_route", "actor_id", "window_id", "expires_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    subject_id: Mapped[str] = mapped_column(String(64), nullable=False)
    window_id: Mapped[str] = mapped_column(
        ForeignKey("windows.id", ondelete="CASCADE"), nullable=False,
    )
    approved_text: Mapped[str] = mapped_column(Text, nullable=False)
    origin_key: Mapped[str] = mapped_column(String(64), nullable=False)
    content_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    consent_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    target_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class UniversalEndpoint(Base):
    """One addressable device, independent of platform credential revisions."""

    __tablename__ = "universal_endpoints"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(80))
    transport: Mapped[str] = mapped_column(String(24))
    url: Mapped[str] = mapped_column(String(1024))
    device: Mapped[str] = mapped_column(String(96))
    token: Mapped[str] = mapped_column(Text)
    ips: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    version: Mapped[int] = mapped_column(Integer, default=1)
    generation: Mapped[int] = mapped_column(Integer, default=0)
    lease: Mapped[str] = mapped_column(String(64), default="")
    until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ready: Mapped[bool] = mapped_column(Boolean, default=False)
    catalog: Mapped[dict] = mapped_column(JSON, default=dict)


class UniversalRule(Base):
    __tablename__ = "universal_rules"
    __table_args__ = (
        UniqueConstraint("endpoint", "source", "capability", name="uq_universal_grant"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    endpoint: Mapped[str] = mapped_column(ForeignKey("universal_endpoints.id"))
    source: Mapped[str] = mapped_column(String(96), index=True)
    capability: Mapped[str] = mapped_column(String(96))
    binding: Mapped[str] = mapped_column(String(64))
    policy: Mapped[str] = mapped_column(String(20))
    mode: Mapped[str] = mapped_column(String(16))
    version: Mapped[int] = mapped_column(Integer, default=1)


class UniversalCall(Base, TimestampMixin):
    """Durable outbox shared by worker, API transport owners and polling devices."""

    __tablename__ = "universal_calls"
    __table_args__ = (Index("ix_universal_pending", "endpoint", "state", "created_at"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    endpoint: Mapped[str] = mapped_column(ForeignKey("universal_endpoints.id"))
    rule: Mapped[str] = mapped_column(ForeignKey("universal_rules.id"))
    source: Mapped[str] = mapped_column(String(96), index=True)
    turn_id: Mapped[str] = mapped_column(String(96))
    state: Mapped[str] = mapped_column(String(24))
    context: Mapped[dict] = mapped_column(JSON)
    sealed: Mapped[str] = mapped_column(Text)
    expires: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    generation: Mapped[int] = mapped_column(Integer)
    sequence: Mapped[int] = mapped_column(Integer, default=0)
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)
