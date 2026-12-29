"""媒体证据：图片/音频被看到或被推断出什么。

**唯一写入方**。两条硬规则：

> **1. 只在授权窗口被描述。**
> **2. 图像猜测不写事实。**

第 1 条的实现：记录绑定 ``window_id``，读取时窗口不匹配直接返回 ``None``
（不抛错——抛错会变成"这个 id 存不存在"的探测口）。能否描述由
``media.inbound`` 授权决定，**默认拒绝**："能看图"和"能把你发的图交给
模型描述"是两件事。

第 2 条的实现：``fact_eligible`` 是**计算属性**，不是调用方传进来的布尔。
模型生成的描述（``description_origin=model_inference``）永远为 ``False``。
这样即使将来有人写新代码，也没法"忘了检查"就把猜测当成事实——他必须
主动绕过一个叫 ``fact_eligible`` 的属性名。

为什么不复用 memory：媒体引用的生命周期（``expires_at``）比记忆短，
而且它的可信度决定它能不能进事实。混进 memory 会丢掉"这是猜的还是
看到的"这个区分。
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, and_, case, false, func, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.consent.service import ConsentService, ConsentView
from ling.infra.memory_privacy import attached_media_source, hidden_media_source
from ling.infra.models import (
    ConsentRule,
    IdempotencyKey,
    MediaEvidenceRow,
    MediaReadJob,
    Message,
    MessageAttachment,
    OneBotRecoveryInput,
    OneBotRecoveryReceiver,
    OneBotRecoveryRoute,
    Turn,
    Window,
    utcnow,
)
from ling.infra.platform_messages import PLATFORM_MESSAGE_ID_SCOPE
from ling.infra.platform_window import split_window_ref
from ling.infra.security import new_id

# 入站媒体能否被描述，取决于这个授权。默认关闭。
INBOUND_SCOPE = "media.inbound"
DESCRIPTION_DENIED = f"授权已撤销或无法核对，不能描述（scope={INBOUND_SCOPE}）"

IMAGE_KINDS = frozenset({"image", "emoji"})
KINDS = IMAGE_KINDS | {"audio", "video"}
NON_IMAGE_KINDS = tuple(sorted(KINDS - IMAGE_KINDS))

# 描述来源。只有 human 的描述可以作为事实。
ORIGIN_HUMAN = "human"
ORIGIN_MODEL = "model_inference"
SEDIMENT_SLOT = "media_watched"


def is_work_video(call_id: str) -> bool:
    from .jobs import WORK_VIDEO_PREFIX

    return call_id.startswith(WORK_VIDEO_PREFIX)


def video_result_matches(job: MediaReadJob, row: MediaEvidenceRow) -> bool:
    """Only this exact, completed read can vouch for a current video description."""
    from .jobs import video_digest

    if (
        job.state != "succeeded"
        or job.mode != "video"
        or row.kind != "video"
        or (job.actor_id, job.subject_id, job.window_id) != (row.actor_id, row.subject_id, row.window_id)
        or job.authorization_ref != f"{row.subject_id}:{row.consent_revision}"
        or job.result_ref != row.id
        or job.evidence_id != row.id
        or not row.description
        or job.cancel_requested_at
        or not job.completed_at
    ):
        return False
    if job.result_digest:
        return video_digest(row) == job.result_digest
    # Only pre-digest manual results may use completion time as evidence.
    return not is_work_video(job.call_id) and row.updated_at <= job.completed_at


async def cancel_work_video(
    session: AsyncSession, call_id: str, *, actor: str, now: datetime
) -> MediaReadJob | None:
    from .jobs import work_video

    return await work_video(session, call_id, actor=actor, now=now, cancel=True)


def readable_media_evidence(*, now: datetime) -> ColumnElement[bool]:
    owner = select(Window.subject_id).where(
        Window.id == MediaEvidenceRow.window_id,
    ).correlate(MediaEvidenceRow).scalar_subquery()
    authorizer = func.coalesce(
        MediaEvidenceRow.consent_subject_id,
        case((owner == MediaEvidenceRow.subject_id, MediaEvidenceRow.subject_id), else_=None),
    )
    grant = select(ConsentRule.id).where(
        ConsentRule.subject_id == authorizer,
        or_(ConsentRule.subject_id == MediaEvidenceRow.subject_id, ConsentRule.subject_id == owner),
        ConsentRule.scope == INBOUND_SCOPE,
        ConsentRule.granted.is_(True),
        or_(ConsentRule.valid_until.is_(None), ConsentRule.valid_until > now),
        ConsentRule.revision == MediaEvidenceRow.consent_revision,
    ).correlate(MediaEvidenceRow).exists()
    return grant & ~hidden_media_source()


def _visible_chat_message() -> ColumnElement[bool]:
    return and_(
        Message.window_id == MediaEvidenceRow.window_id,
        Message.memory_hidden_at.is_(None), Message.retracted_at.is_(None),
        Message.recalled_at.is_(None), Message.recovery_record_only.is_(False),
    )


def _attached_evidence() -> ColumnElement[bool]:
    return and_(
        Message.attachments_json.is_not(None),
        Message.attachments_json.cast(JSONB).contains(
            func.jsonb_build_array(func.jsonb_build_object("evidence_id", MediaEvidenceRow.id))
        ),
    )


async def _chat_media_time(db: AsyncSession, window_id: str):
    """取可见原件的发送时间，网页草稿按最近一次仍有效的引用，群聊按实际的入站事件。"""
    row = MediaEvidenceRow
    visible = select(Message.created_at).where(
        _visible_chat_message(), Message.role == "user",
    ).order_by(Message.sequence.desc()).limit(1).correlate(row)
    window = await db.get(Window, window_id)
    if not window or window.visibility != "group_scope" or window.channel not in {"onebot", "qqbot"}:
        sent = visible.where(_attached_evidence()).scalar_subquery()
        platform_sent = visible.where(
            Message.sender_subject_id == row.subject_id, attached_media_source(),
        ).scalar_subquery()
        return case(
            (row.dedupe_key.startswith(dedupe_key_for("pending:upload:")), sent),
            else_=func.coalesce(platform_sent, row.created_at),
        )

    from ling.settings.connector_overrides import visible_group_sender

    linked = visible.outerjoin(Turn, Turn.id == Message.turn_id).where(
        Message.sender_subject_id == row.subject_id, Message.state == "completed",
        await visible_group_sender(db, window_id),
    )
    event = or_(Turn.client_turn_id == row.source_event_id, func.concat("message:", Message.id) == row.source_event_id)
    if window.channel == "qqbot":
        # QQ 官方通道的 media_refs 没有 OneBot 附件行，按消息所属的事件校验。
        return linked.where(event).scalar_subquery()

    parts = split_window_ref(window.platform_reference)
    if not parts or parts[1] != "group" or window.archived or window.contact_unavailable:
        return linked.where(false()).scalar_subquery()
    instance, _, group_id = parts
    a, mp = MessageAttachment, IdempotencyKey
    receiver = a.platform_ref["receiver"].as_string()
    linked = linked.join(a, a.message_id == Message.id).join(
        mp, and_(mp.key == Message.id, mp.scope == PLATFORM_MESSAGE_ID_SCOPE),
    ).where(
        a.window_id == row.window_id, a.actor_id == row.actor_id, a.evidence_id == row.id, a.kind == row.kind,
        a.platform_ref["media_ref"].as_string() == row.media_ref,
        a.platform_ref["instance"].as_string() == instance,
        or_(event, row.source_event_id == func.concat(receiver, ":", mp.result_ref)),
    )
    if window.platform_account_ref:
        linked = linked.where(receiver == window.platform_account_ref)
    bound = (await db.get(OneBotRecoveryReceiver, (window.actor_id, window.origin_instance_id), populate_existing=True)
             if window.origin_instance_id else None)
    if bound:
        # 绑定接收端的群，旧账号、上一个接收周期或仅恢复的输入都不能提供上下文。
        linked = linked.where(
            func.encode(func.sha256(func.convert_to(func.concat("onebot-receiver:", receiver), "UTF8")), "hex")
            == bound.account_digest,
            select(OneBotRecoveryInput.id).join(OneBotRecoveryRoute).where(
                OneBotRecoveryRoute.actor_id == window.actor_id,
                OneBotRecoveryRoute.instance_id == window.origin_instance_id,
                OneBotRecoveryRoute.epoch == bound.epoch, OneBotRecoveryRoute.group_id == group_id,
                OneBotRecoveryInput.status == "ordinary_claimed", OneBotRecoveryInput.message_id == Message.id,
                OneBotRecoveryInput.platform_id == mp.result_ref,
            ).correlate(Message, mp).exists(),
        )
    return linked.scalar_subquery()


def material_library_scope(*, actor_id: str, subject_id: str, now: datetime) -> ColumnElement[bool]:
    owned_window = select(Window.id).where(
        Window.id == MediaEvidenceRow.window_id,
        Window.actor_id == actor_id, Window.subject_id == subject_id,
        Window.visibility.in_(("subject_private", "window_private")),
    ).correlate(MediaEvidenceRow).exists()
    return and_(
        MediaEvidenceRow.actor_id == actor_id, MediaEvidenceRow.subject_id == subject_id,
        MediaEvidenceRow.description.is_not(None), MediaEvidenceRow.describe_failed_at.is_(None),
        or_(MediaEvidenceRow.expires_at.is_(None), MediaEvidenceRow.expires_at > now),
        owned_window, readable_media_evidence(now=now),
    )


# 素材来源
ORIGIN_UPLOAD = "user_upload"
ORIGIN_CAMERA = "camera"
ORIGIN_GENERATED = "model_generated"

DEFAULT_VISIBILITY = "window_private"
CHAT_MEDIA_KINDS = frozenset({"image", "emoji", "audio", "video"})


class MediaEvidenceError(Exception):
    """记录或描述媒体证据时的业务错误。"""


def dedupe_key_for(source_event_id: str) -> str:
    """保留已在库里的短键，长引用使用固定长度的指纹。"""
    key = f"media:{source_event_id}"
    if len(key) <= 192:
        return key
    return f"media-sha256:{hashlib.sha256(source_event_id.encode()).hexdigest()}"


@dataclass(frozen=True)
class EvidenceView:
    evidence_id: str
    window_id: str
    kind: str
    media_ref: str
    origin: str
    visibility: str
    description: str | None
    description_origin: str | None
    expires_at: datetime | None
    # 登记时间与上传者。上下文里要写「阿懒 12:21 发了个视频，你还没看」——
    # 没有这两项就只能写「有个视频」，她不知道是谁发的、什么时候。
    created_at: datetime | None = None
    subject_id: str | None = None
    # 引用本身不可用的时间与原因（**永久失败终态**）。
    # 有值 = 不再进待办队列；`description` 仍为 None（没看到 ≠ 内容为空）。
    describe_failed_at: datetime | None = None
    describe_failed_reason: str | None = None
    download_failures: int = 0
    download_retry_at: datetime | None = None
    vision_failures: int = 0
    vision_retry_at: datetime | None = None

    @property
    def fact_eligible(self) -> bool:
        """这条描述能不能当作事实使用。

        **模型推断永远是猜测。** 即使描述看起来再确定，也不能变成
        "用户养了一只猫"这样的记忆。只有人给的描述才够格。
        """
        if self.description is None or not self.description.strip():
            return False
        return self.description_origin != ORIGIN_MODEL

    @property
    def needs_description(self) -> bool:
        """还该不该去描述它。

        **失败终态不算"需要描述"**：引用越界/超限/形式不支持是永久错误，
        重试同一个引用只会得到同一个结果。
        """
        return (
            self.description is None and self.describe_failed_at is None
            and self.download_failures <= len(DOWNLOAD_RETRY_DELAYS)
            and (self.download_failures == 0 or self.download_retry_at is not None)
            and self.vision_failures <= len(VISION_RETRY_DELAYS)
            and (self.vision_failures == 0 or self.vision_retry_at is not None)
        )


# Keep new work moving between automatic attempts. After the last failure,
# leave the evidence available to authorized explicit reads until its own expiry.
DOWNLOAD_RETRY_DELAYS = (timedelta(minutes=2), timedelta(minutes=10), timedelta(hours=1))
VISION_RETRY_DELAYS = DOWNLOAD_RETRY_DELAYS


def _same_source(evidence: EvidenceView) -> ColumnElement[bool]:
    """A result or a failure belongs to the item fetched, even if its row was reused."""
    row = MediaEvidenceRow
    return and_(
        row.id == evidence.evidence_id, row.window_id == evidence.window_id,
        row.media_ref == evidence.media_ref, row.kind == evidence.kind,
        row.subject_id == evidence.subject_id, row.origin == evidence.origin,
        row.visibility == evidence.visibility,
    )


def _ready_for_description(actor_id: str, exclude_kinds: Sequence[str]) -> ColumnElement[bool]:
    now = utcnow()
    row = MediaEvidenceRow
    conditions = [
        row.actor_id == actor_id, row.description.is_(None), row.describe_failed_at.is_(None),
        row.download_failures <= len(DOWNLOAD_RETRY_DELAYS),
        or_(row.download_failures == 0, row.download_retry_at <= now),
        row.vision_failures <= len(VISION_RETRY_DELAYS),
        or_(row.vision_failures == 0, row.vision_retry_at <= now),
        or_(row.expires_at.is_(None), row.expires_at > now),
        readable_media_evidence(now=now),
    ]
    if exclude_kinds:
        conditions.append(row.kind.not_in(list(exclude_kinds)))
    return and_(*conditions)


class MediaEvidenceService:
    """媒体证据的唯一写入方。"""

    def __init__(self, session: AsyncSession, *, actor_id: str) -> None:
        self._session = session
        self._actor_id = actor_id

    # ---------------------------------------------------------------- 写入

    async def record(
        self,
        *,
        subject_id: str | None,
        window_id: str,
        media_ref: str,
        kind: str = "image",
        origin: str = ORIGIN_UPLOAD,
        visibility: str = DEFAULT_VISIBILITY,
        source_event_id: str | None = None,
        dedupe_by_ref: bool = False,
        expires_at: datetime | None = None,
        consent_subjects: Sequence[str] | None = None,
    ) -> EvidenceView:
        """登记一条媒体证据。

        需要 ``media.inbound`` 授权；没有就拒绝——**不是静默忽略**。
        静默忽略会让"用户发了图但角色没反应"变成一个查不出来的怪现象。

        ``consent_subjects``：除上传者本人之外，**也**算数的授权主体。
        群聊里调用方传会话主人（``windows.subject_id``）——**主人授权一次，
        群里别人发的图也能被描述**。不传就是原来的语义：只认上传者本人。

        为什么不是"全局开关"：授权是**按人**记的（``consent_rules`` 一行一个
        subject），撤权时得知道撤的是谁的。主人授权是"我把这件事的责任揽到
        自己身上"，不是"所有人自动同意"；两者在审计上完全不同。
        """
        if kind not in KINDS:
            raise MediaEvidenceError(f"未知媒体类型: {kind}")
        if not window_id:
            raise MediaEvidenceError("媒体证据必须绑定窗口")
        if not media_ref.strip():
            raise MediaEvidenceError("media_ref 不能为空")
        if subject_id is None:
            raise MediaEvidenceError("入站媒体必须带上传者 subject_id")

        grant = await self._granted_consent([subject_id, *(consent_subjects or ())])
        if grant is None:
            raise MediaEvidenceError(
                f"未授权描述入站媒体（授权记录 scope={INBOUND_SCOPE}）"
            )

        consent_subject_id, consent = grant
        # 渠道一条消息可能有多张图。附件引用只参与去重，不属于来源事件 ID。
        identity = source_event_id or media_ref
        if dedupe_by_ref and source_event_id:
            identity = f"{source_event_id}:{media_ref}"
        key = dedupe_key_for(identity)
        # **去重必须按窗口**。原来全局按 key 查，于是两个窗口收到同一张图时，
        # 后一个窗口拿到的是**前一个窗口的** evidence——它的 window_id 对不上，
        # 描述任务按窗口取待办永远取不到，而且跨窗口引用了别人的证据。
        existing = await self._by_dedupe(key, window_id=window_id)
        if existing is not None:
            if source_event_id or (
                existing.consent_subject_id == consent_subject_id and existing.consent_revision == consent.revision
            ):
                return _view(existing)
            # A new upload can carry a new grant. Replay of a known platform event keeps its original grant.
            key = dedupe_key_for(f"{identity}:grant:{consent_subject_id}:{consent.revision}")
            existing = await self._by_dedupe(key, window_id=window_id)
            if existing is not None:
                return _view(existing)

        row = MediaEvidenceRow(
            id=new_id("media"),
            actor_id=self._actor_id,
            subject_id=subject_id,
            window_id=window_id,
            kind=kind,
            media_ref=media_ref,
            origin=origin,
            visibility=visibility,
            consent_subject_id=consent_subject_id,
            consent_revision=consent.revision,
            description=None,
            description_origin=None,
            source_event_id=source_event_id,
            dedupe_key=key,
            expires_at=expires_at,
        )
        self._session.add(row)
        await self._session.flush()
        return _view(row)

    # ------------------------------------------------------------ 授权判据

    async def _granted_consent(self, subjects: Sequence[str | None]) -> tuple[str, ConsentView] | None:
        """这些主体里**第一个**已授权的授权记录；一个都没有就返回 ``None``。

        顺序即优先级：发言人本人（最具体）在前，会话主人在后。返回整条
        记录而不只是布尔，是因为调用方要拿它记 ``consent_revision``——
        必须记**实际生效的那一条**，否则撤权审计时会指到另一个人的授权上。
        """
        service = ConsentService(self._session)
        seen: set[str] = set()
        for subject in subjects:
            if not subject or subject in seen:
                continue
            seen.add(subject)
            consent = await service.get(subject, INBOUND_SCOPE)
            if consent.granted and (consent.valid_until is None or consent.valid_until > utcnow()):
                return subject, consent
        return None

    async def _window_owner(self, window_id: str) -> str | None:
        """窗口主人（群窗口的 ``windows.subject_id`` 就是主人，不是发言人）。"""
        window = await self._session.get(Window, window_id)
        return getattr(window, "subject_id", None)

    async def describe(
        self,
        evidence_id: str,
        *,
        window_id: str,
        description: str,
        description_origin: str = ORIGIN_MODEL,
        only_if_missing: bool = False,
        expected: EvidenceView | None = None,
    ) -> EvidenceView:
        """给一条证据写描述。

        窗口不匹配按"不存在"处理（返回错误而不是泄漏存在性）。
        授权在描述时**重新检查**——中途撤权后不能再描述新内容。

        授权主体与登记时同一套规则：上传者本人，**或**这个窗口的主人。
        只在 ``record`` 那一步放宽是不够的：描述发生在 worker 里，那边
        从来拿不到"发言人是谁以外的上下文"，只认上传者本人的话，
        主人授权过的群图仍然会在描述这一步被拒——等于没修。
        """
        # Refresh and lock at write time, after the network and model calls.
        row = await self._require(
            evidence_id, window_id, for_update=only_if_missing, expected=expected,
        )
        consent_subject_id, consent = await self._description_consent(row, window_id)

        text = description.strip()
        if not text:
            raise MediaEvidenceError("描述不能为空")
        if only_if_missing and row.description is not None:
            return _view(row)

        row.description = text
        row.description_origin = description_origin
        row.consent_subject_id = consent_subject_id
        row.consent_revision = consent.revision
        # 描述成功 = 之前那个"引用不可用"的终态不再成立（比如文件后来补上了）
        row.describe_failed_at = None
        row.describe_failed_reason = None
        row.download_failures = 0
        row.download_retry_at = None
        row.vision_failures = 0
        row.vision_retry_at = None
        row.updated_at = utcnow()
        await self._session.flush()
        return _view(row)

    async def ensure_description_authorized(
        self, evidence_id: str, *, window_id: str, expected: EvidenceView | None = None,
    ) -> tuple[str, int]:
        """确认当前入站授权，返回本次实际使用的授权主体和修订号。"""
        row = await self._require(evidence_id, window_id, expected=expected)
        subject, consent = await self._description_consent(row, window_id)
        return subject, consent.revision

    async def _description_consent(
        self, row: MediaEvidenceRow, window_id: str,
    ) -> tuple[str, ConsentView]:
        if row.subject_id is None:
            raise MediaEvidenceError("证据没有上传者，无法校验授权")
        hidden = await self._session.scalar(select(MediaEvidenceRow.id).where(
            MediaEvidenceRow.id == row.id, hidden_media_source(),
        ))
        owner = await self._window_owner(window_id)
        authorizer = row.consent_subject_id or (row.subject_id if row.subject_id == owner else None)
        if hidden is None and authorizer is not None and authorizer in {row.subject_id, owner}:
            grant = await self._granted_consent([authorizer])
            if grant and grant[1].revision == row.consent_revision:
                return grant
        if hidden is None and row.consent_revision == 0 and row.description is None:
            # Older, never-described rows may receive their first grant during an explicit read.
            grant = await self._granted_consent([row.subject_id, owner])
            if grant:
                return grant
        raise MediaEvidenceError(DESCRIPTION_DENIED)

    async def defer_download(self, evidence: EvidenceView) -> datetime | None:
        return await self._defer(evidence, vision=False)

    async def defer_vision(self, evidence: EvidenceView) -> datetime | None:
        return await self._defer(evidence, vision=True)

    async def _defer(self, evidence: EvidenceView, *, vision: bool) -> datetime | None:
        """Advance only the pending version that failed, never a later result."""
        row = MediaEvidenceRow
        attempt = evidence.vision_failures if vision else evidence.download_failures
        delays = VISION_RETRY_DELAYS if vision else DOWNLOAD_RETRY_DELAYS
        if attempt > len(delays):
            return None
        now = utcnow()
        due = now + delays[attempt] if attempt < len(delays) else None
        if due and evidence.expires_at and due >= evidence.expires_at:
            due = None
        failures = row.vision_failures if vision else row.download_failures
        retry_at = row.vision_retry_at if vision else row.download_retry_at
        return await self._session.scalar(
            update(row).where(
                _same_source(evidence), row.actor_id == self._actor_id,
                row.download_failures == evidence.download_failures,
                row.vision_failures == evidence.vision_failures,
                row.description.is_(None), row.describe_failed_at.is_(None),
            ).values({failures: attempt + 1, retry_at: due, row.updated_at: now})
            .returning(retry_at)
        )

    async def mark_describe_failed(
        self, evidence_id: str, *, window_id: str, reason: str, expected: EvidenceView | None = None,
    ) -> EvidenceView:
        """把一条证据标成**描述永久失败**（引用越界/超限/形式不支持）。

        ## 为什么必须落库

        `MediaDescribeError.retriable` 原来没有任何读者：`pending()` 只按
        `description IS NULL` 过滤。于是永久错误每一轮都被重新捞出来重试，
        永远重试不完，日志里一条"下载失败"重复到把真问题淹掉。

        终态写进 `describe_failed_at` 之后，`pending()` 会把这类行排除，
        循环真的停下来。**不写进 `description`**：那会把"没看到"伪装成
        "看到了但没内容"，污染证据、也让 `fact_eligible` 误判。

        只由永久错误调用。下载暂时失败另行安排重试。
        """
        # An explicit read may have completed while a background fetch was in flight.
        row = MediaEvidenceRow
        now = utcnow()
        failed = await self._session.scalar(
            update(row).where(
                row.id == evidence_id, row.actor_id == self._actor_id, row.window_id == window_id,
                *([_same_source(expected)] if expected is not None else []),
                row.description.is_(None), row.describe_failed_at.is_(None),
                or_(row.expires_at.is_(None), row.expires_at > now),
            ).values(download_retry_at=None, vision_retry_at=None, describe_failed_at=now,
                     describe_failed_reason=reason.strip()[:200], updated_at=now)
            .returning(row).execution_options(populate_existing=True, synchronize_session=False)
        )
        if failed is None:
            raise MediaEvidenceError("媒体证据已处理或不再可用")
        return _view(failed)

    # ---------------------------------------------------------------- 读取

    async def video_reference_ids(self, *, window_id: str) -> list[str]:
        """显式短号查询的候选只含本窗口有效期内的视频 ID。"""
        ids = await self._session.scalars(select(MediaEvidenceRow.id).where(
            MediaEvidenceRow.actor_id == self._actor_id,
            MediaEvidenceRow.window_id == window_id,
            MediaEvidenceRow.kind == "video",
            or_(MediaEvidenceRow.description.is_(None), MediaEvidenceRow.describe_failed_at.is_(None)),
            or_(MediaEvidenceRow.expires_at.is_(None), MediaEvidenceRow.expires_at > utcnow()),
            ~hidden_media_source(),
        ))
        return list(ids)

    async def get(
        self, evidence_id: str, *, window_id: str, require_authorization: bool = False,
    ) -> EvidenceView | None:
        """按窗口、安全保留期及来源状态读取证据。

        显式使用缓存描述时要求当前授权，以同一条查询过滤并读取正文。
        """
        now = utcnow()
        available = readable_media_evidence(now=now) if require_authorization else ~hidden_media_source()
        row = await self._session.scalar(select(MediaEvidenceRow).where(
            MediaEvidenceRow.id == evidence_id, MediaEvidenceRow.actor_id == self._actor_id,
            MediaEvidenceRow.window_id == window_id, available,
            or_(MediaEvidenceRow.expires_at.is_(None), MediaEvidenceRow.expires_at > now),
        ).execution_options(populate_existing=True))
        return _view(row) if row is not None else None

    async def library_material(self, evidence_id: str, *, subject_id: str) -> EvidenceView | None:
        row = await self._session.scalar(select(MediaEvidenceRow).where(
            MediaEvidenceRow.id == evidence_id,
            material_library_scope(actor_id=self._actor_id, subject_id=subject_id, now=utcnow()),
        ))
        return _view(row) if row is not None else None

    async def pending(
        self,
        *,
        window_id: str,
        limit: int = 20,
        exclude_kinds: Sequence[str] = (),
    ) -> list[EvidenceView]:
        """当前窗口里**还没描述**且在有效期内的证据。给描述任务用。

        **排除已标成永久失败的行**（`describe_failed_at` 非空）：引用越界/
        超限/形式不支持不会自己变好，每轮重新捞出来重试就是无限重试。
        暂时下载失败的行只在到期且仍有自动尝试次数时入选。

        ``exclude_kinds``：**视频必须被排除**。视频只在"她主动说要看"时
        才读（见 ``domains/media/video.py``）——自动描述会把群里每一段
        视频都送进视频模型，那是白烧 token，而且她当时可能根本用不上。
        """
        rows = await self._session.scalars(
            select(MediaEvidenceRow).where(
                MediaEvidenceRow.window_id == window_id,
                _ready_for_description(self._actor_id, exclude_kinds),
            ).order_by(
                func.greatest(MediaEvidenceRow.download_retry_at, MediaEvidenceRow.vision_retry_at,
                              MediaEvidenceRow.created_at),
                MediaEvidenceRow.created_at, MediaEvidenceRow.id,
            ).limit(limit)
        )
        return [_view(row) for row in rows if not _expired(row)]

    async def chat_turns(
        self, *, window_id: str, current_turn_id: str | None, evidence_ids: Sequence[str],
    ) -> dict[str, bool]:
        """True for this input, False for earlier inputs. No entry means no verified link."""
        if not current_turn_id or not evidence_ids:
            return {}
        row = MediaEvidenceRow
        first = select(func.min(Message.sequence)).where(
            Message.window_id == window_id, Message.turn_id == current_turn_id, Message.role == "user",
        ).correlate(None).scalar_subquery()
        attachment = attached_media_source()
        current = Message.turn_id == current_turn_id
        matches = await self._session.execute(
            select(row.id, func.bool_or(current)).join_from(row, Message, _visible_chat_message())
            .outerjoin(Turn, Turn.id == Message.turn_id)
            .where(
                row.actor_id == self._actor_id, row.window_id == window_id, row.id.in_(evidence_ids),
                Message.role == "user", or_(current, Message.sequence < first),
                or_(
                    _attached_evidence(), attachment,
                    and_(Message.sender_subject_id == row.subject_id, or_(
                        func.concat("message:", Message.id) == row.source_event_id,
                        Turn.client_turn_id == row.source_event_id,
                    )),
                ),
            )
            .group_by(row.id)
        )
        return {eid: bool(in_turn) for eid, in_turn in matches}

    async def turn_attachments(self, window_id: str, turn_id: str | None) -> list[str]:
        """Input order comes from the submitted message, not the upload or description time."""
        if not turn_id:
            return []
        rows = await self._session.execute(
            select(Message.attachments_json, MessageAttachment.evidence_id)
            .outerjoin(MessageAttachment, and_(
                MessageAttachment.message_id == Message.id, MessageAttachment.window_id == window_id,
                MessageAttachment.actor_id == self._actor_id, MessageAttachment.evidence_id.is_not(None),
            ))
            .where(
                Message.turn_id == turn_id, Message.window_id == window_id, Message.role == "user",
                Message.memory_hidden_at.is_(None), Message.retracted_at.is_(None),
                Message.recalled_at.is_(None), Message.recovery_record_only.is_(False),
            )
            .order_by(Message.sequence, MessageAttachment.ordinal)
        )
        keys: dict[str, None] = {}
        for attachments, key in rows:
            for item in attachments or ():
                if isinstance(item, dict) and isinstance(eid := item.get("evidence_id"), str):
                    keys[eid] = None
            if key:
                keys[key] = None
        return list(keys)

    async def _chat_media(
        self, window_id: str, *, described: bool, limit: int, attached: Sequence[str],
    ) -> list[EvidenceView]:
        """Apply the same consent and visibility checks to inputs and historical context."""
        row = MediaEvidenceRow
        sent_at = (await _chat_media_time(self._session, window_id)).label("sent_at")
        now = utcnow()
        statement = select(row, sent_at).where(
            row.actor_id == self._actor_id, row.window_id == window_id,
            or_(row.expires_at.is_(None), row.expires_at > now),
            readable_media_evidence(now=now), sent_at.is_not(None),
        )
        if described:
            statement = statement.where(row.description.is_not(None), row.describe_failed_at.is_(None))
        else:
            statement = statement.where(row.kind == "video", row.description.is_(None))
        if attached:
            statement = statement.order_by(row.id.in_(attached).desc())
        statement = statement.order_by(sent_at.desc() if described else sent_at, row.id)
        rows = await self._session.execute(statement.limit(limit + len(attached)))
        current: dict[str, EvidenceView] = {}
        history: list[EvidenceView] = []
        for evidence, at in rows:
            if _expired(evidence):
                continue
            item = replace(_view(evidence), created_at=at)
            if item.evidence_id in attached:
                current[item.evidence_id] = item
            elif len(history) < limit:
                history.append(item)
        return [current[key] for key in attached if key in current] + history

    async def described_in_window(
        self, *, window_id: str, limit: int = 5, attached: Sequence[str] = (),
    ) -> list[EvidenceView]:
        """本轮已描述的附件，随后是最近的历史描述。推断须按 description_origin 标注。"""
        return await self._chat_media(window_id, described=True, limit=limit, attached=attached)

    async def undescribed_videos(
        self, *, window_id: str, limit: int = 5, attached: Sequence[str] = (),
    ) -> list[EvidenceView]:
        """本轮尚未观看的视频，随后按时间从早到晚列出历史待看视频。"""
        return await self._chat_media(window_id, described=False, limit=limit, attached=attached)

    async def windows_with_pending(
        self, *, limit: int = 20, exclude_kinds: Sequence[str] = ()
    ) -> list[str]:
        """有未描述证据的窗口列表。

        后台任务按窗口跑（``pending`` 是按窗口设计的，因为描述要绑定上下文），
        所以需要一个"哪些窗口有活"的入口。按最早证据的先后排，
        避免新窗口一直压着旧窗口饿死。

        **与 ``pending`` 保持同一套过滤**（排除已标成永久失败的行）：
        两处不一致的话，一个只剩永久失败证据的窗口会每轮都被列出来，
        `describe_pending` 又捞不到东西——空转，而且日志里看不出原因。
        """
        row = MediaEvidenceRow
        ready = func.greatest(row.download_retry_at, row.vision_retry_at, row.created_at)
        windows = await self._session.scalars(
            select(row.window_id).where(_ready_for_description(self._actor_id, exclude_kinds))
            .group_by(row.window_id).order_by(func.min(ready), row.window_id).limit(limit)
        )
        return list(windows)

    async def fact_descriptions(self, *, window_id: str) -> list[str]:
        """可以当事实用的描述。

        **只有 human 描述会出现在这里。** 模型推断虽然可能更详细，
        但它只是猜测，不能进事实——这条规则集中在一处，别处不必再判。
        """
        rows = (
            (
                await self._session.execute(
                    select(MediaEvidenceRow).where(
                        MediaEvidenceRow.actor_id == self._actor_id,
                        MediaEvidenceRow.window_id == window_id,
                        MediaEvidenceRow.describe_failed_at.is_(None),
                        readable_media_evidence(now=utcnow()),
                    )
                )
            )
            .scalars()
            .all()
        )
        return [
            view.description
            for view in (_view(row) for row in rows if not _expired(row))
            if view.fact_eligible and view.description
        ]

    # ---------------------------------------------------------------- 内部

    async def _load(self, evidence_id: str) -> MediaEvidenceRow | None:
        row = await self._session.get(MediaEvidenceRow, evidence_id)
        if row is None or row.actor_id != self._actor_id:
            return None
        return row

    async def _require(
        self, evidence_id: str, window_id: str, *, for_update: bool = False,
        expected: EvidenceView | None = None,
    ) -> MediaEvidenceRow:
        if for_update or expected is not None:
            query = select(MediaEvidenceRow).where(
                MediaEvidenceRow.id == evidence_id, MediaEvidenceRow.actor_id == self._actor_id,
                MediaEvidenceRow.window_id == window_id,
            )
            if expected is not None:
                query = query.where(_same_source(expected))
            if for_update:
                query = query.with_for_update()
            row = await self._session.scalar(query.execution_options(populate_existing=True))
        else:
            row = await self._load(evidence_id)
        # 存在但属于别的窗口：对调用方表现成"不存在"，不泄漏
        if row is None or row.window_id != window_id:
            raise MediaEvidenceError("媒体证据不存在")
        if _expired(row):
            raise MediaEvidenceError("媒体证据已过期")
        return row

    async def _by_dedupe(
        self, key: str, *, window_id: str | None = None
    ) -> MediaEvidenceRow | None:
        """按去重键找已登记的同类证据。

        ``window_id`` 给了就**限定在这个窗口内**：同一张图在两个窗口里是
        两条独立证据（各自的描述、各自的有效期），不能互相顶替。
        """
        stmt = select(MediaEvidenceRow).where(MediaEvidenceRow.dedupe_key == key)
        if window_id is not None:
            stmt = stmt.where(MediaEvidenceRow.window_id == window_id)
        return (await self._session.execute(stmt)).scalar_one_or_none()


def _expired(row: MediaEvidenceRow, *, now: datetime | None = None) -> bool:
    if row.expires_at is None:
        return False
    return row.expires_at <= (now or utcnow())


def _view(row: MediaEvidenceRow) -> EvidenceView:
    return EvidenceView(
        evidence_id=row.id,
        window_id=row.window_id,
        kind=row.kind,
        media_ref=row.media_ref,
        origin=row.origin,
        visibility=row.visibility,
        description=row.description,
        description_origin=row.description_origin,
        expires_at=row.expires_at,
        created_at=row.created_at,
        subject_id=row.subject_id,
        describe_failed_at=row.describe_failed_at,
        describe_failed_reason=row.describe_failed_reason,
        download_failures=row.download_failures,
        download_retry_at=row.download_retry_at,
        vision_failures=row.vision_failures,
        vision_retry_at=row.vision_retry_at,
    )


__all__ = [
    "INBOUND_SCOPE",
    "KINDS",
    "ORIGIN_HUMAN",
    "ORIGIN_MODEL",
    "EvidenceView",
    "MediaEvidenceError",
    "MediaEvidenceService",
    "dedupe_key_for",
]
