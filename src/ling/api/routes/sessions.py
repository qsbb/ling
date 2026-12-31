"""会话（窗口）路由：列表、创建、改名、归档、消息历史、提示词快照。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy import text as sql_text

from ling.api.deps import (
    AuthContext,
    ConversationDep,
    CurrentAuth,
    DbSession,
    SettingsDep,
    authorize_message_view,
)
from ling.api.error_handlers import PublicValidationError
from ling.api.errors import LingError, not_found
from ling.api.guards import OwnerGuard
from ling.api.routes.group_sessions import router as groups_router
from ling.api.routes.qq_history import router as qq_history_router
from ling.capabilities.channels import connector_for_instance, connector_for_namespace
from ling.contracts.v1 import (
    AttachmentKind,
    ChatMessage,
    ContactAvailability,
    DeliveryState,
    ErrorCode,
    IdStr,
    OperationState,
    Origin,
    OutboundAttachment,
    PromptBlock,
    PromptSnapshotItem,
    PromptSnapshotModel,
    PromptSnapshotOut,
    PromptSnapshotSection,
    PromptSnapshotState,
    PromptToolResult,
    SessionRecord,
)
from ling.domains.conversation import group_directory
from ling.domains.conversation.service import (
    ConversationService,
    split_window_ref,
    window_target,
)
from ling.domains.group_audience import GROUP_CHANNELS, UNVERIFIED_GROUP_BINDING, speech_binding
from ling.infra.db import independent_session_scope
from ling.infra.models import Message, ModelCallEvidence, PromptSnapshot, Turn, Window
from ling.kernel.context import KEY_LABELS, KEY_ORDER, estimate_tokens
from ling.ports.channel import ChannelConnector, OutboundMessage

router = APIRouter(tags=["sessions"])
router.include_router(groups_router)
router.include_router(qq_history_router)


def _web_window_creator(request: Request, session: DbSession) -> ConversationService:
    # New web windows pin the currently active persona at creation. Other API
    # paths continue to use their existing conversation binding.
    return ConversationService(session, actor_id=request.app.state.settings.actor_id)


class SessionListOut(BaseModel):
    sessions: list[SessionRecord]


class CreateSessionBody(BaseModel):
    title: str | None = Field(default=None, max_length=60)


class UpdateSessionBody(BaseModel):
    title: str | None = Field(default=None, max_length=60)
    archived: bool | None = None


class RecallMark(BaseModel):
    message_id: str
    retracted_at: datetime | None
    recalled_at: datetime | None


class HistoryMessage(ChatMessage):
    # Only this projection reconciles an outstanding submission before the first SSE event.
    client_turn_id: IdStr | None = None


class MessagesOut(BaseModel):
    messages: list[HistoryMessage]
    active_turn: dict | None = None
    recalls: list[RecallMark] = Field(default_factory=list)


class MarkSessionReadBody(BaseModel):
    sequence: int = Field(ge=0)


class MarkSessionReadOut(BaseModel):
    session_id: str
    last_read_sequence: int
    unread_count: int


class SearchMessagesOut(BaseModel):
    messages: list[dict]
    has_more: bool


class ToggleReactionBody(BaseModel):
    emoji: str = Field(min_length=1, max_length=32)

    @field_validator("emoji")
    @classmethod
    def _clean_emoji(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or len(cleaned) > 16:
            raise PublicValidationError("emoji", "表情长度需在 1 到 16 个字符之间")
        return cleaned


class ToggleReactionOut(BaseModel):
    message_id: str
    reactions: list[dict]


def _window_connector(request: Request, window: Window) -> ChannelConnector | None:
    parts = split_window_ref(window.platform_reference)
    if parts is None:
        return None
    namespace, _, _ = parts
    key = window.trusted_instance_key
    if key is not None:
        connector = connector_for_instance(request.app, *key)
        return connector if connector is not None and connector.instance_id == namespace else None
    return connector_for_namespace(request.app, window.channel, namespace)


def _platform_sender(request: Request, window: Window) -> tuple[ChannelConnector | None, str | None]:
    _, kind, peer_id = window_target(window)
    if window.historical_parent_id:
        return None, "这是旧记录，请在当前会话发送"
    if window.archived or window.onebot_receive_only or window.contact_unavailable:
        return None, "此会话目前只能查看"
    if not peer_id or kind not in {"group", "private"}:
        return None, "这个会话没有可发送的渠道"
    if window.trusted_instance_key is None:
        return None, "尚未确定此会话使用的账号"
    connector = _window_connector(request, window)
    if connector is None:
        return None, "当前发送账号未连接"
    if window.platform_account_ref and window.platform_account_ref != getattr(connector, "configured_account_id", None):
        return None, "原账号未连接"
    caps = connector.capabilities()
    if not caps.enabled or not (caps.supports_group if kind == "group" else caps.supports_private):
        return None, "当前渠道不支持向这里发送"
    # The official QQ connector validates its own passive window at send time.
    # OneBot's proactive setting affects Ling's autonomous initiation, not a
    # direct click in an already identified chat.
    return connector, None


class PlatformShareBody(BaseModel):
    client_message_id: IdStr
    source_window_id: IdStr
    source_message_id: IdStr
    format: Literal["original", "public_link"]
    public_url: str | None = Field(default=None, max_length=1000)
    knowledge_id: IdStr | None = None
    attachment_evidence_id: IdStr | None = None


@router.post("/sessions/{session_id}/share")
async def share_from_window(
    session_id: str, body: PlatformShareBody, request: Request, auth: CurrentAuth,
    conversation: ConversationDep, settings: SettingsDep,
) -> dict[str, str]:
    """Save a selected source or hand its public URL to the speech delivery lane."""
    from ling.contracts.v1 import Modality
    from ling.kernel.im_share import (
        choose,
        observed_url,
        public_source_for,
        route_stamp,
        select_owner_share,
    )

    if auth.user.role != "owner":
        raise LingError(ErrorCode.forbidden, "需要所有者权限", status_code=403)
    source = await conversation.get_window(body.source_window_id, subject_id=auth.user.subject_id)
    target = await conversation.get_window(session_id, subject_id=auth.user.subject_id)
    message = await conversation.session.get(Message, body.source_message_id)
    if (not message or message.window_id != source.id or source.actor_id != settings.actor_id
            or target.actor_id != settings.actor_id or source.archived or message.retracted_at
            or message.recalled_at or message.memory_hidden_at or message.state != "completed"):
        raise not_found("找不到这条来源消息")
    # A request key cannot be reused to switch target, source, format, or attachment.
    try:
        selection, previous = await select_owner_share(
            conversation.session, actor=settings.actor_id, subject=auth.user.subject_id,
            request_key=body.client_message_id, target=target, source_id=message.id,
            choice=(body.format, body.attachment_evidence_id, body.knowledge_id, body.public_url),
        )
    except ValueError as exc:
        raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc
    if previous:
        return previous
    fingerprint = selection.result_ref
    manual = (target.channel == "qqbot" or
              (target.channel == "onebot" and body.format == "original" and bool(body.attachment_evidence_id)))
    if manual:
        # This request may cross the process boundary. Persist its claim *before*
        # touching the provider: a crash after acceptance must not cause a second send.
        stamp = route_stamp(target)
        selection.result_ref = fingerprint + "|uncertain|"
        await conversation.session.commit()
        for row in (source, target, message):
            await conversation.session.refresh(row)
        if (source.archived or source.subject_id != auth.user.subject_id or message.window_id != source.id
                or source.actor_id != settings.actor_id or message.retracted_at or message.recalled_at
                or message.memory_hidden_at or message.state != "completed" or route_stamp(target) != stamp):
            raise LingError(ErrorCode.conflict, "来源或目标已变化，没有发送", status_code=409)
    if body.format == "original" and body.attachment_evidence_id and source.channel == "web" and target.channel in {"onebot", "qqbot"}:
        connector, _ = _platform_sender(request, target)
        if (source.subject_id == auth.user.subject_id and message.role == "user"
                and message.sender_subject_id == auth.user.subject_id and connector
                and target.platform_account_ref and connector.capabilities().supports_media
                and connector.capabilities().media_supported(Modality.image)):
            selected = await _owner_uploaded_image(conversation, settings, auth.user.subject_id,
                                                   source, message, body.attachment_evidence_id)
            if selected:
                attachment, mime = selected
                # The target only receives the explicitly selected bytes. No caption, foreign
                # evidence ID, private filename, source window, or platform reference is copied.
                sent = await _deliver_manual(
                    conversation, connector, target, subject=auth.user.subject_id, text="",
                    outgoing=[attachment], metadata=[{"kind": "image", "label": "图片", "mime": mime}],
                    plan="owner-share:" + selection.key,
                )
                if sent.state != "failed":
                    selection.result_ref = fingerprint + "|" + sent.state + "|" + (sent.message_id or "")
                    return sent.model_dump(exclude_none=True)
                # A definite platform refusal keeps a private draft. Uncertain sends never retry.
    kid = body.knowledge_id
    if body.format == "public_link" and body.public_url and not kid:
        kid = await public_source_for(conversation.session, message=message, url=body.public_url)
    ref = f"share_msg:{message.id}:{kid}" if body.format == "public_link" and kid else (
        f"keep:{message.id}:{target.id}"
    )
    usable = target.channel == "web" and not target.archived
    if target.channel != "web":
        connector, _ = _platform_sender(request, target)
        caps = connector.capabilities() if connector is not None else None
        usable = bool(caps and caps.supports_proactive and Modality.text in caps.modalities)
        if (target.channel == "qqbot" and caps and not caps.supports_proactive
                and body.format == "public_link" and target.platform_account_ref and Modality.text in caps.modalities):
            url = await observed_url(conversation.session, actor=settings.actor_id, source_ref=ref, target=target)
            if url:
                # Use only the destination's own live passive reply window. The source
                # message ID cannot authorize a reply on the other endpoint.
                sent = await _deliver_manual(
                    conversation, connector, target, subject=auth.user.subject_id, text=url,
                    outgoing=[], metadata=[], plan="owner-share:" + selection.key,
                )
                if sent.state != "failed":
                    selection.result_ref = fingerprint + "|" + sent.state + "|" + (sent.message_id or "")
                    return sent.model_dump(exclude_none=True)
    try:
        state, intent_id = await choose(conversation.session, actor=settings.actor_id, target=target,
                                        ref=ref, key=body.client_message_id, may_send=usable,
                                        origin="user_statement")
    except ValueError as exc:
        raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc
    selection.result_ref = fingerprint + "|" + state + "|" + intent_id
    return {"state": state, "intent_id": intent_id}


class PlatformSendBody(BaseModel):
    client_message_id: IdStr
    text: str = Field(default="", max_length=8000)
    reply_to_message_id: IdStr | None = None
    attachment_evidence_ids: list[IdStr] = Field(default_factory=list, max_length=9)
    sticker_id: IdStr | None = None


class PlatformSendOut(BaseModel):
    state: Literal["sent", "failed", "uncertain"]
    message_id: str | None = None
    detail: str | None = None


@router.post("/sessions/{session_id}/send", response_model=PlatformSendOut)
async def send_as_ling(
    session_id: str, body: PlatformSendBody, request: Request, auth: CurrentAuth,
    conversation: ConversationDep, settings: SettingsDep,
) -> PlatformSendOut:
    """Send into a real platform window without creating a model turn."""
    from base64 import b64encode

    from ling.api.routes.media import _read_local_preview_image
    from ling.domains.media.service import MediaEvidenceService
    from ling.domains.media.stickers import StickerStore
    from ling.infra.models import IdempotencyKey
    from ling.infra.platform_messages import PLATFORM_MESSAGE_ID_SCOPE

    if auth.user.role not in {"owner", "admin"}:
        raise LingError(ErrorCode.forbidden, "需要管理员权限", status_code=403)
    window = await conversation.get_window(
        session_id, subject_id=auth.user.subject_id, recovery_owner=auth.user.role == "owner",
    )
    if window.actor_id != settings.actor_id or window.channel == "web":
        raise not_found("平台会话不存在")
    connector, reason = _platform_sender(request, window)
    if connector is None:
        raise LingError(ErrorCode.unsupported_capability, reason or "不可发送", status_code=409)
    metadata: list[dict] = []
    outgoing: list[OutboundAttachment] = []
    text = body.text.strip()
    if body.attachment_evidence_ids:
        media = MediaEvidenceService(conversation.session, actor_id=settings.actor_id)
        for eid in dict.fromkeys(body.attachment_evidence_ids):
            evidence = await media.get(eid, window_id=window.id)
            if evidence is None or evidence.kind != "image" or evidence.subject_id != auth.user.subject_id:
                raise not_found("附件不存在")
            loaded = _read_local_preview_image(evidence.media_ref, media_root=settings.data_dir / "media")
            if loaded is None or len(loaded[0]) > 5_000_000:
                raise LingError(ErrorCode.unsupported_capability, "这张图片无法通过当前会话发送", status_code=422)
            data, mime = loaded
            outgoing.append(OutboundAttachment(kind=AttachmentKind.image,
                ref="base64://" + b64encode(data).decode("ascii"), mime_type=mime))
            metadata.append({"kind": "image", "evidence_id": eid, "label": "图片", "mime": mime})
    if body.sticker_id is not None:
        item = next((row for row in StickerStore(settings.data_dir / "stickers.json").list_records()
                     if row.sticker_id == body.sticker_id), None)
        if item is None:
            raise not_found("表情包不存在")
        if not item.image_url:
            raise LingError(ErrorCode.unsupported_capability, "这个表情包没有可发送的图片", status_code=422)
        outgoing.append(OutboundAttachment(kind=AttachmentKind.image, ref=item.image_url, mime_type=item.mime_type))
        metadata.append({"kind": "sticker", "sticker_id": item.sticker_id, "label": item.label,
                         "preview_url": item.image_url, "mime": item.mime_type})
    if not text and not outgoing:
        raise PublicValidationError("text", "消息不能为空")
    native_quote = None
    if body.reply_to_message_id:
        native_quote = await conversation.session.scalar(
            select(IdempotencyKey.result_ref).join(Message, IdempotencyKey.key == Message.id).where(
                Message.id == body.reply_to_message_id, Message.window_id == window.id,
                Message.retracted_at.is_(None), Message.recalled_at.is_(None),
                Message.memory_hidden_at.is_(None), IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE,
            )
        )
        if native_quote is None:
            raise not_found("找不到当前会话可引用的原消息")
    return await _deliver_manual(
        conversation, connector, window, subject=auth.user.subject_id, text=text,
        outgoing=outgoing, metadata=metadata, native_quote=native_quote,
        reply_id=body.reply_to_message_id, plan=f"web-send:{window.id}:{body.client_message_id}",
    )


async def _owner_uploaded_image(conversation, settings, subject: str, window, message, eid):
    import hashlib
    from base64 import b64encode

    from ling.api.routes.media import _read_local_preview_image
    from ling.domains.media.service import MediaEvidenceService, dedupe_key_for
    from ling.infra.models import MediaEvidenceRow

    if not any(a.get("evidence_id") == eid and a.get("kind") == "image"
               for a in (message.attachments_json or []) if isinstance(a, dict)):
        return None
    evidence = await MediaEvidenceService(conversation.session, actor_id=settings.actor_id).get(
        eid, window_id=window.id, require_authorization=True,
    )
    if (not evidence or evidence.subject_id != subject or evidence.kind != "image"
            or evidence.origin != "user_upload"):
        return None
    loaded = _read_local_preview_image(evidence.media_ref, media_root=settings.data_dir / "media")
    if not loaded or len(loaded[0]) > 5_000_000:
        return None
    data, mime = loaded
    row = await conversation.session.get(MediaEvidenceRow, eid)
    upload = f"pending:upload:{hashlib.sha256(data).hexdigest()[:32]}"
    if not row or row.dedupe_key not in {dedupe_key_for(upload), dedupe_key_for(
        f"{upload}:grant:{row.consent_subject_id}:{row.consent_revision}"
    )}:
        return None
    return OutboundAttachment(kind=AttachmentKind.image,
                              ref="base64://" + b64encode(data).decode("ascii"), mime_type=mime), mime


async def _onebot_manual_binding(
    window: Window, *, subject: str, plan: str, instance: str, binding: str,
) -> str:
    """Keep the original audience if a OneBot confirmation outlives the request transaction."""
    from sqlalchemy.dialects.postgresql import insert

    from ling.capabilities.onebot_ipc_effects import Source, effect_key
    from ling.infra.models import IdempotencyKey, OneBotEffectAttempt
    from ling.infra.security import new_id

    # The caller holds the same plan lock across retries. OneBot may already have
    # committed its send even when the operation and the local message rolled back.
    key = effect_key(Source(window.actor_id, subject, "manual", plan, 0), instance)
    scope = "onebot.manual_group_binding"
    async with independent_session_scope() as db:
        attempt = await db.get(OneBotEffectAttempt, key)
        if attempt and attempt.state != "not_written":
            original = await db.scalar(select(IdempotencyKey.result_ref).where(
                IdempotencyKey.scope == scope, IdempotencyKey.key == key,
            ))
            return original or UNVERIFIED_GROUP_BINDING
        await db.execute(insert(IdempotencyKey).values(
            id=new_id("idem"), scope=scope, key=key, result_ref=binding,
        ).on_conflict_do_update(
            constraint="uq_idempotency_scope_key", set_={"result_ref": binding},
        ))
    return binding


async def _deliver_manual(conversation, connector, window, *, subject, text, outgoing, metadata, plan,
                          native_quote=None, reply_id=None) -> PlatformSendOut:
    from sqlalchemy.dialects.postgresql import insert

    from ling.capabilities.delivery import DeliveryService
    from ling.infra.models import IdempotencyKey
    from ling.infra.platform_messages import PLATFORM_MESSAGE_ID_SCOPE
    from ling.infra.security import new_id

    await conversation.session.execute(
        sql_text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": plan},
    )
    is_group = window_target(window)[1] == "group"
    payload = {"manual_window_id": window.id}
    binding: str | None = None
    if is_group and window.channel in GROUP_CHANNELS:
        from ling.infra.group_identity import current_group, routes

        group = await current_group(conversation.session, window.id, include_excluded=True)
        if group and not any(
            r.window.id == window.id and r.usable for r in await routes(conversation.session, group.id)
        ):
            raise LingError(ErrorCode.conflict, "所选群来源已不可发言，请重新选择接入", status_code=409)
        binding = await speech_binding(conversation.session, window) or UNVERIFIED_GROUP_BINDING
        instance = getattr(connector, "_ling_instance_key", None)
        if window.channel == "onebot" and instance:
            binding = await _onebot_manual_binding(
                window, subject=subject, plan=plan, instance=instance[1], binding=binding,
            )
        payload["manual_group_binding"] = binding
    outcome = await DeliveryService(conversation.session).deliver(
        connector=connector,
        message=OutboundMessage(
            operation_id="", window_ref=window.platform_reference, text=text, reply_to=native_quote,
            is_group=is_group, attachments=outgoing,
        ),
        actor_id=window.actor_id, subject_id=subject,
        manual_send=True, payload_extra=payload,
        plan_id=plan, part_ordinal=0,
    )
    if not outcome.delivered:
        if outcome.state == OperationState.uncertain:
            return PlatformSendOut(state="uncertain", detail="平台未确认发送，未自动重发")
        unsupported = outcome.receipt is not None and outcome.receipt.state == DeliveryState.unsupported
        return PlatformSendOut(state="failed", detail=(
            "当前渠道不支持这条消息" if unsupported else "平台未能发送这条消息"
        ))
    native_id = outcome.receipt.platform_message_id if outcome.receipt is not None else None
    if not native_id:
        return PlatformSendOut(state="uncertain", detail="平台未返回消息编号，未自动重发")
    existing = await conversation.session.scalar(
        select(Message.id).join(IdempotencyKey, IdempotencyKey.key == Message.id).where(
            Message.window_id == window.id, Message.role == "actor",
            IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE,
            IdempotencyKey.result_ref == native_id,
        ).limit(1)
    )
    if existing:
        return PlatformSendOut(state="sent", message_id=existing)
    if outcome.skipped:
        # A later reconciliation can be the first time we can write the message.
        # Only the original operation can say which audience the send belonged to.
        from ling.infra.models import Operation

        operation = await conversation.session.get(Operation, outcome.operation_id)
        recorded = operation.payload if operation else {}
        if binding is not None or (recorded.get("is_group") and recorded.get("channel") in GROUP_CHANNELS):
            binding = recorded.get("manual_group_binding") or UNVERIFIED_GROUP_BINDING
    saved = await conversation.add_message(
        window.id, role="actor", text=text, origin=Origin.tool_receipt,
        _manual_group_binding=binding,
        reply_to_message_id=reply_id, attachments_json=metadata,
    )
    manual = await conversation.session.get_one(Message, saved.message_id)
    manual.delivery_confirmed_at = manual.created_at
    await conversation.session.execute(insert(IdempotencyKey).values(
        id=new_id("idem"), scope=PLATFORM_MESSAGE_ID_SCOPE, key=saved.message_id, result_ref=native_id,
    ).on_conflict_do_nothing(index_elements=[IdempotencyKey.scope, IdempotencyKey.key]))
    return PlatformSendOut(state="sent", message_id=saved.message_id)


async def _group_display_names(
    request: Request, windows: Sequence[Window]
) -> dict[str, str | None]:
    """给群窗口补上**群名**（采集不到就是 ``None``）。

    ## 为什么在接口层做，不在入站路径做

    群名要外呼（OneBot ``get_group_info``），而**入站是最不能慢的一条路**：
    平台等太久会重投，一次慢查询能变成一串重复消息。读侧则相反——列表页
    晚 100ms 没人察觉，采集失败也只是标题退回「群 100…」。
    连接器内部还有缓存（成功 6 小时 / 失败 5 分钟），所以这里不会每次
    开页面都去打 NapCat。

    用窗口的账号命名空间选择所属实例。找不到、或该实例没有采集能力时，
    前端按渠道与 peer_id 回退显示。
    """
    # 值里存的是**绑定方法本身**（不是它返回的结果）：先攒齐再一次性
    # `gather`，所以这里必须写成可调用的类型。写成 `object` 会让下面
    # `fetch(peer)` 变成"对着 object 调用"。
    plan: dict[str, tuple[Callable[[str], Awaitable[str | None]], str]] = {}
    for window in windows:
        _, kind, peer_id = window_target(window)
        if kind != "group" or not peer_id:
            continue
        connector = _window_connector(request, window)
        fetch = getattr(connector, "fetch_group_name", None)
        if fetch is None:
            continue
        plan[window.id] = (fetch, peer_id)
    if not plan:
        return {}
    # 并发而不是逐个等：三个群各等 2 秒，串起来就是 6 秒。
    fetched = await asyncio.gather(
        *(fetch(peer) for fetch, peer in plan.values()), return_exceptions=True
    )
    # ``return_exceptions``：采集是尽力而为，任何一个连接器把异常漏出来
    # 也不能让"看一眼会话列表"失败。
    return {
        session_id: (result if isinstance(result, str) else None)
        for session_id, result in zip(plan, fetched, strict=True)
    }


async def _friend_details(
    request: Request, windows: Sequence[Window]
) -> tuple[dict[str, tuple[str, str]], dict[str, ContactAvailability]]:
    """用每个实例的一份好友表查昵称和联系状态。"""
    tables: dict[int, dict[str, tuple[str | None, str | None]] | None] = {}
    names: dict[str, tuple[str, str]] = {}
    contacts: dict[str, ContactAvailability] = {}
    for window in windows:
        _, kind, peer_id = window_target(window)
        if kind != "private" or not peer_id:
            continue
        connector = _window_connector(request, window)
        fetch = getattr(connector, "fetch_friend_names", None)
        if fetch is None:
            continue
        instance = id(connector)
        if instance not in tables:
            try:
                fetched = await fetch()
            except Exception:  # noqa: BLE001 - 平台故障时仍然列出会话
                fetched = None
            tables[instance] = fetched if isinstance(fetched, dict) else None
        table = tables[instance]
        if table is None:
            continue
        if peer_id in table:
            remark, nickname = table[peer_id]
            names[window.id] = ((remark or "").strip()[:128], (nickname or "").strip()[:128])
        else:
            was_friend = getattr(connector, "was_friend", None)
            if was_friend is not None and was_friend(peer_id):
                contacts[window.id] = ContactAvailability.friend_deleted
    return names, contacts


async def _session_records(
    request: Request, conversation: ConversationService, windows: Sequence[Window]
) -> list[SessionRecord]:
    private_names, contacts = await _friend_details(request, windows)
    unnamed = [window for window in windows if not window.display_name_override]
    names = await conversation.peer_display_names(unnamed, private_names)
    names.update(await _group_display_names(request, unnamed))
    familiarity = await conversation.familiarities(windows)
    summaries = await conversation.window_summaries(windows)
    previous: dict[str, list[str]] = {}
    if ids := [window.id for window in windows if window.channel != "web"]:
        for parent_id, child_id in await conversation.session.execute(
            select(Window.historical_parent_id, Window.id)
            .where(Window.historical_parent_id.in_(ids), Window.actor_id == request.app.state.settings.actor_id,
                   Window.subject_id.in_({w.subject_id for w in windows}), Window.recovery_owner_subject_id.is_(None))
            .order_by(Window.created_at, Window.id)
        ):
            if parent_id:
                previous.setdefault(parent_id, []).append(child_id)
    held: set[str] = set()
    if group_ids := [w.id for w in windows if w.channel == "onebot" and w.visibility == "group_scope"]:
        from ling.infra.group_identity import current_sources, on_hold
        from ling.infra.models import GroupIdentity

        links = await conversation.session.execute(current_sources().where(
            Window.id.in_(group_ids), GroupIdentity.settings["held_instances"].is_not(None),
        ))
        held = {window.id for group, source, window in links if on_hold(group.settings, source.instance)}
    records = []
    for window in windows:
        record = conversation.to_session_record(
            window, display_name=names.get(window.id), familiarity=familiarity.get(str(window.subject_id)),
            contact_unavailable=contacts.get(window.id), summary=summaries.get(window.id),
        )
        if window.channel != "web":
            connector, reason = _platform_sender(request, window)
            if window.id in held:
                connector, reason = None, "换接期间此账号只留档"
            record = record.model_copy(update={
                "historical_session_ids": previous.get(window.id, []),
                "current_session_id": window.historical_parent_id,
                "send_unavailable_reason": reason,
                "sending_account": getattr(connector, "configured_account_id", None) if connector else None,
            })
        records.append(record)
    return records


async def _session_record(
    request: Request, conversation: ConversationService, window: Window
) -> SessionRecord:
    record = (await _session_records(request, conversation, [window]))[0]
    if window.visibility == "group_scope" and not window.archived:
        from ling.infra.group_identity import current_group

        group = await current_group(conversation.session, window.id)
        if group:
            return record.model_copy(update={
                "group_id": group.id, "group_revision": group.revision, "group_paused": group.paused,
            })
    return record


@router.get("/sessions", response_model=SessionListOut)
async def list_sessions(
    request: Request, auth: CurrentAuth, conversation: ConversationDep, ensure_default: bool = True,
    search: Annotated[str, Query(max_length=128)] = "", offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int | None, Query(ge=1, le=500)] = None,
) -> SessionListOut:
    """按置顶、手动顺序和最近收到的消息列出会话。纯浏览时可关闭默认会话创建。"""
    windows = await conversation.list_windows(
        auth.user.subject_id, recovery_owner=auth.user.role == "owner",
    )
    if not windows:
        if not ensure_default:
            return SessionListOut(sessions=[])
        # Do not commit another dependency's work or hold the lock for network I/O.
        async with independent_session_scope() as session:
            window = await _web_window_creator(request, session).ensure_default_window(
                auth.user.subject_id
            )
        windows = [window]
    records = await group_directory.grouped(
        conversation.session, auth.user.subject_id, await _session_records(request, conversation, windows), windows,
    )
    if term := search.strip().casefold():
        records = [r for r in records if any(term in (value or "").casefold()
                   for value in (r.display_name, r.title, r.peer_id, r.last_message_preview))]
    return SessionListOut(sessions=records[offset:offset + limit if limit else None])


class PinSessionBody(BaseModel):
    pinned: bool


class MoveSessionBody(BaseModel):
    anchor_id: IdStr
    before: bool


@router.post("/sessions/{session_id}/move", status_code=204)
async def move_session(
    session_id: str,
    body: MoveSessionBody,
    auth: CurrentAuth,
    conversation: ConversationDep,
) -> None:
    if auth.user.role not in {"owner", "admin"}:
        raise LingError(ErrorCode.forbidden, "需要管理员权限", status_code=403)
    await conversation.move_window(
        session_id, subject_id=auth.user.subject_id, anchor_id=body.anchor_id, before=body.before,
        recovery_owner=auth.user.role == "owner",
    )


@router.post("/sessions/{session_id}/pin", response_model=SessionRecord)
async def pin_session(
    session_id: str,
    body: PinSessionBody,
    request: Request,
    auth: CurrentAuth,
    conversation: ConversationDep,
) -> SessionRecord:
    """置顶 / 取消置顶。

    ## 幂等

    重复置顶不报错，只是把 ``pinned_at`` 刷新成现在——于是"我刚置顶的那个"
    排到置顶组的第一位，这正是用户点它时想要的。取消一个没置顶的会话同理：
    把已经是 ``NULL`` 的值再写成 ``NULL``。

    ## 归属校验

    ``get_window`` 对跨用户一律 404（不是 403）：403 等于告诉调用方
    "这个 id 存在但你没权限"，那本身就是信息泄露。

    ## 返回整条 `SessionRecord`

    列表的更新顺序可通过 `GET /sessions` 获取。
    """
    async with independent_session_scope() as session:
        window = await conversation.with_session(session).set_window_pinned(
            session_id,
            subject_id=auth.user.subject_id,
            pinned=body.pinned,
            operator=auth.user.role in {"owner", "admin"},
            recovery_owner=auth.user.role == "owner",
        )
    return await _session_record(request, conversation, window)


@router.post("/sessions", response_model=SessionRecord, status_code=201)
async def create_session(
    body: CreateSessionBody,
    request: Request,
    auth: CurrentAuth,
    conversation: Annotated[ConversationService, Depends(_web_window_creator)],
) -> SessionRecord:
    window = await conversation.create_window(
        subject_id=auth.user.subject_id, title=body.title
    )
    return await _session_record(request, conversation, window)


@router.get("/sessions/{session_id}", response_model=SessionRecord)
async def get_session(
    session_id: str,
    request: Request,
    auth: CurrentAuth,
    conversation: ConversationDep,
) -> SessionRecord:
    window = await conversation.get_window(
        session_id, subject_id=auth.user.subject_id, recovery_owner=auth.user.role == "owner",
    )
    return await _session_record(request, conversation, window)


@router.patch("/sessions/{session_id}", response_model=SessionRecord)
async def update_session(
    session_id: str,
    body: UpdateSessionBody,
    request: Request,
    auth: CurrentAuth,
    conversation: ConversationDep,
) -> SessionRecord:
    window = await conversation.update_window(
        session_id,
        subject_id=auth.user.subject_id,
        title=body.title,
        archived=body.archived,
        operator=auth.user.role in {"owner", "admin"},
        recovery_owner=auth.user.role == "owner",
    )
    return await _session_record(request, conversation, window)


@router.delete("/sessions/{session_id}", response_model=SessionRecord)
async def archive_session(
    session_id: str,
    request: Request,
    auth: CurrentAuth,
    conversation: ConversationDep,
) -> SessionRecord:
    window = await conversation.update_window(
        session_id, subject_id=auth.user.subject_id, archived=True,
        recovery_owner=auth.user.role == "owner",
    )
    return await _session_record(request, conversation, window)


@router.get("/sessions/{session_id}/messages", response_model=MessagesOut, response_model_exclude_unset=True)
async def list_messages(
    session_id: str,
    request: Request,
    auth: CurrentAuth,
    conversation: ConversationDep,
    limit: int = 100,
    before_sequence: int | None = None,
    after_sequence: Annotated[int | None, Query(ge=0)] = None,
    recall_from_sequence: Annotated[int | None, Query(ge=0)] = None,
    view: str = "participant",
) -> MessagesOut:
    operator = authorize_message_view(auth, view)
    window = await conversation.get_window(
        session_id, subject_id=auth.user.subject_id, recovery_owner=auth.user.role == "owner",
    )
    views = await conversation.list_messages(
        session_id,
        limit=limit,
        before_sequence=before_sequence,
        after_sequence=after_sequence,
        viewer_subject_id=auth.user.subject_id,
    )
    active = await conversation.active_turn(session_id)
    active_view = None
    if active is not None:
        partial = request.app.state.cancels.partial(active.id, attempt=active.attempt)
        if not operator:
            voice_message = await conversation.session.scalar(select(Message.id).where(
                Message.turn_id == active.id, Message.output_modality == "voice",
            ).limit(1))
            if voice_message is not None:
                partial = ""
        active_view = (await conversation.turn_view(active, partial_text=partial)).to_dict()
    # Only the sender's own Web input can acknowledge a local pending message.
    # Never project connector deduplication keys or internal device references.
    keys: dict[str, str] = {}
    if window.channel == "web" and window.subject_id == auth.user.subject_id:
        inputs = {
            v.turn_id for v in views
            if v.turn_id and v.role == "user" and v.sender_subject_id == auth.user.subject_id
        }
        if inputs:
            keys = dict((await conversation.session.execute(
                select(Turn.id, Turn.client_turn_id).where(
                    Turn.window_id == session_id, Turn.id.in_(inputs),
                )
            )).tuples().all())
    messages = []
    for message in views:
        fields = message.to_contract(operator=operator).model_dump()
        if message.role == "user" and message.sender_subject_id == auth.user.subject_id and message.turn_id:
            key = keys.get(message.turn_id)
            if key and not key.startswith(("call:", "asr:", "device:")):
                fields["client_turn_id"] = key
        messages.append(HistoryMessage(**fields))
    result = MessagesOut(messages=messages, active_turn=active_view)
    if recall_from_sequence is not None:
        result.recalls = [
            RecallMark(message_id=mid, retracted_at=inbound, recalled_at=outbound)
            for mid, inbound, outbound in await conversation.recall_marks(
                session_id, recall_from_sequence, after_sequence,
            )
        ]
    return result


@router.post("/sessions/{session_id}/read", response_model=MarkSessionReadOut)
async def mark_session_read(
    session_id: str,
    body: MarkSessionReadBody,
    auth: CurrentAuth,
    conversation: ConversationDep,
) -> MarkSessionReadOut:
    """推进 Web 聊天已读游标。平台会话只查询角色未读数，序号固定返回 0。"""
    last_read_sequence, unread_count = await conversation.mark_window_read(
        session_id,
        subject_id=auth.user.subject_id,
        sequence=body.sequence,
        recovery_owner=auth.user.role == "owner",
    )
    return MarkSessionReadOut(
        session_id=session_id,
        last_read_sequence=last_read_sequence,
        unread_count=unread_count,
    )


@router.get("/sessions/{session_id}/messages/search", response_model=SearchMessagesOut)
async def search_session_messages(
    session_id: str,
    auth: CurrentAuth,
    conversation: ConversationDep,
    q: Annotated[str, Query(min_length=1, max_length=200)],
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    before_sequence: int | None = None,
    view: str = "participant",
) -> SearchMessagesOut:
    """在当前会话内按关键词检索历史消息（排除已撤回与已隐藏消息）。"""
    operator = authorize_message_view(auth, view)
    await conversation.get_window(
        session_id,
        subject_id=auth.user.subject_id,
        recovery_owner=auth.user.role == "owner",
    )
    views, has_more = await conversation.search_messages(
        session_id,
        query=q,
        limit=limit,
        before_sequence=before_sequence,
        viewer_subject_id=auth.user.subject_id,
        operator=operator,
    )
    return SearchMessagesOut(
        messages=[v.to_contract(operator=operator).model_dump(mode="json") for v in views],
        has_more=has_more,
    )


@router.post(
    "/sessions/{session_id}/messages/{message_id}/reactions",
    response_model=ToggleReactionOut,
)
async def toggle_message_reaction(
    session_id: str,
    message_id: str,
    body: ToggleReactionBody,
    auth: CurrentAuth,
    conversation: ConversationDep,
) -> ToggleReactionOut:
    """切换当前用户对会话内指定消息的表情回应。"""
    reactions = await conversation.toggle_reaction(
        session_id,
        message_id,
        subject_id=auth.user.subject_id,
        emoji=body.emoji,
        recovery_owner=auth.user.role == "owner",
    )
    return ToggleReactionOut(
        message_id=message_id,
        reactions=[r.model_dump(mode="json") for r in reactions],
    )


# ---------------------------------------------------------------- 提示词快照
#
# 「查看本次提示词」：某条回复当时**真正发给模型的上下文**。
#
# 两条不变量（读侧）：
# 1. **非 owner 一律 404**，不是 403——403 等于告诉对方"这条消息存在"。
#    消息不存在与不属于你，返回**完全相同**的 404 体。
# 2. **三态不能合并**：available / expired / unavailable 各有各的含义，
#    合并任意两个都会让"打不开"变成不可解释的。


# 「不存在」与「不属于你」的**唯一**文案：两条路径逐字节相同。
_PROMPT_MISSING = "消息不存在"
_PromptOwner = Annotated[AuthContext, Depends(OwnerGuard(missing_message=_PROMPT_MISSING))]


def _item_at(raw: object) -> datetime | None:
    """快照里的 ``at`` 是 ISO 字符串（JSON 里没有 datetime）。坏值按 None。"""
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=UTC)
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _snapshot_sections(payload: dict) -> list[PromptSnapshotSection]:
    """把扁平的消息列表按语义块分组（顺序与 key 都是**编译时**定的）。

    分组只做"聚合 + 排序"，不做任何推断：``key`` 缺失/不认识时落到 ``other``，
    绝不按正文猜它属于哪一块。
    """
    buckets: dict[str, list[PromptSnapshotItem]] = {}
    for raw in payload.get("messages") or []:
        if not isinstance(raw, dict):
            continue
        key = str(raw.get("key") or "other")
        if key not in KEY_LABELS:
            key = "other"
        content = str(raw.get("content") or "")
        tokens = raw.get("tokens")
        buckets.setdefault(key, []).append(
            PromptSnapshotItem(
                index=int(raw.get("index") or 0),
                role=str(raw.get("role") or ""),
                content=content,
                tokens=int(tokens) if isinstance(tokens, int) else estimate_tokens(content),
                sender=(str(raw["sender"]) if raw.get("sender") else None),
                at=_item_at(raw.get("at")),
                truncated=bool(raw.get("truncated")),
                lane=(str(raw["lane"]) if raw.get("lane") else None),
            )
        )

    order = list(KEY_ORDER) + [k for k in buckets if k not in KEY_ORDER]
    sections: list[PromptSnapshotSection] = []
    for key in order:
        items = buckets.get(key)
        if not items:
            continue
        # 组内按真实发送顺序（index）。截断后 index 会跳号——那正是"中间被
        # 丢掉了"的证据，不要重新编号把它抹平。
        items.sort(key=lambda item: item.index)
        roles = {item.role for item in items}
        sections.append(
            PromptSnapshotSection(
                key=PromptBlock(key),
                label=KEY_LABELS[key],
                # 混合角色不要挑一个代表：历史里 user/assistant 交替，
                # 挑一个会让读者以为这一段结构单一。
                role=(roles.pop() if len(roles) == 1 else "mixed"),
                tokens=sum(item.tokens for item in items),
                # 历史默认折叠：它通常是最长的一段，而且一眼看完没有意义。
                collapsed=key == "history",
                items=items,
            )
        )
    return sections


def _snapshot_tool_results(payload: dict) -> list[PromptToolResult]:
    raw_results = payload.get("tool_transcript")
    if not isinstance(raw_results, list):
        return []
    results = []
    for raw in raw_results:
        try:
            results.append(PromptToolResult.model_validate(raw))
        except ValidationError:
            continue
    return results


def _prompt_attempts(records: list[dict]) -> tuple[str, bool | None]:
    """Summarize only counts and known lane labels for the owner, never provider payloads."""
    labels = {"goals": "打算与牵挂", "evidence": "记忆线索", "knowledge": "外部资料", "core_memory": "核心记忆"}
    steps = [a for record in records for a in record.get("attempts", ()) if isinstance(a, dict)]
    notes = []
    received = []
    for i, step in enumerate(steps, 1):
        cuts = [labels[key] for key in step.get("dropped_lanes", ()) if key in labels]
        history = step.get("dropped_history_messages", 0)
        if history:
            cuts.append(f"{history} 条历史消息")
        if not step.get("called"):
            state = "未调用模型"
        elif step.get("response_received") or step.get("result") == "returned":
            state = "收到响应"
            included = step.get("evidence_included")
            received.append(included if isinstance(included, bool) else None)
        else:
            state = "未确认收到模型响应"
        if len(steps) > 1 or cuts or state != "收到响应":
            detail = "，窗口限制移除了" + "、".join(cuts) if cuts else ""
            notes.append(f"第 {i} 次尝试{state}{detail}。")
    included_state = True if any(received) else False if received and None not in received else None
    return "".join(notes), included_state


@router.get("/messages/{message_id}/prompt", response_model=PromptSnapshotOut)
async def get_message_prompt(
    message_id: str,
    auth: _PromptOwner,
    session: DbSession,
) -> PromptSnapshotOut:
    """`GET /v1/messages/{message_id}/prompt` —— 这条回复的上下文编译稿及各次调用的裁剪情况。

    只读、owner 限定。**非 owner 与不存在返回同一个 404**：两者的响应体
    完全一致，不泄露"这条消息存在但你没权限"。
    """
    message = await session.get(Message, message_id)
    if message is None:
        # 与"不属于你"共用同一条文案（见下），不要在这里泄露任何区别。
        raise not_found(_PROMPT_MISSING)
    # 归属：窗口的主人。群窗口按设计归属主人，因此群里别人发出的消息也
    # 只有主人能看到快照——提示词里包含她自己的人设与记忆，不是群成员的。
    #
    # 越权与不存在必须返回**逐字节相同**的 404：`get_window` 抛的是
    # 「会话不存在」，而下面消息不存在抛的是「消息不存在」——两条文案不统一
    # 就等于泄露"这条消息存在，只是你没权限"。所以这里自己判归属，
    # 所有失败路径共用同一个错误文案。
    window = await session.get(Window, message.window_id)
    if window is None or window.subject_id != auth.user.subject_id:
        raise not_found(_PROMPT_MISSING)

    turn_id = message.turn_id
    # 先按消息找（回填成功的那条）；找不到再按 turn 找：回填是同一事务里的
    # best-effort 旁路，失败时快照仍然存在，只是没指到这条消息。
    row: PromptSnapshot | None = (
        await session.execute(
            select(PromptSnapshot).where(PromptSnapshot.message_id == message_id)
        )
    ).scalar_one_or_none()
    if row is None and turn_id:
        row = (
            await session.execute(
                select(PromptSnapshot).where(PromptSnapshot.turn_id == turn_id)
            )
        ).scalar_one_or_none()
    if row is not None:
        captured_attempt = row.payload.get("attempt") if isinstance(row.payload, dict) else None
        if row.message_id not in {None, message_id} or (
            isinstance(captured_attempt, int) and captured_attempt != message.attempt
        ):
            row = None

    if row is None:
        # 从没存下来：捕获失败，或这条消息早于本功能。
        return PromptSnapshotOut(
            state=PromptSnapshotState.unavailable,
            message_id=message_id,
            turn_id=turn_id,
            note=(
                "这一轮没有存下提示词快照"
                "（可能是捕获失败，或这条回复早于该功能上线）"
            ),
        )

    now = datetime.now(UTC)
    expires_at = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(
        tzinfo=UTC
    )
    payload = row.payload if isinstance(row.payload, dict) else None
    scrubbed = bool(payload and payload.get("scrubbed"))
    raw_model = payload.get("model") if payload else None
    # 拿不到任何一项就整块给 null（不要回一个全是 null 的对象：前端会当成
    # "查到了模型但字段缺失"，而事实是"当时没记下来"）。
    metadata_model = (
        PromptSnapshotModel(
            provider_id=(raw_model.get("provider_id") or None),
            model_id=(raw_model.get("model_id") or None),
            profile=(raw_model.get("profile") or None),
            config_revision=(
                int(raw_model["config_revision"])
                if isinstance(raw_model.get("config_revision"), int)
                else None
            ),
            source=(raw_model.get("source") or None),
        )
        if isinstance(raw_model, dict)
        and any(raw_model.get(key) for key in ("provider_id", "model_id", "profile"))
        else None
    )

    if payload is None or scrubbed or expires_at <= now:
        return PromptSnapshotOut(
            state=PromptSnapshotState.expired,
            message_id=message_id,
            turn_id=row.turn_id,
            created_at=row.created_at,
            expires_at=row.expires_at,
            model=metadata_model,
            token_total=int((payload or {}).get("token_total") or 0),
            truncated=bool(row.truncated),
            note=(
                # 措辞要覆盖两种过期：保留期到了（正文可能还在库里，但我们
                # 不再提供）与正文已被维护任务清空。
                "这一轮的提示词快照已过保留期（7 天），正文不再提供。"
                "只保留「当时有过快照」这一事实与当时的模型信息。"
            ),
        )

    raw_context = payload.get("context")
    memory_recall = None
    note = None
    if isinstance(raw_context, dict):
        from ling.contracts.v1 import MemoryRecallDiagnostic

        records = list(await session.scalars(select(ModelCallEvidence.data).where(
            ModelCallEvidence.reference == row.turn_id, ModelCallEvidence.attempt == message.attempt,
            ModelCallEvidence.kind.in_(("reply", "combined", "group_reply")),
        ).order_by(ModelCallEvidence.created_at, ModelCallEvidence.id)))
        details, received = _prompt_attempts(records)
        note = details or None
        recall_state = raw_context.get("experience_recall")
        omitted = received is False and recall_state == "injected"
        if omitted:
            recall_state = "not_injected"
        if recall_state in {"not_extracted", "not_visible", "no_match", "not_injected", "injected", "used_source"}:
            sources = [] if omitted else raw_context.get("experience_source_ids", [])
            memory_recall = MemoryRecallDiagnostic.model_validate({
                "state": recall_state,
                "source_message_ids": [
                    source.removeprefix("message:") for source in sources
                    if isinstance(source, str) and source.startswith("message:")
                ] if isinstance(sources, list) else [],
                "expression": None if omitted else raw_context.get("experience_expression"),
            })
        if raw_context.get("experience_direct_reply") is True:
            note = "这条回复来自记忆回查，本轮没有调用生成模型。"
        status = raw_context.get("group_history_status")
        reason = {
            "verified": "仅可补查本群已核验的来源。",
            "disabled": "本轮未启用共同约定补查。",
            "unavailable": "平台未证明当前全群可读，已跳过共同约定补查。",
            "no_sources": "没有匹配的有效原消息，已跳过共同约定补查。",
            "mismatch": "群或接收账号无法核对，已跳过共同约定补查。",
            "not_checked": "本轮没有群历史证明，已跳过共同约定补查。",
        }.get(status) if isinstance(status, str) else None
        if reason:
            note = (note or "") + reason
        chosen = raw_context.get("evidence_selected")
        dropped = raw_context.get("evidence_dropped")
        if type(chosen) is int and type(dropped) is int and min(chosen, dropped) >= 0:
            note = (note or "") + f"记忆检索命中 {chosen + dropped} 条，编入本轮提示 {chosen} 条。"
            if chosen and raw_context.get("experience_direct_reply") is not True:
                note += {
                    True: "至少一次有响应的请求包含记忆线索。",
                    False: "有响应的请求均未带入记忆线索。",
                    None: "缺少记忆线索随请求发出的记录。",
                }[received]
        count = raw_context.get("group_originals_verified")
        others = raw_context.get("group_other_sources_verified")
        if type(count) is int and type(others) is int and count >= 0 and others >= 0:
            note = (note or "") + f"已核验全群可读的原件 {count} 条，涉及其他接入 {others} 个。"
    return PromptSnapshotOut(
        state=PromptSnapshotState.available,
        message_id=message_id,
        turn_id=row.turn_id,
        created_at=row.created_at,
        expires_at=row.expires_at,
        model=metadata_model,
        token_total=int(payload.get("token_total") or 0),
        truncated=bool(row.truncated or payload.get("truncated")),
        dropped_items=int(payload.get("dropped_items") or 0),
        sections=_snapshot_sections(payload),
        tool_transcript=_snapshot_tool_results(payload),
        tool_transcript_truncated=bool(payload.get("tool_transcript_truncated")),
        tool_evidence=payload.get("tool_evidence") if isinstance(payload.get("tool_evidence"), dict) else None,
        memory_recall=memory_recall,
        note=note,
    )

