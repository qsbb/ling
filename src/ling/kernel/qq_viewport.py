"""A turn-local, continuously scrollable view of real messages in one QQ conversation.

Ingress already owns message storage. Keep only the receiver and clickable edge alongside its
existing platform-ID mapping; do not copy message/attachment bodies or create a second timeline.
"""
from __future__ import annotations

import os
import re
from collections import Counter, defaultdict
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from connectors.onebot.message import CHAT_HTTP_URL
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only

from ling.contracts.v1 import InteractionEnvelope
from ling.domains.conversation.service import (
    MAX_QUOTE_ATTACHMENTS_SHOWN,
    UNREAD_ATTENTION_STATES,
    ConversationService,
    split_window_ref,
    visible_to_model,
)
from ling.domains.media.chat_video import video_file
from ling.domains.media.service import CHAT_MEDIA_KINDS
from ling.infra.models import (
    IdempotencyKey,
    MediaEvidenceRow,
    MemoryPurgeTombstone,
    Message,
    MessageAttachment,
    OneBotRecoveryInput,
    OneBotRecoveryReceiver,
    OneBotRecoveryRoute,
    Turn,
    Window,
    utcnow,
)
from ling.infra.platform_messages import (
    ONEBOT_ANONYMOUS_SENDER,
    ONEBOT_ANONYMOUS_SENDER_IDS,
    ONEBOT_VIEW_SOURCE_SCOPE,
    PLATFORM_MESSAGE_ID_SCOPE,
    group_input_after,
)
from ling.infra.security import new_id
from ling.kernel.group_context import mention_targets, quoted_author
from ling.kernel.onebot_recovery import _account_digest, _stable_id

if TYPE_CHECKING:
    from ling.kernel.group_recent_speech import GroupSpeech


def hide_link_locations(text: str) -> str:
    """The bubble may show a link host; its locator remains in the source message."""

    def chip(match: re.Match) -> str:
        try:
            host = urlsplit(match.group()).hostname
        except ValueError:
            host = None
        return "[链接：" + (host or "网站") + "]"

    return CHAT_HTTP_URL.sub(chip, text)


def _label(text: str | None, limit: int) -> str:
    return hide_link_locations(text or "")[:limit]


def _with_media_event(query, receiver: str, platform_id):
    """Use the same attachment, author and ingress event for previews, reads and reopens."""
    a, e = MessageAttachment, MediaEvidenceRow
    return query.join(a, a.message_id == Message.id).join(
        e, e.id == a.evidence_id,
    ).outerjoin(Turn, Turn.id == Message.turn_id).where(
        a.window_id == Message.window_id, a.platform_ref["receiver"].as_string() == receiver,
        e.actor_id == a.actor_id, e.window_id == a.window_id, e.kind == a.kind,
        e.subject_id == Message.sender_subject_id, e.media_ref == a.platform_ref["media_ref"].as_string(),
        or_(e.source_event_id == Turn.client_turn_id, e.source_event_id == func.concat("message:", Message.id),
            e.source_event_id == func.concat(receiver, ":", platform_id)),
    )


async def matches_media_event(
    db: AsyncSession, attachment: MessageAttachment, receiver: str, platform_id: str | None,
) -> bool:
    if not platform_id or not attachment.evidence_id:
        return False
    query = _with_media_event(select(Message.id), receiver, platform_id)
    return await db.scalar(query.where(
        Message.id == attachment.message_id, MessageAttachment.id == attachment.id,
        MediaEvidenceRow.id == attachment.evidence_id,
        select(IdempotencyKey.id).where(
            IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE, IdempotencyKey.key == Message.id,
            IdempotencyKey.result_ref == platform_id,
        ).correlate(Message).exists(),
    )) is not None


