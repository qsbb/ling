"""跨端交接（HandoffCapsule）的应用层：生成、读取、撤销。

设计文档 §5 的硬规则：
- 默认只在**本人已绑定的私聊端**间自动读取。
- 默认有效 30 分钟，可由用户关闭或调整。
- 长期重要事实仍走证据化记忆，不靠胶囊。
- 两个端同时发言时不盲目合并轮次：按到达顺序仲裁并标注当前窗口。
"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.consent.service import ConsentService
from ling.domains.conversation.service import UNREAD_ATTENTION_STATES, ConversationService
from ling.domains.identity.service import IdentityService
from ling.domains.memory.evidence import bounded_excerpt
from ling.domains.memory.experience import active_message, shares_topic
from ling.domains.memory.purge import has_open_purge
from ling.domains.memory.recall_query import opens_new_topic, should_skip_automatic_recall
from ling.infra.models import HandoffCapsuleRow, Message, SessionPolicyRow, Window
from ling.settings.service import published_memory_policy

DEFAULT_TTL_MINUTES = 30
MAX_TTL_MINUTES = 240
# Automatic continuation carries a short topic. An explicit note or an
# approved group excerpt has its own user-selected scope.
_AUTO_TOPIC_CHARS = 180


@dataclass(frozen=True)
class HandoffView:
    capsule_id: str
    subject_id: str
    source_window_id: str
    recent_topic: str | None
    open_questions: list[str]
    short_quote: str | None
    expires_at: datetime
    remaining_seconds: int
    target_window_id: str | None = None
    authorization: str | None = None


def _authorization(
    row: HandoffCapsuleRow, source: Window, target: Window, access: SessionPolicyRow | None, revision: int,
    scope: str | None = None,
) -> str:
    """Bind one answer to what was allowed, without copying that text into message metadata."""
    def route(window: Window) -> tuple:
        return (
            window.id, window.actor_id, window.persona_id, window.subject_id, window.visibility,
            window.channel, window.connector_window_ref, window.trusted_instance_key,
            window.platform_identity, window.platform_account_ref,
        )

    facts = (
        row.id, row.subject_id, row.source_message_id, row.target_window_id, row.visibility,
        row.recent_topic, row.open_questions, row.short_quote, row.expires_at, row.delivery_until,
        row.consent_revision, row.publish_consent_revision, revision, route(source), route(target),
        (access.mode, access.revision) if access else None,
        *([scope] if scope else []),
    )
    # A 64-character capsule id and a full SHA-256 must fit the 128-character source id.
    digest = hashlib.sha256(json.dumps(facts, ensure_ascii=False, default=str).encode()).digest()
    fingerprint = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return f"handoff:{row.id}:{fingerprint}"


class HandoffService:
    def __init__(self, session: AsyncSession, *, actor_id: str = "actor_ling") -> None:
        self._session = session
        self._actor_id = actor_id
        self._conversation = ConversationService(session, actor_id=actor_id)
        self._consent = ConsentService(session)

    async def create(
        self,
        *,
        subject_id: str,
        source_window_id: str,
        recent_topic: str | None = None,
        open_questions: list[str] | None = None,
        short_quote: str | None = None,
        ttl_minutes: int = DEFAULT_TTL_MINUTES,
    ) -> HandoffView:
        """生成胶囊。

        必须先有 ``memory.cross_device`` 授权：没有授权就不生成，
        避免"偷偷准备好可以跨端读的东西"。
        """
        grant = await self._consent.get(subject_id, "memory.cross_device")
        if not grant.granted or (grant.valid_until is not None and grant.valid_until <= datetime.now(UTC)):
            raise PermissionError("未授权跨端交接（memory.cross_device），不能生成胶囊")
        ttl = max(1, min(ttl_minutes, MAX_TTL_MINUTES))
        row = await self._conversation.create_handoff_capsule(
            subject_id=subject_id,
            source_window_id=source_window_id,
            recent_topic=recent_topic,
            open_questions=open_questions,
            short_quote=short_quote,
            consent_revision=grant.revision,
            ttl_minutes=ttl,
        )
        return self._view(row)

    async def capture(
        self, *, subject_id: str, source_window: Window, message: Message,
        target_window: Window | None = None, public_text: str | None = None,
    ) -> bool:
        """Keep an eligible statement or a participant's explicitly approved excerpt."""
        if source_window.archived or source_window.contact_unavailable or source_window.actor_id != self._actor_id:
            return False
        if source_window.trusted_instance_key is None or source_window.channel not in {"onebot", "qqbot"}:
            return False
        if message.role != "user" or message.sender_subject_id != subject_id or message.window_id != source_window.id:
            return False
        if message.memory_hidden_at is not None or message.retracted_at is not None:
            return False
        if source_window.visibility not in {"group_scope", "subject_private"}:
            return False
        if source_window.visibility == "subject_private" and source_window.subject_id != subject_id:
            return False
        if await has_open_purge(self._session, subject_id=subject_id):
            return False
        now = datetime.now(UTC)
        grant = await self._consent.get(subject_id, "memory.cross_device")
        if not grant.granted or (grant.valid_until is not None and grant.valid_until <= now):
            return False
        if target_window is None and (await published_memory_policy(self._session)).records_on_request:
            return False
        access = await self._session.get(SessionPolicyRow, subject_id, populate_existing=True)
        if access and access.mode == "sealed":
            return False
        text = (public_text if target_window is not None else message.text) or ""
        if target_window is None and (should_skip_automatic_recall(text) or opens_new_topic(text)):
            return False
        publish_revision = None
        if target_window is not None:
            publish = await self._consent.get(subject_id, "public_publish")
            if (
                source_window.visibility != "subject_private" or target_window.visibility != "group_scope"
                or target_window.archived or target_window.contact_unavailable
                or not public_text or public_text not in message.text
                or target_window.actor_id != self._actor_id
                or source_window.trusted_instance_key != target_window.trusted_instance_key
                or not publish.granted or (publish.valid_until is not None and publish.valid_until <= now)
                or not await IdentityService(self._session).owns_private_window(source_window, subject_id)
            ):
                return False
            member = await self._session.scalar(select(Message.id).where(
                Message.window_id == target_window.id, Message.role == "user",
                Message.sender_subject_id == subject_id, active_message(),
            ).limit(1))
            if member is None:
                return False
            publish_revision = publish.revision
        await self._session.execute(insert(HandoffCapsuleRow).values(
            id=f"cap_{message.id}", subject_id=subject_id, source_window_id=source_window.id,
            source_message_id=message.id, target_window_id=target_window.id if target_window else None,
            recent_topic=text.strip() if target_window else bounded_excerpt(text.strip(), _AUTO_TOPIC_CHARS),
            open_questions=[], visibility="group_scope" if target_window else "subject_private",
            consent_revision=grant.revision, publish_consent_revision=publish_revision,
            created_at=message.created_at,
            expires_at=min(
                message.created_at + timedelta(minutes=DEFAULT_TTL_MINUTES),
                grant.valid_until or (now + timedelta(minutes=DEFAULT_TTL_MINUTES)),
            ),
        ).on_conflict_do_nothing(index_elements=[HandoffCapsuleRow.id]))
        return True

    async def read(
        self, *, subject_id: str, current_window_id: str, user_text: str | None = None,
        validate_window: bool = False, protected: bool = False,
    ) -> HandoffView | None:
        """Resolve one live handoff. A group excerpt can only be claimed once."""
        return await self._resolve(
            subject_id=subject_id, current_window_id=current_window_id, user_text=user_text,
            validate_window=validate_window, protected=protected, claimed_id=None,
        )

    async def authorized(self, ref: str, *, subject_id: str, current_window_id: str) -> bool:
        """Validate this response's inputs without claiming a second excerpt."""
        kind, _, value = ref.partition(":")
        capsule_id, sep, digest = value.partition(":")
        if kind != "handoff" or not capsule_id or not sep or not digest:
            return False
        view = await self._resolve(
            subject_id=subject_id, current_window_id=current_window_id, user_text=None,
            validate_window=True, protected=False, claimed_id=capsule_id,
        )
        return view is not None and view.authorization == ref

    async def _resolve(
        self, *, subject_id: str, current_window_id: str, user_text: str | None,
        validate_window: bool, protected: bool, claimed_id: str | None,
    ) -> HandoffView | None:
        now = datetime.now(UTC)
        grant = await self._consent.get(subject_id, "memory.cross_device")
        if (not grant.granted or (grant.valid_until is not None and grant.valid_until <= now)
                or await has_open_purge(self._session, subject_id=subject_id)):
            return None
        access = await self._session.get(SessionPolicyRow, subject_id, populate_existing=True)
        if access and access.mode == "sealed":
            return None
        target = await self._session.get(Window, current_window_id, populate_existing=True)
        from ling.domains.private_continuity import limits

        private = await limits(self._session, subject_id, current_window_id) if (
            not target or target.visibility == "subject_private"
        ) else None
        if validate_window and (
            target is None or target.archived or target.contact_unavailable or target.actor_id != self._actor_id
        ):
            return None
        stmt = select(HandoffCapsuleRow, Window).outerjoin(Window, Window.id == HandoffCapsuleRow.source_window_id).where(
            HandoffCapsuleRow.subject_id == subject_id, HandoffCapsuleRow.source_window_id != current_window_id,
            HandoffCapsuleRow.consent_revision.in_((0, 1) if grant.revision == 1 else (grant.revision,)),
        )
        if protected or (await published_memory_policy(self._session)).records_on_request:
            # A manually authored note or a deliberate one-off publication has its
            # own scope. Ordinary chat captured under the old policy has neither.
            stmt = stmt.where(or_(
                HandoffCapsuleRow.source_message_id.is_(None), HandoffCapsuleRow.target_window_id.is_not(None),
            ))
        if claimed_id is not None:
            stmt = stmt.where(HandoffCapsuleRow.id == claimed_id)
        if claimed_id is not None and target and target.visibility == "group_scope":
            stmt = stmt.where(
                HandoffCapsuleRow.target_window_id == target.id, HandoffCapsuleRow.delivery_until > now,
            )
        else:
            stmt = stmt.where(
                HandoffCapsuleRow.delivery_until.is_(None), HandoffCapsuleRow.expires_at > now,
            )
        if validate_window:
            stmt = stmt.where(Window.actor_id == self._actor_id, Window.archived.is_(False))
        # Older, still-live notes must remain reachable past the first batch.
        rows = await self._session.stream(stmt.order_by(
            HandoffCapsuleRow.created_at.desc(), HandoffCapsuleRow.id,
        ).execution_options(populate_existing=True, yield_per=20))
        identity = IdentityService(self._session)
        try:
            async for row, source in rows:
                manual = row.source_message_id is None
                if private and (not source or source.id not in private.grants) and (
                    manual or not source or source.visibility != "group_scope"
                    or not target or not private.account or not source.platform_account_ref
                    or source.platform_account_ref != target.platform_account_ref
                    or source.trusted_instance_key != target.trusted_instance_key
                ):
                    continue
                legacy_excerpt = False
                if not manual and user_text is not None and not (
                    any(cue in user_text for cue in ("接着聊", "刚才那个", "群里说的"))
                    or shares_topic(user_text, row.recent_topic or "")
                ):
                    continue
                if manual and not validate_window and row.target_window_id is None:
                    return self._view(row)
                if (
                    source is None or source.archived or source.contact_unavailable or source.actor_id != self._actor_id
                    or target is None or target.archived or target.contact_unavailable or target.actor_id != self._actor_id
                ):
                    continue
                if manual:
                    if (
                        row.target_window_id is not None or row.visibility != "subject_private"
                        or target.visibility != "subject_private" or target.subject_id != subject_id
                        or source.visibility != "subject_private" or source.subject_id != subject_id
                        or (source.channel in {"onebot", "qqbot"} and not await identity.owns_private_window(source, subject_id))
                        or (target.channel in {"onebot", "qqbot"} and not await identity.owns_private_window(target, subject_id))
                    ):
                        continue
                else:
                    if source.trusted_instance_key is None or source.trusted_instance_key != target.trusted_instance_key:
                        continue
                    current = select(Message.text).where(
                        Message.id == row.source_message_id, Message.window_id == source.id, Message.role == "user",
                        Message.sender_subject_id == subject_id, active_message(), Message.recovery_record_only.is_(False),
                    )
                    if not row.target_window_id:
                        # Capture can precede a group visit. Receiving the message or
                        # clearing the window badge does not mean she read its words.
                        current = current.where(or_(
                            Message.attention_state.is_(None), Message.attention_state.not_in(UNREAD_ATTENTION_STATES),
                            Message.seen_at.is_not(None),
                        ))
                    text = await self._session.scalar(current)
                    if not text or not row.recent_topic:
                        continue
                    if source.visibility == "subject_private" and not await identity.owns_private_window(source, subject_id):
                        continue
                    if target.visibility == "group_scope":
                        publish = await self._consent.get(subject_id, "public_publish")
                        if (
                            row.target_window_id != target.id or row.visibility != "group_scope" or row.recent_topic not in text
                            or (claimed_id is None and user_text is None)
                            or source.visibility != "subject_private"
                            or not publish.granted or publish.revision != row.publish_consent_revision
                            or (publish.valid_until is not None and publish.valid_until <= now)
                        ):
                            continue
                    elif (
                        row.target_window_id is not None or row.visibility != "subject_private"
                        or source.visibility not in {"group_scope", "subject_private"}
                        or not await identity.owns_private_window(target, subject_id)
                    ):
                        continue
                    elif row.recent_topic != bounded_excerpt(text.strip(), _AUTO_TOPIC_CHARS):
                        # Existing prefix-only notes expire normally. Never append
                        # original words outside their recorded scope.
                        if row.recent_topic != text.strip()[:_AUTO_TOPIC_CHARS]:
                            continue
                        legacy_excerpt = True
                if row.target_window_id and claimed_id is None:
                    # Older readers filter only by expires_at. Close discovery atomically
                    # and preserve the original deadline solely for the in-flight reply.
                    claimed = await self._session.scalar(update(HandoffCapsuleRow).where(
                        HandoffCapsuleRow.id == row.id, HandoffCapsuleRow.expires_at == row.expires_at,
                        HandoffCapsuleRow.expires_at > now, HandoffCapsuleRow.delivery_until.is_(None),
                    ).values(expires_at=now, delivery_until=row.expires_at).returning(HandoffCapsuleRow.id))
                    if claimed is None:
                        continue
                view = self._view(row, _authorization(
                    row, source, target, access, grant.revision, private.grants.get(source.id) if private else None,
                ))
                return replace(view, recent_topic=f"{row.recent_topic}…（后文省略）") if legacy_excerpt else view
        finally:
            await rows.close()
        return None

    async def revoke(self, capsule_id: str, *, subject_id: str | None = None) -> bool:
        """撤销：直接把过期时间设到过去，读取立即失效。"""
        row = await self._session.get(HandoffCapsuleRow, capsule_id, populate_existing=True)
        if row is None or (subject_id is not None and row.subject_id != subject_id):
            return False
        row.expires_at = datetime.now(UTC)
        row.delivery_until = None
        await self._session.flush()
        return True

    @staticmethod
    def _view(row: HandoffCapsuleRow, authorization: str | None = None) -> HandoffView:
        expires = row.delivery_until or row.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        remaining = int(max(0, (expires - datetime.now(UTC)).total_seconds()))
        return HandoffView(
            capsule_id=row.id,
            subject_id=row.subject_id,
            source_window_id=row.source_window_id,
            recent_topic=row.recent_topic,
            open_questions=list(row.open_questions or []),
            short_quote=row.short_quote,
            expires_at=expires,
            remaining_seconds=remaining,
            target_window_id=row.target_window_id, authorization=authorization,
        )


__all__ = ["DEFAULT_TTL_MINUTES", "MAX_TTL_MINUTES", "HandoffService", "HandoffView"]
