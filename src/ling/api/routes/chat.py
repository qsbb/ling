"""聊天路由：发送（SSE 流式）、停止、重试。

关键语义（docs/API-WEB-V1.md §3）：
- ``client_turn_id`` 是幂等键；重复提交返回既有轮次状态，不重复扣费。
- 失败/停止后已交付文本保留，但状态明确标记，前端不得当作完整回复。
- 只有 ``failed`` / ``stopped`` 的轮次可以重试。

连接生命周期：轮次任务持有自己的数据库会话；客户端断线时后台任务继续跑完并落库，
前端重连后从 ``GET /messages`` 取回权威结果。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, File, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ling.api.deps import (
    ConfigDep,
    ConversationDep,
    CurrentAuth,
    DbSession,
    RouterDep,
    SettingsDep,
)
from ling.api.error_handlers import PublicValidationError
from ling.api.errors import LingError, not_found
from ling.api.web_chat_media import MAX_UPLOAD_BYTES, VIDEO_SUFFIXES, original_loader, sniff_upload
from ling.application import chat_input
from ling.application.chat_input import (
    evaluate_turn_decision as _evaluate_turn_decision,
)
from ling.application.chat_input import (
    group_turn_budget as _group_turn_budget,  # noqa: F401 - 兼容原预算查询入口
)
from ling.application.chat_input import (
    includes_turn_text,
    mark_group_turn,
    replay_decision,
    turn_events,
)
from ling.application.chat_input import (
    refresh_config_if_stale as _refresh_config_if_stale,
)
from ling.contracts.turns import (
    RESUME_STREAM,
    ResumeData,
    ResumeDelta,
    StopReceipt,
    TurnDeferred,
    TurnFinished,
    TurnResumed,
    TurnSnapshot,
)
from ling.contracts.v1 import ErrorCode, ErrorResponse, IdStr, MediaReadJobOut, TurnState
from ling.domains.conversation.service import ReplyReference
from ling.infra.models import Message, Window
from ling.kernel.turn import TurnCoordinator
from ling.ops.diagnostics import turn_failure_text

logger = logging.getLogger("ling.api.chat")

router = APIRouter(tags=["chat"])

SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


class SendTurnBody(BaseModel):
    voice_call: bool = False
    client_turn_id: str = Field(min_length=1, max_length=128)
    text: str = Field(default="", max_length=8000)
    reply_to_message_id: IdStr | None = None
    attachment_evidence_ids: list[IdStr] = Field(default_factory=list, max_length=9)
    video_observation_id: IdStr | None = None
    sticker_id: IdStr | None = None

    @model_validator(mode="after")
    def _require_content(self) -> SendTurnBody:
        if (
            not self.text.strip()
            and not self.attachment_evidence_ids
            and not self.sticker_id
        ):
            raise PublicValidationError("text", "消息不能为空")
        return self


def _turn_failure(code: object, retriable: bool, diagnostic: object = None) -> dict:
    # Provider messages, tool arguments and exception detail never belong on the chat wire.
    try:
        public_code = ErrorCode(code) if isinstance(code, str) else ErrorCode.internal
    except ValueError:
        public_code = ErrorCode.internal
    return {
        "code": public_code.value, "message": turn_failure_text(public_code, diagnostic),
        "retriable": retriable,
    }


def _sse(event: str, data: dict) -> bytes:
    if event == "turn.failed" and isinstance(data.get("error"), dict):
        error = data["error"]
        data = {**data, "error": _turn_failure(
            error.get("code"), error.get("retriable") is True, error.get("diagnostic_code"),
        )}
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


#: 音色参考音频的**唯一**字节上限。
#:
#: 两个端点共用一个常量，因为**四处**必须同时成立，否则表现成"上传说成功、
#: 真到合成时静默降级发文字"：
#:
#: 1. 上传端点 `POST /settings/speech/voice-reference`（`settings.py`）；
#: 2. `worker._load_reference_audio`（读端，超限直接降级）；
#: 3. `models/mimo_tts.MAX_VOICE_BYTES`（适配器，data URL 会膨胀 4/3）；
#: 4. 客户端（设置页的提示文案）。
#:
#: 读端那一份仍在 `worker.py` 模块顶部：那里不能 import 本模块——`api` 是上层，
#: `worker` 拉它会把 HTTP 栈带进 worker 进程。所以两处相等这件事由
#: `tests/unit/test_speech_voice_config.py::test_upload_voice_size_limit_matches_read_side`
#: 盯着。
MAX_VOICE_BYTES = 10 * 1024 * 1024

#: 参考音频允许的容器 → MIME。**取内容嗅探的结果，不看客户端 ``content_type``**。
#:
#: 条目来自 `models/mimo_tts._MIME_BY_CONTAINER`（那家 voiceclone 接口真能吃的
#: 容器），而不是 `domains/media/assets._FORMAT_MIME`——后者是 TTS **产物**的格式
#: 表，含 silk/amr 这类入站参考素材用不上的项。
#:
#: 不收裸 PCM：`sniff_container` 对 PCM 只有启发式判断，一份 10MB 无头字节与
#: "上传了别的东西"无法可靠区分——宁可在入口拒绝，也不要在合成时表现为噪音。
VOICE_MIME_BY_CONTAINER: dict[str, str] = {
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "flac": "audio/flac",
    "ogg": "audio/ogg",
    "m4a": "audio/mp4",
}

_IMAGE_MIME = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}

_IMAGE_SUFFIX_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _mime_from_media_ref(media_ref: str) -> str | None:
    ref = (media_ref or "").strip()
    if not ref.startswith("file:"):
        return None
    suffix = Path(ref[len("file:") :]).suffix.lower()
    return _IMAGE_SUFFIX_MIME.get(suffix) or next((mime for mime, ext in VIDEO_SUFFIXES.items() if ext == suffix), None)


@router.post("/sessions/{session_id}/media")
async def upload_media(
    session_id: str,
    request: Request,
    auth: CurrentAuth,
    session: DbSession,
    settings: SettingsDep,
    upload: UploadFile = File(...),
) -> dict:
    """上传当前消息的图片或视频，返回可在发消息时引用的 evidence id。"""
    from ling.domains.conversation.service import ConversationService
    from ling.domains.media.service import MediaEvidenceService

    mime = (upload.content_type or "").split(";")[0].strip().lower()
    suffixes = {**_IMAGE_MIME, **VIDEO_SUFFIXES}
    if mime not in suffixes:
        raise LingError(
            ErrorCode.invalid_request,
            f"只支持图片（PNG/JPEG/WebP/GIF）或视频（MP4/WebM），收到 {mime or '未知类型'}",
            status_code=422,
        )
    data = await upload.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise LingError(
            ErrorCode.invalid_request,
            f"附件超过 {MAX_UPLOAD_BYTES // (1024 * 1024)}MB",
            status_code=422,
        )
    if not data:
        raise LingError(ErrorCode.invalid_request, "上传内容为空", status_code=422)

    if sniff_upload(data) != mime:
        raise LingError(ErrorCode.invalid_request, "文件内容与声明的图片或视频格式不符", status_code=422)
    kind = mime.split("/", 1)[0]

    conversation = ConversationService(session, actor_id=settings.actor_id)
    # Upload can schedule a model read. Receive-only archives are not upload targets.
    window = await conversation.get_window(session_id, subject_id=auth.user.subject_id)
    if window is None:
        raise LingError(ErrorCode.not_found, "会话不存在", status_code=404)

    if kind == "video" and window.channel != "web":
        raise LingError(ErrorCode.invalid_request, "此平台会话暂不支持上传视频", status_code=422)

    media_dir = settings.data_dir.resolve() / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    # 用 evidence id 当文件名：不信任客户端给的文件名（路径穿越）
    from ling.domains.media.service import MediaEvidenceError

    try:
        evidence = await MediaEvidenceService(
            session, actor_id=settings.actor_id
        ).record(
            subject_id=auth.user.subject_id,
            window_id=session_id,
            # 占位 ref **必须带内容指纹**：去重键由它算出，写成固定字符串的话
            # 从第二张图起会被判成"已登记"，直接返回**第一张图**的证据——
            # 消息里引用的就不是用户刚发的那张。
            media_ref=f"pending:upload:{hashlib.sha256(data).hexdigest()[:32]}",
            kind=kind,
        )
    except MediaEvidenceError as exc:
        # 入站媒体要有 `media.inbound` 授权。这是隐私门，不能绕过；
        # 但**必须给人可执行的下一步**，而不是一个 500。
        raise LingError(
            ErrorCode.forbidden,
            f"{exc}。请先在「授权」页允许「接收媒体」（scope=media.inbound）",
            status_code=403,
        ) from exc
    path = media_dir / f"{evidence.evidence_id}{suffixes[mime]}"
    path.write_bytes(data)
    # 文件名用 evidence id 生成，所以只能先 record 拿到 id 再回填 ref。
    # 不接受客户端文件名：那是一条路径穿越入口。
    from ling.infra.models import MediaEvidenceRow

    row = await session.get(MediaEvidenceRow, evidence.evidence_id)
    if row is not None:
        row.media_ref = f"file:{path}"
        await session.flush()
    await session.commit()
    return {
        "evidence_id": evidence.evidence_id,
        "kind": kind,
        "mime": mime,
        "bytes": len(data),
        "preview_url": f"/v1/sessions/{session_id}/media/{evidence.evidence_id}/preview" if kind == "image" else None,
        "note": "发送消息时通过 attachment_evidence_ids 引用此附件。",
    }


# ------------------------------------------------------------------ 视频后台取证作业
#
# 裁决 `docs/ASYNC-TOOL-DECISION.md` §3 第 1 步：**显式**的后台入口。
#
# 三条纪律，写在这里是因为它们决定了下面每一行的形状：
#
# 1. **不从自然语言猜"用户愿不愿意等"**。只有这个端点被真的调用才算授权了
#    一次后台读取。正文非空也不构成理由——"她说了一句话"和"她这句话跟视频
#    有关"是两件事。
# 2. **不改**现有 `<<看视频>>` 同步路径。那条路是"她在这一轮里等"，这个端点
#    是"安排到后台读"，两条互不影响。
# 3. **入队不等于读到结果**。202 的 `note` 只能是"已安排，尚未读到结果"，
#    绝不承诺"稍后告诉你"（裁决 §4 明确不做结果通知）。


class CreateReadJobBody(BaseModel):
    """`POST .../media/{evidence_id}/read-jobs` 的请求体。

    ## 为什么 `feedback_mode` 必须显式给 `evidence_only`

    它是"这个作业允不允许主动补话"的开关，而首期裁决**只允许**产出证据。
    做成默认值（`= "evidence_only"`）会让"少写一个字段"和"明确表示只写证据"
    变成同一件事，将来放开主动补话时，一批老客户端会**静默**升级成"会说话"。
    所以它是必填且只接受一个值：多一个值就是 422，逼迫调用方在升级时显式选择。

    ## 为什么 `request_key` 必填

    后台作业要能承受"用户双击了两次""前端重试了"。幂等键不能由服务端凭空
    生成（每次生成一个新 id 就永远不会幂等），必须调用方给。必填也避免了
    "有的请求带、有的不带"那种半幂等的状态。
    """

    model_config = ConfigDict(extra="forbid")

    #: 首期唯一合法值。放开时**必须**同时改 `domains/media/jobs.py` 与读侧。
    feedback_mode: Literal["evidence_only"]
    #: 调用方的幂等键。同一个人同一窗口同一个键 → 同一个作业。
    request_key: str = Field(min_length=1, max_length=128)

    @model_validator(mode="before")
    @classmethod
    def _explain_missing_fields(cls, data: object) -> object:
        """缺字段时给一句能指路的话。

        pydantic 的原话是 "Field required"，而这条链路上真正的坑是"以为不写
        feedback_mode 就等于 evidence_only"。所以要明说它是**必填**。

        多余字段在 ``extra="forbid"`` 里已经 422 掉了（例如客户端按旧文档传
        ``wait=true``），这里只补缺字段的解释。
        """
        if isinstance(data, dict) and "feedback_mode" not in data:
            raise PublicValidationError(
                "feedback_mode",
                "feedback_mode 必填，首期只接受 evidence_only"
                "（这个入口只写证据，不主动补话；不写不等于默认）"
            )
        return data


#: 状态 → 人话。**唯一**的措辞来源：接口、测试、日志都从这里取。
#:
#: 三条硬纪律（裁决 §5 第 7 条）：
#: - 非终态只能说"已安排/正在读"，**不许**说"看到了"；
#: - `unknown` 必须说"不确定"，因为模型可能已经调用过、只是结果没落库——
#:   说成失败会让人以为可以安全重试，而重试可能第二次收费；
#: - 失败类要给出**下一步**（"可以再试一次"），不要只丢一个状态词。
READ_JOB_NOTES: dict[str, str] = {
    "pending": "已安排，尚未读到结果",
    "running": "正在读这个视频，还没读到结果",
    "succeeded": "读完了，结果已存为这条视频的内容",
    "failed": "这次没读成（可以再试一次）",
    "timeout": "读取超时，没读完（可以再试一次）",
    "unknown": "不确定读到没有：读取过程被中断，结果没存下来",
    "cancelled": "已取消，没有读",
    "expired": "排太久了，已失效（可以再试一次）",
    "budget_denied": "这次额度不够，没有读",
}


def _read_job_note(state: str) -> str:
    """状态 → 人话。未知状态给"不知道"，**不猜**成功。"""
    return READ_JOB_NOTES.get(state, "状态未知")


def _read_job_view(row: object) -> dict:
    """`MediaReadJob` → 响应体（`MediaReadJobOut` 的字段集）。

    ## 为什么 `note` 由服务端映射

    文案是**判定的一部分**：`pending` 说成"已安排"、`unknown` 说成"不确定"，
    这些区分如果交给前端拼，各家会拼出不同的意思，而 `unknown` 被拼成"失败"
    就会诱导用户在不该重试的时候重试（重复收费）。所以文案只有一个来源。
    """
    state = str(getattr(row, "state", ""))
    return {
        "call_id": str(getattr(row, "call_id", "")),
        "window_id": str(getattr(row, "window_id", "")),
        "evidence_id": str(getattr(row, "evidence_id", "")),
        "state": state,
        "note": _read_job_note(state),
        "error_code": getattr(row, "error_code", None),
        "result_ref": getattr(row, "result_ref", None),
        "requested_at": getattr(row, "requested_at", None),
        "started_at": getattr(row, "started_at", None),
        "completed_at": getattr(row, "completed_at", None),
        "deadline": getattr(row, "deadline", None),
        "cancel_requested_at": getattr(row, "cancel_requested_at", None),
        "feedback_mode": str(getattr(row, "feedback_mode", "") or "evidence_only"),
    }


async def _media_authorization_ref(
    session: AsyncSession,
    *,
    subject_id: str | None,
    window_id: str,
) -> str | None:
    """登记时生效的那条 `media.inbound` 授权修订，形如 ``subject:revision``。

    ## 为什么复用 `MediaEvidenceService` 的判据而不另写

    媒体授权有**两个**可能的主体：上传者本人，**或**这个窗口的主人
    （群聊里主人授权一次，别人发的图也能被描述）。这套规则写在
    `MediaEvidenceService._granted_consent` 里，顺序即优先级。这里再写一遍
    必然走散——而"哪一条判松了"是最难发现的错。

    所以直接调它（同一套 `ConsentService.get(subject, "media.inbound")` 循环），
    拿到的整条 `ConsentView` 既回答"能不能读"，又给出**应该记哪一条**的
    `revision`（撤权审计时要指回具体的人）。
    """
    from ling.domains.consent.service import ConsentService
    from ling.domains.media.service import INBOUND_SCOPE

    window = await session.get(Window, window_id)
    owner = getattr(window, "subject_id", None)
    seen: set[str] = set()
    for candidate in (subject_id, owner):
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        consent = await ConsentService(session).get(candidate, INBOUND_SCOPE)
        if consent.granted:
            return f"{candidate}:{consent.revision}"
    return None


async def _require_read_job_scope(
    row: object, *, window_id: str
) -> None:
    """作业必须在**这个窗口**里。跨窗口一律按"不存在"处理。

    「不存在」而不是 403：403 等于告诉调用方"这个 id 存在但你无权看"，
    那是一个探测口（可以拿它枚举别人有哪些作业）。
    """
    if str(getattr(row, "window_id", "")) != window_id:
        raise LingError(ErrorCode.not_found, "没有这个读取作业", status_code=404)


@router.post(
    "/sessions/{session_id}/media/{evidence_id}/read-jobs",
    response_model=MediaReadJobOut,
    status_code=202,
)
async def create_media_read_job(
    session_id: str,
    evidence_id: str,
    body: CreateReadJobBody,
    auth: CurrentAuth,
    session: DbSession,
    settings: SettingsDep,
) -> dict:
    """安排一次**后台**视频读取；202 表示"已安排"，不表示"读到了"。

    ## 顺序（每一步都必须在前一步之后）

    1. **窗口归属**：会话必须是当前登录者的。否则 404（不泄露存在性）。
    2. **证据必须是本窗口的已存在视频**：不是视频 → 422（"这个入口只读视频"，
       图片/音频走既有的自动描述）；不存在/跨窗口/已过期 → 404。
    3. **媒体授权**：复用 `MediaEvidenceService` 的判据（上传者本人或窗口主人
       的 `media.inbound`）。没有 → 403，并给出可执行的下一步（去哪儿授权）。
    4. **建作业 + 同事务投 outbox**：提交之后才返回 202。**先提交再返回**是
       硬要求——不然"202 说已安排"和"其实事务回滚了"会同时成立，用户等一个
       永远不会开始的读取。
    5. **幂等**：同一 `(actor, window, request_key)` 命中已有作业 → 返回**同一个**
       call_id（200 语义的 202 重放）；同键但参数不同 → 409。
    6. **在途互斥**：同一证据同一 `tool_version` 已有在途作业 → 409（那会两次
       视觉调用、两次收费，而结果写的是同一行证据）。

    ## 为什么不在这里做预算/额度检查

    裁决把它放在第 4 步（`budget_denied` 是**执行前**的闸）。入口这里做预算
    检查会有两个问题：检查与预留不是原子的（中间会被别的作业抢走额度），而且
    用户会看到"提交成功然后又失败"。所以入口只负责"排上队"，额度在执行前判。
    """
    from ling.domains.conversation.service import ConversationService
    from ling.domains.media.jobs import (
        MEDIA_READ_QUEUE_DEADLINE,
        MEDIA_READ_TOOL_VERSION,
        JobState,
        enqueue_read_job,
    )
    from ling.domains.media.service import MediaEvidenceService
    from ling.infra.models import MediaReadJob
    from ling.infra.security import new_id

    # 1) 窗口归属
    conversation = ConversationService(session, actor_id=settings.actor_id)
    window = await conversation.get_window(session_id, subject_id=auth.user.subject_id)
    if window is None:
        raise LingError(ErrorCode.not_found, "会话不存在", status_code=404)

    # 2) 证据：必须是本窗口的、已存在的、**视频**
    service = MediaEvidenceService(session, actor_id=settings.actor_id)
    evidence = await service.get(evidence_id, window_id=session_id)
    if evidence is None:
        raise LingError(ErrorCode.not_found, "这个会话里没有这条媒体", status_code=404)
    if evidence.kind != "video":
        raise LingError(
            ErrorCode.invalid_request,
            f"这个入口只读视频，收到的是 {evidence.kind}；"
            "图片和语音会自动进入对话，不需要后台读取",
            status_code=422,
        )

    # 3) 媒体授权（复用既有判据，不另写）
    authorization_ref = await _media_authorization_ref(
        session, subject_id=auth.user.subject_id, window_id=session_id
    )
    if authorization_ref is None:
        raise LingError(
            ErrorCode.forbidden,
            "未授权读取入站媒体（scope=media.inbound）。"
            "请先在「授权」页允许「接收媒体」",
            status_code=403,
        )

    now = datetime.now(UTC)
    job = MediaReadJob(
        call_id=new_id("mread"),
        actor_id=settings.actor_id,
        subject_id=auth.user.subject_id,
        window_id=session_id,
        evidence_id=evidence.evidence_id,
        # 来源留空：这个入口是用户**显式**点的，没有"哪一轮的模型想读它"。
        # 裁决明确不从自然语言猜，所以也不该伪造一个 turn 出来。
        source_message_id=None,
        source_turn_id=None,
        source_attempt=None,
        request_key=body.request_key,
        tool_version=MEDIA_READ_TOOL_VERSION,
        mode="video",
        feedback_mode=body.feedback_mode,
        authorization_ref=authorization_ref,
        state=JobState.pending.value,
        requested_at=now,
        deadline=now + MEDIA_READ_QUEUE_DEADLINE,
    )

    try:
        await enqueue_read_job(session, job=job, now=now)
        await session.commit()
    except IntegrityError as exc:
        # 两类唯一冲突，含义完全不同，必须分开说：
        await session.rollback()
        return await _resolve_read_job_conflict(
            session,
            exc,
            session_id=session_id,
            request_key=body.request_key,
            evidence_id=evidence.evidence_id,
            actor_id=settings.actor_id,
        )

    return _read_job_view(job)


async def _resolve_read_job_conflict(
    session: AsyncSession,
    exc: IntegrityError,
    *,
    session_id: str,
    request_key: str,
    evidence_id: str,
    actor_id: str,
) -> dict:
    """唯一冲突 → 幂等重放（同一个作业）或 409（在途互斥 / 同键不同参数）。

    ## 为什么分成两支

    - **`request_key` 唯一约束**：说明"同一个幂等键已经有一个作业了"。这时
      要判断"是不是同一次请求"：参数一致就返回**同一个** call_id（幂等的 202），
      参数不同就 409——悄悄返回旧作业会让调用方以为自己的新请求生效了。
    - **在途部分唯一索引**：同一个证据同一个工具版本已经有一个在跑的作业。
      这时**没有**可以重放的东西（是不同的 request_key 要求的），只能 409
      并告诉用户"这个视频正在读"。

    用约束名区分而不是"看哪条 SQL 报错"：约束名是我们自己起的，稳定；
    而 psycopg 的错误文本会随版本变。
    """
    from sqlalchemy import select

    from ling.domains.media.jobs import MEDIA_READ_TOOL_VERSION
    from ling.infra.models import MediaReadJob

    # psycopg 把约束名放在 `diag.constraint_name`；asyncpg 放在 `constraint_name`。
    # 两个都试，拿不到就退回整段文本——约束名是我们自己起的，比错误文本稳定。
    orig = exc.orig
    detail = str(
        getattr(orig, "constraint_name", None)
        or getattr(getattr(orig, "diag", None), "constraint_name", None)
        or exc
    )
    if "uq_media_read_job_request" in detail:
        existing = (
            await session.execute(
                select(MediaReadJob).where(
                    MediaReadJob.actor_id == actor_id,
                    MediaReadJob.window_id == session_id,
                    MediaReadJob.request_key == request_key,
                )
            )
        ).scalar_one_or_none()
        if existing is None:  # pragma: no cover - 刚撞过唯一键，行必然在
            raise LingError(ErrorCode.conflict, "重复的请求", status_code=409) from exc
        if existing.evidence_id != evidence_id:
            # 同键不同参数：必须分开说，否则调用方以为自己的新请求生效了。
            raise LingError(
                ErrorCode.conflict,
                "同一个 request_key 已经用另一条视频提交过；"
                "换一条视频请换一个 request_key",
                status_code=409,
                detail="request_key_conflict",
            ) from exc
        return _read_job_view(existing)

    if "uq_media_read_job_active_evidence" in detail:
        raise LingError(
            ErrorCode.conflict,
            "这个视频已经有一个正在排队的读取；等它结束再用新的 request_key 提交",
            status_code=409,
            detail="evidence_read_in_flight",
        ) from exc

    # 其它完整性错误（外键、CHECK 等）：是 bug，不是用户输入问题。
    logger.warning(
        "读取作业插入失败（未识别的约束）: %s | tool_version=%s",
        detail[:200],
        MEDIA_READ_TOOL_VERSION,
    )
    raise LingError(ErrorCode.internal, "没能安排这次读取", status_code=500) from exc


@router.get(
    "/sessions/{session_id}/media/read-jobs/{call_id}",
    response_model=MediaReadJobOut,
)
async def get_media_read_job(
    session_id: str,
    call_id: str,
    auth: CurrentAuth,
    session: DbSession,
    settings: SettingsDep,
) -> dict:
    """查一次后台读取的**当前状态**（同窗口作用域）。

    `note` 由服务端映射：`pending`/`running` 只说"已安排/正在读"，
    `unknown` 说"不确定"，**没有**任何状态会说"我看到了"直到 `succeeded`
    ——而入队本身永远不是成功。
    """
    from ling.domains.conversation.service import ConversationService
    from ling.infra.models import MediaReadJob

    conversation = ConversationService(session, actor_id=settings.actor_id)
    if await conversation.get_window(session_id, subject_id=auth.user.subject_id) is None:
        raise LingError(ErrorCode.not_found, "会话不存在", status_code=404)

    row = await session.get(MediaReadJob, call_id)
    if row is None or row.actor_id != settings.actor_id:
        raise LingError(ErrorCode.not_found, "没有这个读取作业", status_code=404)
    await _require_read_job_scope(row, window_id=session_id)
    return _read_job_view(row)


@router.post(
    "/sessions/{session_id}/media/read-jobs/{call_id}/cancel",
    response_model=MediaReadJobOut,
)
async def cancel_media_read_job(
    session_id: str,
    call_id: str,
    auth: CurrentAuth,
    session: DbSession,
    settings: SettingsDep,
) -> dict:
    """取消一次后台读取。

    ## 两种取消，语义不同（裁决 §3 第 2 步）

    - **还没开始**（`pending`）：直接 `cancelled`。什么都没发生，不用等。
    - **已经在跑**（`running`）：**不动 state**，只置 `cancel_requested_at`。
      执行方看到标记后尽力停；真的停下来才落 `cancelled`。这里不能直接写
      `cancelled`——那会让"作业还在跑、可能正在花视觉模型的钱"和"库里说它
      取消了"同时成立，而晚到的结果还会被写进证据。

    ## 已经是终态

    幂等返回当前状态（200），**不报错**：用户点第二次取消不该看到一个错误。
    但也不会改任何东西——终态不可再变（`transition()` 的唯一铁律）。
    """
    from ling.domains.conversation.service import ConversationService
    from ling.domains.media.jobs import JobState, is_terminal
    from ling.infra.models import MediaReadJob

    conversation = ConversationService(session, actor_id=settings.actor_id)
    if await conversation.get_window(session_id, subject_id=auth.user.subject_id) is None:
        raise LingError(ErrorCode.not_found, "会话不存在", status_code=404)

    row = await session.get(MediaReadJob, call_id)
    if row is None or row.actor_id != settings.actor_id:
        raise LingError(ErrorCode.not_found, "没有这个读取作业", status_code=404)
    await _require_read_job_scope(row, window_id=session_id)

    state = JobState(row.state)
    if is_terminal(state):
        return _read_job_view(row)

    now = datetime.now(UTC)
    if state is JobState.pending:
        row.state = JobState.cancelled.value
        row.completed_at = now
    else:
        # running：只置标记，状态不变（见 docstring）
        if row.cancel_requested_at is None:
            row.cancel_requested_at = now
    await session.commit()
    return _read_job_view(row)


@router.post("/sessions/{session_id}/turns")
async def send_turn(
    session_id: str,
    body: SendTurnBody,
    request: Request,
    auth: CurrentAuth,
    conversation: ConversationDep,
    router_: RouterDep,
    config: ConfigDep,
    settings: SettingsDep,
) -> StreamingResponse:
    return await _send_web(
        session_id, body, request, auth, conversation, router_, config, settings,
        recovery_owner=auth.user.role == "owner",
    )


async def _send_web(
    session_id: str,
    body: SendTurnBody,
    request: Request,
    auth: CurrentAuth,
    conversation: ConversationDep,
    router_: RouterDep,
    config: ConfigDep,
    settings: SettingsDep,
    *,
    recovery_owner: bool = False,
) -> StreamingResponse:
    accepted = await chat_input.receive_input(
        request.app.state.chat_runtime(settings, router_), window_id=session_id,
        source=chat_input.WebInput(
            subject_id=auth.user.subject_id, user_id=getattr(auth.user, "id", None),
            recovery_owner=recovery_owner, client_turn_id=body.client_turn_id,
            text=body.text, voice_call=body.voice_call,
            reply_to_message_id=body.reply_to_message_id,
            video_observation_id=body.video_observation_id,
            attachment_evidence_ids=tuple(body.attachment_evidence_ids), sticker_id=body.sticker_id,
        ),
        conversation=conversation, config=config,
        evaluate=_evaluate_turn_decision, refresh=_refresh_config_if_stale,
        load_media=original_loader, media_type=_mime_from_media_ref,
    )

    async def stream() -> AsyncIterator[bytes]:
        async for item in accepted.events():
            yield _sse(item.event, item.data)

    return StreamingResponse(stream(), media_type="text/event-stream", headers=SSE_HEADERS)


# 保留旧 Python 调用方的只读档案权限检查。此别名没有语音任务的来源权限。
send_transcribed_turn = _send_web


_TURN_ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "未登录"},
    404: {"model": ErrorResponse, "description": "轮次不存在或不可访问"},
    409: {"model": ErrorResponse, "description": "尝试号不匹配或旧尝试没有可核对的记录"},
}


def _resume_sse(data: ResumeData) -> bytes:
    return _sse(data.event, data.model_dump(mode="json", by_alias=True, exclude_unset=True))


@router.get(
    "/turns/{turn_id}/resume",
    response_class=StreamingResponse,
    responses={
        **_TURN_ERRORS,
        200: {
            "description": "单次回放至当前游标。只有 turn.finished 是本次尝试的终帧。",
            "content": {"text/event-stream": RESUME_STREAM},
        },
    },
)
async def resume_turn(
    turn_id: str,
    request: Request,
    auth: CurrentAuth,
    conversation: ConversationDep,
    since: int = 0,
    attempt: int | None = None,
) -> StreamingResponse:
    """从 since 之后回放一次。省略 attempt 时读取当前尝试。

    turn.resumed 报告读回时的状态和游标。complete 只描述片段是否连续。
    片段已清理时，有可用正文才返回 turn.snapshot，客户端用它替换原文。
    delta 按 sequence 去重。turn.deferred 表示延后，不能据此确认送达。
    没收到 turn.finished 时保留进度，继续按原尝试核对，不能重发消息。
    """
    turn = await conversation.get_turn(turn_id)
    if turn is None:
        raise not_found("轮次不存在")
    await conversation.get_window(turn.window_id, subject_id=auth.user.subject_id)
    effective_attempt = attempt if attempt is not None else int(turn.attempt or 1)

    historical = effective_attempt != turn.attempt
    if not 1 <= effective_attempt <= turn.attempt:
        raise LingError(ErrorCode.conflict, "没有这次尝试，请刷新后查看", status_code=409)

    actor_message = await conversation.session.scalar(
        select(Message)
        .where(
            Message.window_id == turn.window_id,
            Message.turn_id == turn_id,
            Message.role == "actor",
            Message.attempt == effective_attempt,
        )
        .order_by(Message.sequence.desc())
        .limit(1)
    )
    state = turn.state
    if historical:
        saved = await conversation.saved_attempt_state(turn, attempt=effective_attempt)
        if saved:
            state = saved
        elif actor_message and actor_message.state in {"completed", "failed", "stopped"}:
            state = actor_message.state
        else:
            raise LingError(ErrorCode.conflict, "无法确认该次尝试的结果，请刷新后查看", status_code=409)
    retriable = not historical and state in {"failed", "stopped"} and not (
        await conversation.has_nonrepeatable_action(turn_id)
    )
    decision_info = await replay_decision(
        conversation, window_id=turn.window_id, turn_id=turn_id, attempt=effective_attempt,
    ) if actor_message is None and state == "completed" else {}
    if state == "failed":
        # Never apply the current attempt's failure to an earlier one.
        code = actor_message.error_code if actor_message else None
        if not historical:
            code = code or turn.error_code
        if code:
            decision_info["error"] = _turn_failure(code, retriable)
    voice_reply = actor_message is not None and actor_message.output_modality == "voice"

    stream_log = getattr(request.app.state, "stream_log", None)
    chunks: list = []
    complete = False
    if stream_log is not None and not voice_reply:
        chunks, complete = stream_log.since(
            turn_id=turn_id, attempt=effective_attempt, last_sequence=max(0, since)
        )

    # 兜底文本：进程内存里的半成品（单实例）或已落库的 actor 消息（多实例）
    snapshot = ""
    if not complete and not voice_reply:
        if actor_message is not None:
            snapshot = conversation._to_view(actor_message).to_contract().text
        elif not historical and state in {"pending", "streaming", "stopping"}:
            snapshot = request.app.state.cancels.partial(turn_id, attempt=effective_attempt)

    async def replay() -> AsyncIterator[bytes]:
        yield _resume_sse(TurnResumed.model_validate({
            "turn_id": turn_id, "attempt": effective_attempt, "from": max(0, since),
            "complete": complete, "state": state, "retriable": retriable,
        }))
        if not complete and snapshot:
            yield _resume_sse(TurnSnapshot(
                turn_id=turn_id, attempt=effective_attempt, text=snapshot,
                reason="片段已清理，返回权威快照",
            ))
        for chunk in chunks:
            yield _resume_sse(ResumeDelta(
                text=chunk.text, turn_id=turn_id, sequence=chunk.sequence, attempt=chunk.attempt,
            ))
        if state in {"failed", "stopped", "completed"}:
            if plan := decision_info.pop("deferred", None):
                yield _resume_sse(TurnDeferred.model_validate(plan))
            yield _resume_sse(TurnFinished.model_validate({
                "turn_id": turn_id, "state": state, "attempt": effective_attempt,
                "retriable": retriable, **decision_info,
            }))

    return StreamingResponse(replay(), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/turns/{turn_id}/stop", responses=_TURN_ERRORS)
async def stop_turn(
    turn_id: str, request: Request, auth: CurrentAuth, conversation: ConversationDep,
    attempt: int | None = None,
) -> StopReceipt:
    """停止当前尝试。stopping 仍需核对，completed、failed、stopped 保持原终态。

    was_running 仅指本进程收到停止信号。停止旧尝试返回 409，不影响当前尝试。
    """
    turn = await conversation.get_turn(turn_id)
    if turn is None:
        raise not_found("轮次不存在")
    await conversation.get_window(turn.window_id, subject_id=auth.user.subject_id)
    expected = turn.attempt if attempt is None else attempt
    # Serialize with retry and the final state write before signalling any local task.
    await conversation.session.refresh(turn, with_for_update={"key_share": True})
    if expected != turn.attempt:
        raise LingError(ErrorCode.conflict, "该次尝试已结束，请刷新后查看", status_code=409)
    control = getattr(request.app.state, "turn_control", None)
    state = TurnState(turn.state)
    signalled = False
    if state in {TurnState.pending, TurnState.streaming, TurnState.stopping}:
        signalled = request.app.state.cancels.stop(turn_id, attempt=expected)
        if control is not None:
            await control.request_stop(turn_id, expected)
        if state is not TurnState.stopping:
            state = TurnState.stopping
            await conversation.set_turn_state(turn_id, state)
        elif not signalled:
            # Repeated stop after a process restart. A late writer still has
            # to match both the attempt and the source state.
            state = TurnState.stopped
            await conversation.set_turn_state(turn_id, state)
    elif control is not None:
        with contextlib.suppress(Exception):
            await control.clear(turn_id, expected)
    return StopReceipt.model_validate({
        "turn_id": turn_id, "attempt": expected, "state": state, "was_running": signalled,
    })


@router.post("/turns/{turn_id}/retry")
async def retry_turn(
    turn_id: str,
    request: Request,
    auth: CurrentAuth,
    conversation: ConversationDep,
    router_: RouterDep,
    config: ConfigDep,
    settings: SettingsDep,
    attempt: int | None = None,
) -> StreamingResponse:
    turn = await conversation.get_turn(turn_id)
    if turn is None:
        raise not_found("轮次不存在")
    window = await conversation.get_window(turn.window_id, subject_id=auth.user.subject_id)
    expected = turn.attempt if attempt is None else attempt
    if expected != turn.attempt:
        raise LingError(ErrorCode.conflict, "该次尝试已结束，请刷新后查看", status_code=409)
    if turn.client_turn_id.startswith("call:"):
        raise LingError(ErrorCode.conflict, "通话不会重复播放，请在当前会话中重新发言", status_code=409)
    if turn.state == TurnState.completed.value:
        raise LingError(ErrorCode.conflict, "该轮次已完成，不能重试", status_code=409)
    if turn.state in {TurnState.pending.value, TurnState.streaming.value}:
        raise LingError(ErrorCode.conflict, "该轮次仍在生成中", status_code=409)
    cancels = request.app.state.cancels
    if cancels.is_running(turn_id):
        # 协调器仍在收尾：给它一个有界时间结束，而不是立刻拒绝
        for _ in range(30):
            await asyncio.sleep(0.1)
            if not cancels.is_running(turn_id):
                break
        if cancels.is_running(turn_id):
            raise LingError(ErrorCode.conflict, "正在停止，请稍候再重试", status_code=409)
    from ling.settings.window_policy import (
        record_conversation_attempt_snapshot,
        runtime_window_snapshot,
    )

    snapshot = await runtime_window_snapshot(config, window.id)
    effective = snapshot.config.for_speech("realtime:web" if turn.speech_endpoint == "realtime:web"
                                           else "message:web")
    persona_id = snapshot.persona
    messages = await conversation.list_messages(window.id, limit=400)
    user_text = ""
    retry_reply_to_id: str | None = None
    media_inputs: list[tuple[str, str]] = []
    for msg in reversed(messages):
        if msg.turn_id == turn_id and msg.role == "user":
            user_text = msg.text
            retry_reply_to_id = msg.reply_to_message_id
            media_inputs = [(a.evidence_id, a.kind) for a in msg.attachments
                            if a.evidence_id and a.kind in {"image", "video"}]
            break
    if not user_text:
        raise LingError(ErrorCode.conflict, "找不到原始输入，无法重试", status_code=409)
    reply_reference: ReplyReference | None = None
    if retry_reply_to_id is not None:
        reply_row = await conversation.session.scalar(
            select(Message).where(
                Message.id == retry_reply_to_id,
                Message.window_id == window.id,
            )
        )
        if (
            reply_row is not None
            and reply_row.retracted_at is None
            and reply_row.recalled_at is None
            and reply_row.memory_hidden_at is None
        ):
            reply_view = await conversation.get_message(
                window.id, reply_row.id, viewer_subject_id=auth.user.subject_id
            )
            if reply_view is not None:
                reply_reference = ReplyReference(
                    platform_id=reply_row.id,
                    message=reply_view,
                )

    # 不删除上一轮已交付的文本：设计文档 §4.3「已经送达的句子不能假装撤回」。
    # 重试产生一条新的 actor 消息（attempt+1），界面按 attempt 编组展示，
    # 用户能看到"上一段未完成"和"重新回答"，而不是旧文本凭空消失。
    bumped = await conversation.bump_attempt(turn_id, expected_attempt=expected)
    new_attempt = int(bumped.attempt or 1)
    await record_conversation_attempt_snapshot(
        conversation.session,
        turn_id=turn_id,
        attempt=new_attempt,
        snapshot=snapshot,
    )
    await conversation.session.commit()

    runtime = request.app.state.chat_runtime(settings, router_)
    coordinator: TurnCoordinator = runtime.coordinator(persona_id)
    media_loader = original_loader(
        config=effective, actor_id=settings.actor_id, subject_id=auth.user.subject_id,
        window_id=window.id, turn_id=turn_id, media_root=settings.data_dir / "media",
        attachments=media_inputs if window.channel == "web" else (),
    )
    queue = await coordinator.run_turn(
        dialogue_media=media_loader,
        window_id=window.id,
        subject_id=auth.user.subject_id,
        turn_id=turn_id,
        user_text=user_text,
        config=effective,
        persona_id=persona_id,
        attempt=new_attempt,
        # Web 面板**没有外部连接器**：这条路径上"落库即送达"，没有平台可调，
        # 所以没有渠道能力可声明。显式传 None（不是忘了传）——提示词据此
        # 不列 `[poke:…]` 这类渠道动作，因为它们在 Web 上无处执行。
        channel_capabilities=None,
        reply_reference=reply_reference,
        direct_inbound_debug=effective.dialogue.direct_inbound_debug,
    )
    started = _sse(
        "turn.started",
        {
            "turn_id": turn_id,
            "state": TurnState.streaming.value,
            "typing_chars_per_second": snapshot.persona.typing_chars_per_second,
            "retried": True,
            "attempt": new_attempt,
        },
    )

    async def _guarded() -> AsyncIterator[bytes]:
        produced = False
        yield started
        async for item in turn_events(queue):
            produced = produced or includes_turn_text(item)
            yield _sse(item.event, item.data)
        if produced:
            mark_group_turn(runtime, window.visibility, window.id)

    return StreamingResponse(
        _guarded(), media_type="text/event-stream", headers=SSE_HEADERS
    )