async def record_view_source(db: AsyncSession, message_id: str, envelope: InteractionEnvelope) -> None:
    parts = split_window_ref(envelope.window_ref)
    account, sep, mid = envelope.external_event_id.partition(":")
    if (not parts or parts[0] != envelope.connector_instance
            or (parts[1] == "private" and parts[2] != envelope.account_ref)
            or not _stable_id(parts[2]) or not sep or not _stable_id(mid, signed=True)
            or not _stable_id(account) or account != envelope.receiver_account_ref):
        return
    quote = _stable_id(envelope.reply_to, signed=True) or ""
    sender = ONEBOT_ANONYMOUS_SENDER if envelope.sender_is_anonymous else _stable_id(envelope.account_ref) or ""
    proof = f"{account}:{mid}:{quote}"
    if len(proof) + 1 + len(sender) <= 128:
        proof += ":" + sender
        # The group card is a per-bubble label, not the person's global name/identity.
        room_name = _label(envelope.sender_name, 64).replace("\x00", "").strip()
        if room_name and not envelope.sender_is_anonymous and len(proof) + 1 < 128:
            proof += ":" + room_name[:127 - len(proof)]
    recorded = await db.scalar(insert(IdempotencyKey).values(
        id=new_id("idem"), key=message_id, scope=ONEBOT_VIEW_SOURCE_SCOPE, result_ref=proof,
    ).on_conflict_do_nothing(index_elements=[IdempotencyKey.scope, IdempotencyKey.key]).returning(IdempotencyKey.id))
    if recorded and parts[1] == "group" and envelope.platform_mention_refs is not None:
        # Write only the same event's newly recorded normal ingress bubble.
        # Never backfill a historical row when redelivery sees richer metadata.
        from ling.kernel.onebot_group_pilot import dispatch as pilot_dispatch

        receiver_bound = Window.platform_account_ref == account
        live = pilot_dispatch.get()
        if live and live.receipt_id and live.account == account and live.target == envelope.window_ref:
            # The admitted reverse-WS pilot deliberately uses a window without
            # a platform_account_ref; its receipt already binds this exact event.
            receipt = select(OneBotRecoveryInput.id).where(
                OneBotRecoveryInput.id == live.receipt_id,
                OneBotRecoveryInput.platform_id == str(int(mid)),
                OneBotRecoveryInput.message_id == message_id,
                OneBotRecoveryInput.status == "ordinary_claimed",
            ).exists()
            receiver_bound = or_(receiver_bound, and_(Window.platform_account_ref.is_(None), receipt))
        await db.execute(update(Message).where(
            Message.id == message_id,
            Message.role == "user",
            Message.platform_mentions.is_(None),
            Message.window_id == Window.id,
            Window.channel == "onebot",
            Window.visibility == "group_scope",
            func.coalesce(Window.connector_window_ref, Window.title) == envelope.window_ref,
            receiver_bound,
        ).values(platform_mentions=envelope.platform_mention_refs))


class QQViewport:
    def __init__(self, window_id: str, actor_id: str, connector_instance: str,
                 receiver: str, *, page_size: int = 8) -> None:
        self.window_id, self.actor_id = window_id, actor_id
        self.instance, self.receiver = connector_instance, receiver
        self.size = max(2, min(16, page_size))
        # A preselected group reply may inspect attachments on its admitted
        # messages only. Arrival checks still need the whole visible window.
        self.batch_sources: frozenset[str] | None = None
        self.seen_message_ids: set[str] = set()
        # These do not represent unread member inputs or broaden the tool whitelist.
        self.shown_self_ids: set[str] = set()
        self.shown_author_source_ids: set[str] = set()
        self.reply_locators: dict[str, tuple[str, str]] = {}
        self.shown_reply_locator_ids: set[str] = set()
        self._at: tuple[int, int] | None = None
        self._back: list[tuple[int, int]] = []
        self._quotes: dict[str, str] = {}
        self.page_quotes: dict[str, str] = {}
        self._messages: dict[str, str] = {}
        self._items: dict[tuple[str, int], str] = {}
        self.media_sources: set[str] = set()
        self.media_attachments: set[str] = set()

    @property
    def page_end_sequence(self) -> int:
        """返回当前页的末尾序号。群聊首屏可以停在本次轮询选中的原件。"""
        return self._at[1] if self._at else 0

    async def _query(self, db: AsyncSession, *, group_only: bool = False, require_binding: bool = False):
        w = await db.get(Window, self.window_id, populate_existing=True)
        if (not w or w.actor_id != self.actor_id or w.channel != "onebot" or w.archived
                or w.contact_unavailable or not _stable_id(self.receiver)):
            return None
        parts = split_window_ref(w.platform_reference)
        if (not parts or parts[0] != self.instance or not _stable_id(parts[2])
                or (group_only and parts[1] != "group")
                or w.visibility != ("group_scope" if parts[1] == "group" else "subject_private")
                or (w.platform_account_ref and w.platform_account_ref != self.receiver)):
            return None
        mp, origin = aliased(IdempotencyKey), aliased(IdempotencyKey)
        base = select(Message, mp.result_ref.label("mid"), origin.result_ref.label("proof")).join(
            mp, and_(mp.key == Message.id, mp.scope == PLATFORM_MESSAGE_ID_SCOPE),
        ).outerjoin(origin, and_(origin.key == Message.id, origin.scope == ONEBOT_VIEW_SOURCE_SCOPE)).where(
            Message.window_id == w.id, Message.role == "user", Message.state == "completed",
            Message.retracted_at.is_(None), Message.recalled_at.is_(None), visible_to_model(),
            mp.result_ref.is_not(None),
        ).execution_options(populate_existing=True)
        proof = and_(func.split_part(origin.result_ref, ":", 1) == self.receiver,
                     func.split_part(origin.result_ref, ":", 2) == mp.result_ref)
        bound = (await db.get(OneBotRecoveryReceiver, (w.actor_id, w.origin_instance_id),
                             populate_existing=True)) if w.origin_instance_id else None
        if require_binding and (bound is None or w.trusted_instance_key != ("onebot", w.origin_instance_id)):
            return None
        if bound is not None and bound.account_digest != _account_digest(self.receiver):
            return None
        if parts[1] == "private":
            base = base.where(Message.sender_subject_id == w.subject_id)
        else:
            from ling.settings.connector_overrides import visible_group_sender

            base = base.where(await visible_group_sender(db, w.id))
        if bound is not None and parts[1] == "group":
            receipt = select(OneBotRecoveryInput.ordinal).join(OneBotRecoveryRoute).where(
                OneBotRecoveryRoute.actor_id == w.actor_id, OneBotRecoveryRoute.instance_id == w.origin_instance_id,
                OneBotRecoveryRoute.epoch == bound.epoch, OneBotRecoveryRoute.group_id == parts[2],
                OneBotRecoveryInput.status == "ordinary_claimed", OneBotRecoveryInput.message_id == Message.id,
                OneBotRecoveryInput.platform_id == mp.result_ref,
            ).correlate(Message, mp).exists()
            base = base.where(receipt, or_(origin.id.is_(None), proof))
        else:
            # Legacy plain rows lack receiver evidence. An actual scoped attachment can vouch for
            # its own message, never for an adjacent one. New ingress writes proof for plain text too.
            item = select(MessageAttachment.id).where(
                MessageAttachment.message_id == Message.id, MessageAttachment.window_id == w.id,
                MessageAttachment.actor_id == w.actor_id,
                MessageAttachment.platform_ref["receiver"].as_string() == self.receiver,
                MessageAttachment.platform_ref["instance"].as_string() == self.instance,
            ).correlate(Message).exists()
            base = base.where(or_(proof, and_(origin.id.is_(None), item)))
        return base

    async def matches_bound_group_message(self, db: AsyncSession, local_id: str, platform_id: str) -> bool:
        """A receiver-less window needs the current binding and the exact ordinary receipt."""
        query = await self._query(db, group_only=True, require_binding=True)
        row = await self._one(db, query, platform_id) if query is not None else None
        return row is not None and row[0].id == local_id

    async def newer_group_inputs(self, db: AsyncSession, through: int) -> set[str] | None:
        """Use the exact same account proofs and visibility rules as the displayed page."""
        q = await self._query(db, group_only=True)
        if q is None:
            return None
        ids = q.with_only_columns(Message.id)
        seen = self.seen_message_ids
        if seen and set(await db.scalars(ids.where(Message.id.in_(seen)))) != seen:
            return None
        return set(await db.scalars(ids.where(
            group_input_after(through), Message.id.not_in(seen),
        ).limit(self.size + 1)))

    async def witnessed_turn(self, db: AsyncSession, turn_id: str) -> str | None:
        q = await self._query(db)
        if q is None:
            return None
        return await db.scalar(q.with_only_columns(Message.id).where(Message.turn_id == turn_id).limit(1))

    async def has_recent_openable(self, db: AsyncSession) -> bool:
        """Only offer the private reader when there is something openable in this chat view."""
        q = await self._query(db)
        if q is None:
            return False
        recent = q.with_only_columns(Message.id).order_by(Message.sequence.desc(), Message.id).limit(self.size)
        return bool(await db.scalar(select(MessageAttachment.id).where(
            MessageAttachment.message_id.in_(recent), MessageAttachment.window_id == self.window_id,
            MessageAttachment.actor_id == self.actor_id, MessageAttachment.kind.in_(("image", "emoji", "video", "forward", "link")),
            MessageAttachment.platform_ref["receiver"].as_string() == self.receiver,
            MessageAttachment.platform_ref["instance"].as_string() == self.instance,
        ).limit(1)))

    async def _one(self, db: AsyncSession, query, mid: str):
        if not _stable_id(mid, signed=True):
            return None
        matches = (await db.execute(query.where(query.selected_columns.mid == mid).limit(2))).all()
        return matches[0] if len(matches) == 1 else None

    async def source(self, db: AsyncSession, local_id: str) -> Message | None:
        """Revalidate an already-observed source for aftercare; no navigation/read side effect."""
        query = await self._query(db)
        if query is None or not local_id:
            return None
        rows = (await db.execute(query.where(Message.id == local_id).limit(2))).all()
        return rows[0][0] if len(rows) == 1 else None

    async def target(self, db: AsyncSession, message_id: str, item_number: int) -> tuple[Message, MessageAttachment] | None:
        if type(item_number) is not int:
            return None
        if self.batch_sources is not None and self._messages.get(message_id) not in self.batch_sources:
            return None
        aid = self._items.get((message_id, item_number))
        q = await self._query(db) if aid else None
        line = await self._one(db, q, message_id) if q is not None else None
        if not line or line[0].id != self._messages.get(message_id):
            return None
        a = await db.scalar(select(MessageAttachment).where(
            MessageAttachment.id == aid, MessageAttachment.message_id == line[0].id,
            MessageAttachment.window_id == self.window_id, MessageAttachment.actor_id == self.actor_id,
            MessageAttachment.ordinal == item_number - 1,
            MessageAttachment.platform_ref["receiver"].as_string() == self.receiver,
            MessageAttachment.platform_ref["instance"].as_string() == self.instance,
        ).execution_options(populate_existing=True))
        return (line[0], a) if a else None

    async def _group_media(
        self, db: AsyncSession, window: Window, attachments: list[str],
    ) -> dict[str, dict[str, Any]]:
        """Only already-described items from the actual opening page. Never fetch on display."""
        from ling.domains.conversation.context_sources import media_source_available
        from ling.domains.media.service import ORIGIN_MODEL
        from ling.kernel.context import DEFAULT_BUDGETS, estimate_tokens
        from ling.kernel.onebot_group_pilot import current_worker_source

        query = await self._query(db, group_only=True, require_binding=not window.platform_account_ref)
        if query is None:
            return {}
        a, e = MessageAttachment, MediaEvidenceRow
        forgotten = select(MemoryPurgeTombstone.id).where(
            MemoryPurgeTombstone.subject_id == Message.sender_subject_id,
            MemoryPurgeTombstone.requested_at >= Message.created_at,
        ).correlate(Message).exists()
        rows = await db.execute(_with_media_event(query, self.receiver, query.selected_columns.mid).where(
            a.id.in_(attachments), a.actor_id == self.actor_id,
            a.platform_ref["instance"].as_string() == self.instance,
            e.description.is_not(None), e.describe_failed_at.is_(None),
            media_source_available(now=utcnow()), ~forgotten,
        ).with_only_columns(
            Message.id, a.id, e.id, e.kind, e.description_origin, e.description,
        ).order_by(Message.sequence.desc(), a.ordinal))
        remaining = DEFAULT_BUDGETS["media"] if os.environ.get("LING_CONTEXT_BUDGET_SCALE") else None
        allowed: dict[str, bool] = {}
        previews: dict[str, dict[str, Any]] = {}
        for message_id, aid, evidence_id, media_kind, origin, body in rows:
            if message_id not in allowed:
                allowed[message_id] = await current_worker_source(db, window, message_id)
            if not allowed[message_id] or not body:
                continue
            self.media_sources.update((f"message:{message_id}", f"media:{evidence_id}"))
            text = hide_link_locations(body)
            field = "description"
            if origin == ORIGIN_MODEL:
                field = "audio_inference" if media_kind == "audio" else "visual_inference"
            if remaining is None:
                previews[aid] = {field: text}
                continue
            cost = estimate_tokens(text)
            if cost <= remaining:
                previews[aid] = {field: text}
                remaining -= cost
            else:
                previews[aid] = {"description_omitted": True}
        return previews

    async def navigate(self, db: AsyncSession, action: str = "current",
                       message_id: str | None = None, *, anchor_id: str | None = None,
                       picture_context: bool = False) -> dict[str, Any]:
        """Only the trusted caller may end the first group page at a local source."""
        unavailable = {"state": "unavailable", "messages": []}
        if anchor_id is not None and (
            not anchor_id or action != "current" or self._at is not None or message_id is not None
        ):
            return unavailable
        q = await self._query(db, group_only=anchor_id is not None)
        if q is None or action not in {"current", "latest", "down", "up", "quote", "back"}:
            return unavailable
        if self.batch_sources is not None:
            q = q.where(Message.id.in_(self.batch_sources))
        window = await db.get(Window, self.window_id)
        if window is None:
            return unavailable
        group = window.visibility == "group_scope"
        own_pivot = None

        async def get(query, *, reverse: bool = False, limit: int | None = None):
            order = Message.sequence.desc() if reverse else Message.sequence.asc()
            rows = list((await db.execute(query.order_by(order, Message.id).limit(limit or self.size))).all())
            return rows[::-1] if reverse else rows

        at = self._at
        if anchor_id is not None:
            # Use the very same receiver/visibility predicate for the anchor and
            # its predecessors, in one statement. New arrivals cannot move this page.
            end = q.with_only_columns(Message.sequence).where(Message.id == anchor_id).correlate(None).scalar_subquery()
            rows = await get(q.where(Message.sequence <= end), reverse=True)
        elif action == "quote":
            quoted = self._quotes.get(message_id or "")
            if not quoted:
                return unavailable
            source = await self._one(db, q, message_id or "")
            if not source or source[0].id != self._messages.get(message_id or "") or not source.proof:
                return unavailable
            if source.proof.split(":")[2] != quoted:
                return unavailable
            dest = await self._one(db, q, quoted)
            if not dest and group:
                from ling.kernel.group_recent_speech import quoted_group_speech

                own_pivot = await quoted_group_speech(
                    db, window, platform_id=quoted,
                    anchor_sequence=source[0].sequence, anchor_at=source[0].created_at,
                )
            if dest is not None:
                pivot = dest[0].sequence
            elif own_pivot is not None:
                pivot = own_pivot.message.sequence
            else:
                return unavailable
            before = await get(q.where(Message.sequence <= pivot), reverse=True, limit=max(1, self.size // 2))
            rows = before
            if len(before) < self.size:
                rows += await get(q.where(Message.sequence > pivot), limit=self.size - len(before))
            if at:
                self._back.append(at)
        else:
            if action == "back":
                if not self._back:
                    return unavailable
                at = self._back.pop()
            if action == "latest" or not at:
                rows = await get(q, reverse=True)
            elif action in {"up", "down"}:
                up = action == "up"
                # Normally one overlapping row gives orientation. A page that fits
                # just one message must advance past that row, even after a recall.
                boundary = at[0] if up else at[1]
                if self.size == 1:
                    edge = Message.sequence < boundary if up else Message.sequence > boundary
                else:
                    edge = Message.sequence <= boundary if up else Message.sequence >= boundary
                rows = await get(q.where(edge), reverse=up)
                if not rows or (len(rows) == 1 and rows[0][0].sequence == boundary):
                    rows = await get(q.where(Message.sequence.between(*at)))
            else:
                rows = await get(q.where(Message.sequence.between(*at)))

        rows = [r for r in rows if _stable_id(r.mid, signed=True)]
        if anchor_id is not None and (not rows or rows[-1][0].id != anchor_id):
            return unavailable
        if not rows:
            self._quotes.clear()
            self.page_quotes.clear()
            return {"state": "ok", "messages": [], "has_older": False, "has_newer": False}
        self._at = rows[0][0].sequence, rows[-1][0].sequence
        older = await db.scalar(select(q.where(Message.sequence < self._at[0]).exists()))
        newer = await db.scalar(select(q.where(Message.sequence > self._at[1]).exists()))
        items = await db.scalars(select(MessageAttachment).options(load_only(
            MessageAttachment.id, MessageAttachment.message_id, MessageAttachment.ordinal,
            MessageAttachment.kind, MessageAttachment.display_name, MessageAttachment.size_bytes,
        )).where(
            MessageAttachment.message_id.in_([r[0].id for r in rows]),
            MessageAttachment.window_id == self.window_id, MessageAttachment.actor_id == self.actor_id,
            MessageAttachment.ordinal < MAX_QUOTE_ATTACHMENTS_SHOWN,
            MessageAttachment.platform_ref["receiver"].as_string() == self.receiver,
            MessageAttachment.platform_ref["instance"].as_string() == self.instance,
        ).order_by(MessageAttachment.ordinal))
        by_message: dict[str, list[MessageAttachment]] = defaultdict(list)
        for item in items:
            by_message[item.message_id].append(item)
        labels, accounts = ({}, {}) if group else await ConversationService(db, actor_id=self.actor_id)._sender_labels(
            self.window_id, [r[0] for r in rows],
        )
        own: tuple[GroupSpeech, ...] = ()
        if group:
            from ling.kernel.group_recent_speech import recent_group_speech

            end = rows[-1][0]
            own = await recent_group_speech(
                db, window, anchor_sequence=end.sequence, anchor_at=end.created_at,
                group_sources=frozenset(r[0].id for r in rows),
            )
            if anchor_id is None and action != "current":
                # Older pages show their own bounded timeline, not the same last
                # self reply repeated at the top of each page.
                own = tuple(item for item in own if item.message.sequence >= rows[0][0].sequence)
            if own_pivot and all(item.message.message_id != own_pivot.message.message_id for item in own):
                own = (*own, own_pivot)

        def sender(row, proof):
            origin = (proof or "").split(":", 4)
            account = origin[3] if len(origin) > 3 else ""
            name = origin[4] if len(origin) > 4 else labels.get(row.sender_subject_id or "")
            if account in ONEBOT_ANONYMOUS_SENDER_IDS:
                return "匿名群友", None
            return _label(name, 80), account or accounts.get(row.sender_subject_id or "")

        roster = {}
        members = {}
        for row, _mid, proof in rows:
            name, account = sender(row, proof)
            if name and account and _stable_id(account):
                roster[account] = name
            members[row.id] = (name, account)
        # Dialogue short memory carries the grounded digest. Do not re-inject the
        # synthetic preview through a second native-tool viewport after that read.
        # The original handle stays navigable; explicit qq_open can read it again.
        candidates = {r.id for r, _, _ in rows if r.attachment_display == "[合并转发记录]"
                      and any(a.kind == "forward" for a in by_message[r.id])}
        digested: set[str] = set()
        if candidates:
            from ling.kernel.qq_forward_continuity import recent_reads

            win = await db.get(Window, self.window_id)
            if win is not None:
                reads = await recent_reads(db, window=win, subject_id=win.subject_id or "",
                                           history_message_ids=candidates, history_turn_ids=set())
                digested = {r.message_id for r in reads if r.kind == "forward" and r.digest}
        rendered: list[tuple[int, dict[str, Any]]] = []
        self._quotes.clear()
        self.page_quotes.clear()
        # 平台编号仅在本页两端唯一时才足以描述引用。翻页缓存不能补齐缺席的原件。
        counts = Counter(mid for _, mid, _ in rows)
        counts.update(mid for item in own for mid in item.platform_ids)
        page = {mid: row.id for row, mid, _ in rows if counts[mid] == 1}
        previews = {}
        if group and picture_context:
            # The screen owns the visible media, even after a prior read loses authorization.
            self.media_attachments = {
                a.id for items in by_message.values() for a in items if a.kind in CHAT_MEDIA_KINDS
            }
            media = [a.id for source in page.values() for a in by_message[source] if a.kind in CHAT_MEDIA_KINDS]
            if media:
                previews = await self._group_media(db, window, media)
        self_by_mid = {
            mid: item.message.message_id for item in own for mid in item.platform_ids if counts[mid] == 1
        }
        for row, mid, proof in rows:
            origin = (proof or "").split(":", 4)
            quote = origin[2] if len(origin) > 2 else ""
            if quote:
                self._quotes[mid] = quote
                if mid in page and (target := page.get(quote) or self_by_mid.get(quote)):
                    self.page_quotes[row.id] = target
            self._messages[mid] = row.id
            self.seen_message_ids.add(row.id)
            chips = []
            for a in by_message[row.id]:
                num = a.ordinal + 1
                self._items[mid, num] = a.id
                clip = group and video_file(a.kind, a.display_name)
                chips.append({"number": num, "kind": "video" if clip else a.kind, "name": _label(a.display_name, 150),
                              **({"from_file": True} if clip else {}),
                              "size_bytes": a.size_bytes, **previews.get(a.id, {})})
            name, account = members[row.id]
            entry = {
                "message_id": mid, "sender": name, "sender_account": account,
                "text": hide_link_locations((row.attachment_display if row.id in digested else row.text) or ""),
                "time": row.created_at.isoformat(),
                "unread": row.attention_state in UNREAD_ATTENTION_STATES and row.seen_at is None,
                "quote_message_id": quote or None, "attachments": chips,
            }
            if group:
                entry["role"] = "user"
                entry["mentions"] = mention_targets(row.platform_mentions, self.receiver, roster)
                if (locator := self.reply_locators.get(row.id)) and mid in page and locator[0] == mid:
                    entry["reply_locator"] = locator[1]
                    self.shown_reply_locator_ids.add(row.id)
                if quote:
                    author = None
                    target = self.page_quotes.get(row.id)
                    if target and target in members:
                        other_name, other_account = members[target]
                        author = quoted_author(self_spoke=False, name=other_name, account=other_account)
                    elif target and target in self_by_mid.values():
                        author = quoted_author(self_spoke=True)
                    elif row.id == anchor_id:
                        # A visible quote chip may identify an off-screen original.
                        # Read only its identity, not an adjacent screen or any attachment.
                        source = await self._one(db, q, quote)
                        if source and source[0].sequence < row.sequence:
                            other = source[0]
                            other_name, other_account = sender(other, source.proof)
                            author = quoted_author(self_spoke=False, name=other_name, account=other_account)
                            self.shown_author_source_ids.add(other.id)
                        elif source is None:
                            from ling.kernel.group_recent_speech import quoted_group_speech

                            source_own = await quoted_group_speech(
                                db, window, platform_id=quote,
                                anchor_sequence=row.sequence, anchor_at=row.created_at,
                            )
                            if source_own is not None:
                                author = quoted_author(self_spoke=True)
                                self.shown_author_source_ids.add(source_own.message.message_id)
                    entry["quote"] = {"message_id": quote, "author": author}
            rendered.append((row.sequence, entry))
        for speech in own:
            spoken = speech.message
            self.shown_self_ids.add(spoken.message_id)
            rendered.append((spoken.sequence, {
                "role": "assistant", "sender": "你", "sender_account": None,
                "message_id": next((mid for mid in speech.platform_ids if mid in self_by_mid), None),
                "text": hide_link_locations(spoken.text or ""), "time": speech.confirmed_at.isoformat(), "unread": False,
                "quote_message_id": None, "attachments": [],
            }))
        rendered.sort(key=lambda item: item[0])
        return {
            "state": "ok", "messages": [entry for _, entry in rendered],
            "has_older": bool(older), "has_newer": bool(newer),
        }
