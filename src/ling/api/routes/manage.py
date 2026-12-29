"""管理/角色 API：记忆、关系、情绪、生活、目标、授权、渠道。

全部走鉴权后的命令/查询 API；管理台不能直接改表（设计文档 §3）。
这些端点属于 W2，**已实现未测试**：W0 回归不覆盖它们。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, datetime, time
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import APIRouter, Header, Query, Request, Response
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    model_validator,
)
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ling.api.deps import ConfigDep, CurrentAuth, DbSession, SettingsDep
from ling.api.error_handlers import PublicValidationError
from ling.api.errors import LingError, not_found
from ling.api.guards import OwnerAuth, OwnerWrite, OwnerWriteAction, SameOriginWrite
from ling.api.routes import (
    activity_continuity,
    body,
    memory_gists,
    private_continuity,
    relationship_settings,
    relationship_views,
    saved_results,
    work,
)
from ling.api.routes.memory_graph import disable_memory_read_jit
from ling.application import subject_impact, subject_split
from ling.audit import audit_event
from ling.config import Settings
from ling.contracts.v1 import (
    SCHEMA_VERSION,
    ActionIntent,
    ErrorCode,
    MemoryProposal,
    Origin,
    SleepReviewsOut,
    Visibility,
)
from ling.domains.activity.service import ActivityService, InvalidTransition
from ling.domains.affect.service import AffectService
from ling.domains.agenda.calendar import lock_writes as lock_calendar
from ling.domains.agenda.calendar_reconcile import reconcile_reservation
from ling.domains.consent.service import KNOWN_SCOPES, ConsentService
from ling.domains.conversation.service import ConversationService, completed_actor_message
from ling.domains.goals.directions import DirectionChange
from ling.domains.goals.service import (
    CommitmentView,
    GoalConflict,
    GoalsService,
    commitment_source_available,
    commitment_source_ref,
)
from ling.domains.identity.profile import ProfileService, ProfileUpdate
from ling.domains.knowledge.service import (
    PROCEDURE_SOURCE_SLOT,
    KnowledgeChanged,
    KnowledgeService,
    KnowledgeView,
)
from ling.domains.memory.conflicts import (
    ConflictNotFoundError,
    find_conflicting_hit_ids,
    resolve_conflict,
    scan_subject_conflicts,
)
from ling.domains.memory.entities import ObjectKind
from ling.domains.memory.evidence import evidence_group
from ling.domains.memory.library import LibraryKind, memory_record, read_library
from ling.domains.memory.providers import EMBED_PROFILE, RERANK_PROFILE
from ling.domains.memory.recall_query import should_skip_automatic_recall
from ling.domains.memory.service import (
    ACTOR_IMPRESSION_SLOT,
    MemoryService,
    render_evidence,
    wants_history,
)
from ling.domains.proactive.service import ProactivityService
from ling.domains.relationship.service import RelationshipService, RelationshipView
from ling.domains.work.service import serialize as serialize_work
from ling.domains.world.service import WorldService

if TYPE_CHECKING:  # 仅为类型标注：core 在端点内按需导入，避免装配期多一层依赖
    from ling.domains.memory.core import CoreMemoryView
    from ling.infra.models import Subject

router = APIRouter(tags=["manage"])
router.include_router(memory_gists.router)
router.include_router(private_continuity.router)
router.include_router(activity_continuity.router)
router.include_router(work.router)
router.include_router(body.router)
router.include_router(saved_results.router)
router.include_router(relationship_settings.router)
router.include_router(relationship_views.router)


def _actor_id(settings: SettingsDep) -> str:
    return settings.actor_id


# ------------------------------------------------------------------ 记忆


# 列表可见集：默认只看现行记忆；墓碑必须显式 include。
# 值本身进契约（docs/API-WEB-V1.md §10），不要在客户端猜。
# 用有序元组：取值顺序就是 /openapi.json 里 `enum` 的顺序，生成客户端
# 不会看到集合的随机排列。
MEMORY_INCLUDE_MODES = ("retracted", "archived", "all")
MEMORY_KINDS = ("episode", "assertion", "procedure")
# pattern 从 MEMORY_KINDS 派生：端点接受的取值与 /openapi.json 写出的取值
# 只有一处来源，不会漂移。
MEMORY_KIND_PATTERN = f"^({'|'.join(MEMORY_KINDS)})$"
MEMORY_LIMIT_MIN = 1
MEMORY_LIMIT_MAX = 200
MEMORY_LIMIT_DEFAULT = 50


class MemoryRecallDebugRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=500)
    scope: Literal["private", "group"] = "private"
    window_id: str | None = Field(None, min_length=1, max_length=64)
    include_history: bool = False
    limit: int = Field(default=8, ge=1, le=20)


@router.get("/memory/recall-debug/windows")
async def recall_windows(
    auth: CurrentAuth, session: DbSession, config: ConfigDep, response: Response, settings: SettingsDep,
) -> dict:
    from ling.domains.memory.archive_gists import destinations
    from ling.domains.memory.recall_access import group_targets

    response.headers["Cache-Control"] = "private, no-store"
    policy = (await config.effective()).memory
    return {
        "windows": [
            item.public() | {"instance": item.window.origin_instance_id, "receiver": item.window.platform_account_ref}
            for item in await destinations(session, auth.user.subject_id, actor=settings.actor_id)
        ],
        "groups": [
            {"id": w.id, "title": w.display_name_override or w.title, "channel": w.channel,
             "instance": w.origin_instance_id, "receiver": w.platform_account_ref}
            for w in await session.scalars(group_targets(auth.user.subject_id, settings.actor_id))
        ],
        "gist_mode": policy.gist_mode, "budget": policy.max_injected_memories,
    }


@router.post("/memory/recall-debug")
async def memory_recall_debug(
    body: MemoryRecallDebugRequest, auth: CurrentAuth, session: DbSession, config: ConfigDep, response: Response,
    settings: SettingsDep, request: Request,
) -> dict:
    from ling.domains.audience import AudienceSnapshot, visibility_set
    from ling.domains.memory.archive_gists import choose, destinations
    from ling.domains.memory.recall_access import group_targets, inventory
    from ling.domains.memory.recall_query import personal_fact_question

    response.headers["Cache-Control"] = "private, no-store"
    allowed = {Visibility.group_scope, Visibility.public}
    if body.scope == "private":
        allowed.add(Visibility.subject_private)
    effective = await config.effective()
    audience = None
    limit = body.limit
    checked = None
    if body.window_id:
        if body.scope == "private":
            dest = choose(await destinations(session, auth.user.subject_id, actor=settings.actor_id), body.window_id)
            if not dest:
                raise LingError(ErrorCode.not_found, "此私聊已不可用于召回，请重新选择", status_code=404)
        else:
            from ling.capabilities.channels import connector_for_instance
            from ling.infra.models import Window
            from ling.kernel.group_history import verified_history

            group = await session.scalar(group_targets(auth.user.subject_id, settings.actor_id).where(
                Window.id == body.window_id,
            ))
            if not group or not group.trusted_instance_key:
                raise not_found("此群接入已不可用于召回，请重新选择")
            connector = connector_for_instance(request.app, *group.trusted_instance_key)
            checked = await verified_history(
                session, window=group, window_ref=group.platform_reference, connector=connector, policy=effective.memory,
            )
        audience = await AudienceSnapshot.freeze(
            session, subject_id=auth.user.subject_id, window_id=body.window_id,
            window_visibility="subject_private" if body.scope == "private" else "group_scope",
            whole_group_source_ids=checked.source_ids if checked else frozenset(),
        )
        allowed = visibility_set(audience)
        limit = min(limit, effective.memory.max_injected_memories) if audience.allows_long_term_memory() else 0
        await disable_memory_read_jit(session)
    provider_ids = {
        binding.provider_id for name in (EMBED_PROFILE, RERANK_PROFILE)
        if (binding := effective.profiles.get(name)) and binding.enabled
    }
    secrets = {key: await config.read_secret(key) for key in provider_ids}
    service = MemoryService(session, config=effective, policy=effective.memory, secret_reader=secrets.get)
    fact_request = personal_fact_question(body.query) if audience and not audience.is_group else None
    history = body.include_history or (fact_request.past if fact_request else wants_history(body.query))
    result = await service.recall(
        subject_id=auth.user.subject_id, query=body.query, visibility_allow=allowed,
        source_filter=None if audience else lambda row: row.source_visibility in allowed,
        trace_window_id=body.window_id, audience=audience,
        fact_slot=fact_request.slot if fact_request else None,
        include_history=history, limit=limit, record_log=False, include_merged_subjects=False,
    )
    conflicting_ids = find_conflicting_hit_ids(result.hits)
    return {
        "query": body.query, "scope": body.scope, "strategy": result.strategy,
        "skipped_reason": "low_information_greeting" if should_skip_automatic_recall(body.query) else None,
        "history_mode": history, "diagnostics": asdict(result.diagnostics),
        **({"access": await inventory(
            session, audience, history_status=checked.status if checked else None,
        )} if audience else {}),
        "hits": [
            {
                "memory_id": hit.memory_id, "kind": hit.kind,
                "usage": evidence_group(hit, conflicting_ids=conflicting_ids),
                **({"has_archive": hit.has_archive} if hit.kind == "gist" else {}),
                "text": hit.text, "origin": hit.origin, "visibility": hit.visibility,
                "confidence": hit.confidence, "score": hit.score, "raw_signals": hit.raw_signals,
                "valid_until": hit.valid_until, "source_event_ids": hit.source_event_ids,
            }
            for hit in result.hits
        ],
        "rendered_evidence": render_evidence(result.hits),
    }


class MemoryCreate(BaseModel):
    # 约束一律留在 pydantic 里，**不要**为了错误形状把它挪进端点：
    # 挪走会让 /openapi.json 丢掉 required/pattern，生成客户端据此拼出
    # 必被服务端拒绝的请求（task-105 的 Medium 回归）。
    # 记忆端点上的 RequestValidationError 由 create_app 注册的、按路径前缀
    # 生效的处理器统一成 ErrorResponse（docs/API-WEB-V1.md §10）。
    kind: str = Field(pattern=MEMORY_KIND_PATTERN)
    text: str = Field(min_length=1, max_length=4000)
    origin: str = "user_statement"
    visibility: str = "subject_private"
    confidence: float = Field(default=0.6, ge=0.0, le=1.0)
    source_event_ids: list[str] = Field(default_factory=list)


class MemoryRetract(BaseModel):
    # 必填 + 1..500：机器契约与运行时是同一条约束。整个 body 缺失时
    # pydantic 报的也是 RequestValidationError，走同一个前缀处理器。
    reason: str = Field(min_length=1, max_length=500)


class MemorySupersede(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    reason: str = Field(default="用户纠正", max_length=500)


class MemoryObjectAnnotation(BaseModel):
    kind: ObjectKind
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=64)]
    object_id: str | None = Field(default=None, max_length=64)


class MemoryPin(BaseModel):
    pinned: bool


class ConversationMemoryPin(BaseModel):
    window_id: str = Field(min_length=1, max_length=64)
    message_id: str = Field(min_length=1, max_length=64)


@router.post("/memory/pin")
async def pin_conversation_message(
    body: ConversationMemoryPin, auth: CurrentAuth, session: DbSession,
    config: ConfigDep, settings: SettingsDep,
) -> dict:
    from ling.domains.memory.experience import pin_message
    from ling.infra.models import Window
    from ling.kernel.qq_forward_continuity import visible_read_for_source

    subject_id = auth.user.subject_id
    window = await session.get(Window, body.window_id)
    if window is None or window.actor_id != _actor_id(settings) or window.subject_id != subject_id:
        raise LingError(ErrorCode.not_found, "原始发言不可用", status_code=404)
    memory_id = await pin_message(
        session, subject_id=subject_id, window=window, message_id=body.message_id,
        service=MemoryService(session, policy=(await config.effective()).memory),
        read_for_source=visible_read_for_source,
    )
    if memory_id is None:
        raise LingError(ErrorCode.not_found, "原始发言不可用", status_code=404)
    return {"memory_id": memory_id, "pinned": True}


@router.get("/memory")
async def list_memory(
    request: Request,
    response: Response,
    auth: CurrentAuth,
    session: DbSession,
    settings: SettingsDep,
    # `limit` 的范围只在端点判定，OpenAPI 刻意**不**写 minimum/maximum
    # （见 docs/API-WEB-V1.md §10）：加进 schema 会改变契约口径。
    limit: Annotated[
        int,
        Query(description="单次最多返回条数，范围 1..200；超出范围返回 422。"),
    ] = MEMORY_LIMIT_DEFAULT,
    # `include` 的三值写进 OpenAPI 的 `enum`（`json_schema_extra` 只影响生成的
    # 文档，不参与运行时校验）；非法值仍由下面的端点级 LingError 统一成 422，
    # 因此它的 `detail` 是 null 而不是 pydantic 原文。
    include: Annotated[
        str | None,
        Query(
            description="在默认可见集上追加哪类墓碑：retracted、archived 或 all；其它值返回 422。",
            json_schema_extra={"enum": list(MEMORY_INCLUDE_MODES)},
        ),
    ] = None,
    view: Literal["library"] | None = None,
    records: bool = False,
    source: Literal["astrbot_memory_companion", "astrbot_livingmemory", "astrbot"] | None = None,
    memory_id: Annotated[
        str | None,
        Query(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$", description="仅在记忆库中定位单条记忆。"),
    ] = None,
    object_id: Annotated[str | None, Query(max_length=64)] = None,
    conversation_scope: Literal["private", "group"] | None = None,
    kind: LibraryKind | None = None,
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    q: Annotated[str | None, Query(max_length=200)] = None,
) -> dict:
    """列出当前自然人**现行**的长期记忆。

    默认不返回已撤回（``retracted=true``）或已归档（``archived_at`` 非空）
    的行——它们是墓碑，仍留在库里供证据链追溯，但不该混进"还记得什么"。
    要取回墓碑用 ``?include=retracted|archived|all``。数据没有删除。
    """
    if not MEMORY_LIMIT_MIN <= limit <= MEMORY_LIMIT_MAX:
        raise LingError(
            ErrorCode.invalid_request,
            f"limit 必须在 {MEMORY_LIMIT_MIN}..{MEMORY_LIMIT_MAX} 之间",
            status_code=422,
        )
    if include is not None and include not in MEMORY_INCLUDE_MODES:
        raise LingError(
            ErrorCode.invalid_request,
            "include 只能是 retracted、archived 或 all",
            status_code=422,
        )
    query = (q or "").strip()
    if "\x00" in query or (query and view != "library"):
        raise LingError(
            ErrorCode.invalid_request, "请在记忆库视图中输入有效的搜索内容",
            status_code=422, field="q",
        )
    if memory_id is not None and (view != "library" or len(request.query_params.getlist("memory_id")) != 1):
        raise LingError(
            ErrorCode.invalid_request, "请在记忆库中指定一条记忆", status_code=422, field="memory_id",
        )
    paged = bool(source or query or object_id or conversation_scope or kind or memory_id)
    if (paged and view != "library") or (offset and not paged):
        raise LingError(
            ErrorCode.invalid_request, "请在记忆库视图中按搜索内容、来源或对象翻页", status_code=422,
        )
    await disable_memory_read_jit(session)
    if view == "library":
        from ling.domains.memory.gist_library import page
        from ling.settings.service import published_memory_policy

        response.headers["Cache-Control"] = "private, no-store"
        policy = await published_memory_policy(session)
        if policy.records_on_request and not (records or memory_id or source or object_id or kind or conversation_scope):
            return {
                "memories": [], "limit": limit, "total": 0, "has_more": False, "include": include,
                "gists": await page(session, auth.user.subject_id, policy, limit=limit, offset=offset, query=query),
            }
        result = await read_library(
            session, auth.user.subject_id, limit=limit, include=include, source=source,
            memory_id=memory_id,
            offset=offset, query=query, object_id=object_id, conversation_scope=conversation_scope, kind=kind,
            actor_id=settings.actor_id, allow_actor_private=auth.user.role == "owner",
        )

        if policy.records_on_request:
            result["gist_mode"] = policy.gist_mode
        return result

    effective = include or "active"
    service = MemoryService(session)
    rows = await service.list_memories(auth.user.subject_id, limit=limit, include=effective)
    total = await service.count_memories(auth.user.subject_id, include=effective)
    return {
        "memories": [memory_record(row) for row in rows],
        # 无分页（没有 offset/cursor）；limit 只截断，total/has_more 说明还有没有。
        "limit": limit,
        "total": total,
        "has_more": total > len(rows),
        "include": include,
        "note": "默认只含未撤回且未归档的记忆；墓碑用 ?include=retracted|archived|all 取回",
    }


class MemoryConflictResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["keep_one", "mark_historical", "retract_all"]
    target_memory_ids: list[str] = Field(min_length=1, max_length=100)
    keep_memory_id: str | None = Field(default=None, min_length=1, max_length=64)
    reason: str = Field(default="用户确认", min_length=1, max_length=500)

    @model_validator(mode="after")
    def _validate_target_and_keep(self) -> MemoryConflictResolveRequest:
        cleaned = [mid.strip() for mid in self.target_memory_ids if isinstance(mid, str) and mid.strip()]
        if not cleaned or len(cleaned) != len(self.target_memory_ids):
            raise ValueError("target_memory_ids 不能为空或包含空白 ID")
        if self.action != "retract_all" and (
            not self.keep_memory_id or self.keep_memory_id not in self.target_memory_ids
        ):
            raise ValueError("keep_memory_id 必须指定且属于 target_memory_ids")
        return self


@router.get("/memory/conflicts")
async def list_memory_conflicts(auth: CurrentAuth, session: DbSession) -> dict:
    """只读查询当前登录主体的现行记忆冲突簇（受清除墓碑硬门保护）。"""
    conflicts = await scan_subject_conflicts(session, subject_id=auth.user.subject_id)
    return {"conflicts": conflicts}


@router.post("/memory/conflicts/resolve")
async def resolve_memory_conflict(
    body: MemoryConflictResolveRequest,
    auth: CurrentAuth,
    session: DbSession,
) -> dict:
    """按用户选择原子裁决当前主体的一组冲突记忆。"""
    try:
        result = await resolve_conflict(
            session,
            subject_id=auth.user.subject_id,
            action=body.action,
            target_memory_ids=body.target_memory_ids,
            keep_memory_id=body.keep_memory_id,
            reason=body.reason,
        )
    except ConflictNotFoundError:
        raise LingError(ErrorCode.not_found, "记忆不存在", status_code=404) from None
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from None
    audit_event(
        "memory_conflict_resolved",
        actor=auth.user.id,
        target_type="memory",
        target_id=body.keep_memory_id or body.target_memory_ids[0],
        reason_code=body.reason[:64],
    )
    return result


@router.get("/memory/objects")
async def memory_objects(auth: CurrentAuth, session: DbSession, settings: SettingsDep) -> dict:
    """按对象浏览记忆时用的对象目录；只含至少一条现行记忆的对象。"""
    from ling.domains.memory.objects import list_memory_objects

    return {"objects": await list_memory_objects(
        session, auth.user.subject_id, actor_id=settings.actor_id,
        allow_actor_private=auth.user.role == "owner",
    )}


@router.post("/memory/{memory_id}/objects")
async def annotate_memory_object(
    memory_id: str, body: MemoryObjectAnnotation, auth: OwnerWrite, session: DbSession,
) -> dict:
    from ling.domains.memory.objects import ObjectAnnotationError
    from ling.domains.memory.objects import annotate_memory_object as annotate

    try:
        object_id = await annotate(
            session, subject_id=auth.user.subject_id, memory_id=memory_id,
            kind=body.kind, name=body.name, object_id=body.object_id,
        )
    except ObjectAnnotationError as exc:
        if str(exc) == "literal_required":
            raise LingError(
                ErrorCode.invalid_request, "请输入记忆依据中出现的完整名称", status_code=422,
            ) from None
        raise LingError(ErrorCode.not_found, "记忆或对象不可用", status_code=404) from None
    return {"entity_id": object_id}


@router.get("/memory/sleep-review")
async def sleep_review(auth: CurrentAuth, session: DbSession, settings: SettingsDep) -> SleepReviewsOut:
    """Read recent private nightly recaps with the current evidence."""
    from ling.domains.memory.sleep_review import read_sleep_reviews
    from ling.kernel.audience import AudienceSnapshot
    from ling.settings.service import published_memory_policy

    return await read_sleep_reviews(
        session, actor_id=settings.actor_id, subject_id=auth.user.subject_id,
        policy=await published_memory_policy(session), audience_type=AudienceSnapshot,
        include_life=auth.user.role == "owner",
    )


@router.post("/memory")
async def create_memory(
    body: MemoryCreate, auth: CurrentAuth, session: DbSession, config: ConfigDep
) -> dict:
    if not body.source_event_ids:
        raise LingError(
            ErrorCode.invalid_request, "记忆必须有 source_event_ids（经历有来源）", status_code=422
        )
    # Origin/Visibility 是契约枚举。此前直接 Origin(body.origin)，
    # 非法字符串的 ValueError 不在 LingError 体系里，真实服务返回 500。
    # 参数问题必须是 422 + 统一错误形状，不能把用户输入变成"服务器错误"。
    try:
        origin = Origin(body.origin)
        visibility = Visibility(body.visibility)
    except ValueError as exc:
        raise LingError(
            ErrorCode.invalid_request,
            "origin/visibility 不在契约枚举内",
            status_code=422,
            detail=str(exc),
        ) from exc
    subject_id = auth.user.subject_id
    document_id = None
    document_valid_until = None
    if body.kind == "procedure" and (origin is Origin.verified_source or any(
        item.startswith("knowledge:") for item in body.source_event_ids
    )):
        from ling.domains.memory.purge import has_open_purge
        from ling.infra.models import Subject

        await session.execute(select(Subject.id).where(Subject.id == subject_id).with_for_update())
        if (
            len(body.source_event_ids) != 1 or not body.source_event_ids[0].startswith("knowledge:")
            or visibility is not Visibility.subject_private
            or await has_open_purge(session, subject_id=subject_id)
        ):
            raise LingError(ErrorCode.invalid_request, "请引用一份可用资料作为做法依据", status_code=422)
        document_id = body.source_event_ids[0].removeprefix("knowledge:")
        evidence = await KnowledgeService(session).procedure_source(item_id=document_id, subject_id=subject_id)
        if evidence is None or body.text.strip() != evidence.claim:
            raise LingError(ErrorCode.invalid_request, "请保留可用资料中的做法原文", status_code=422)
        origin = Origin.verified_source
        document_valid_until = evidence.valid_until

    proposal = MemoryProposal(
        proposal_id="mp_manual",
        kind=body.kind,  # type: ignore[arg-type]
        text=body.text,
        origin=origin,
        source_event_ids=body.source_event_ids,
        visibility=visibility,
        confidence=body.confidence,
        valid_until=document_valid_until,
    )
    # 手工写入也要按已发布策略盖保留期（写侧统一在 MemoryService.propose 里盖章）；
    # 不传 policy 的话这条记忆会落回列默认 365，与设置里的 max_retention_days 无关。
    source_key = hashlib.sha256(f"{subject_id}:{document_id}".encode()).hexdigest() if document_id else None
    memory_id = await MemoryService(session, policy=(await config.effective()).memory).propose(
        proposal, subject_id=subject_id, slot=PROCEDURE_SOURCE_SLOT if document_id else None,
        value=document_id, turn_id=source_key,
    )
    if memory_id is None:
        raise LingError(
            ErrorCode.invalid_request,
            "该来源不允许写入长期记忆（模型推测不能作为事实）",
            status_code=422,
        )
    return {"memory_id": memory_id}


@router.post("/memory/{memory_id}/retract")
async def retract_memory(
    memory_id: str,
    body: MemoryRetract,
    auth: CurrentAuth,
    session: DbSession,
) -> dict:
    # reason 的必填/长度由 MemoryRetract 的 pydantic 约束保证（含 body 整体
    # 缺失），错误形状由 create_app 的前缀处理器统一；这里不再重复校验。
    reason = body.reason
    ok = await MemoryService(session).retract(memory_id, reason=reason, subject_id=auth.user.subject_id)
    if not ok:
        raise LingError(ErrorCode.not_found, "记忆不存在", status_code=404)
    # 撤回是"数据不再被使用"的动作，必须可追溯。只记 ID 与原因码，不记内容。
    audit_event(
        "memory_retracted",
        actor=auth.user.id,
        target_type="memory",
        target_id=memory_id,
        reason_code=reason[:64],
    )
    return {"memory_id": memory_id, "retracted": True}


@router.post("/memory/{memory_id}/supersede")
async def supersede_memory(
    memory_id: str,
    body: MemorySupersede,
    auth: CurrentAuth,
    session: DbSession,
    config: ConfigDep,
) -> dict:
    policy = (await config.effective()).memory
    # 纠正出来的新行沿用旧行的保留期，再被当前策略上限压一次（见 service.supersede）。
    new_id_value = await MemoryService(session, policy=policy).supersede(
        memory_id, body.text, reason=body.reason, subject_id=auth.user.subject_id,
    )
    if new_id_value is None:
        raise LingError(ErrorCode.not_found, "记忆不存在", status_code=404)
    audit_event(
        "memory_superseded",
        actor=auth.user.id,
        target_type="memory",
        target_id=memory_id,
        attributes={"new_memory_id": new_id_value},
    )
    return {"memory_id": new_id_value, "supersedes": memory_id}


@router.get("/memory/{memory_id}/source")
async def read_memory_source(
    memory_id: str, auth: CurrentAuth, session: DbSession, settings: SettingsDep,
) -> dict:
    """Open a retained private source under its current owner and window."""
    from datetime import timedelta

    from sqlalchemy import or_, select

    from ling.domains.memory.experience import (
        PINNED_SLOT,
        active_message,
        actor_delivered,
        evidence_items,
        related_evidence,
        user_in,
    )
    from ling.domains.memory.purge import has_open_purge
    from ling.infra.models import CommitmentRow, MemoryEpisode, MemoryRow, Message, Window, utcnow
    from ling.settings.service import published_memory_policy

    missing = LingError(ErrorCode.not_found, "原始发言不可用", status_code=404)
    subject_id = auth.user.subject_id
    assertion = await session.get(MemoryRow, memory_id)
    episode = await session.get(MemoryEpisode, memory_id) if assertion is None else None
    if await has_open_purge(session, subject_id=subject_id):
        raise missing
    record = assertion or episode
    if record is None:
        plan = await session.scalar(select(CommitmentRow).where(
            CommitmentRow.id == memory_id, CommitmentRow.actor_id == settings.actor_id,
            CommitmentRow.subject_id == subject_id, commitment_source_available(),
        ))
        if plan is None:
            from ling.domains.media.service import MediaEvidenceService

            material = await MediaEvidenceService(session, actor_id=settings.actor_id).library_material(
                memory_id, subject_id=subject_id,
            )
            if material is None or material.created_at is None:
                raise missing
            return {
                "message_id": material.evidence_id, "window_id": material.window_id,
                "created_at": material.created_at.isoformat(), "text": material.description,
            }
        source_ref = commitment_source_ref(plan.source_event_ids)
        if source_ref is None:
            raise missing
        statement = await session.scalar(select(Message).where(
            Message.id == source_ref.removeprefix("message:"), Message.window_id == plan.window_id,
            active_message(),
            or_(completed_actor_message(), (Message.role == "user") & (Message.sender_subject_id == subject_id)),
        ))
        if statement is None:
            raise missing
        return {
            "message_id": statement.id, "window_id": statement.window_id,
            "created_at": statement.created_at.isoformat(), "text": statement.text, "role": statement.role,
        }
    if record.subject_id != subject_id or not record.source_message_id:
        raise missing
    if record.source_visibility not in {"subject_private", "window_private"}:
        raise missing
    window_id = record.source_window_id if isinstance(record, MemoryRow) else record.window_id
    window = await session.get(Window, window_id) if window_id else None
    impression = assertion is not None and assertion.slot == ACTOR_IMPRESSION_SLOT
    scoped_pin = (
        assertion is not None and assertion.slot == PINNED_SLOT
        and record.source_visibility == "window_private"
    )
    if scoped_pin and assertion is not None and assertion.value is not None:
        from ling.domains.memory.service import active_source

        if not await session.scalar(select(MemoryRow.id).where(
            MemoryRow.id == assertion.id, active_source(MemoryRow),
        )):
            raise missing
    if (
        window is None or window.archived or window.subject_id != subject_id
        or window.actor_id != settings.actor_id
        or window.visibility not in {"subject_private", "window_private"}
        or (window.visibility != record.source_visibility and not (impression or scoped_pin))
    ):
        raise missing
    eligibility = user_in(window, subject_id)
    if assertion is not None and assertion.slot == PINNED_SLOT:
        eligibility = or_(eligibility, actor_delivered(window))
    source = await session.scalar(select(Message).where(
        Message.id == record.source_message_id, Message.window_id == window.id,
        active_message(), eligibility,
    ))
    if source is None:
        raise missing
    if impression and assertion is not None:
        if assertion.retracted or assertion.archived_at is not None:
            raise missing
        reply = await session.scalar(select(Message).where(
            Message.id == assertion.value, Message.window_id == window.id,
            Message.turn_id == source.turn_id, completed_actor_message(),
        ))
        if reply is None:
            raise missing
        source = reply
    policy = await published_memory_policy(session)
    rows, commitments = await related_evidence(
        session, subject_id=subject_id, window=window, anchor=source,
        cutoff=utcnow() - timedelta(days=policy.max_retention_days),
    )
    return {
        "message_id": source.id, "window_id": window.id,
        "created_at": source.created_at.isoformat(), "text": source.text,
        "role": source.role, "context": evidence_items(rows, commitments),
    }


@router.get("/memory/{memory_id}/activity-source")
async def read_memory_activity_source(
    memory_id: str, auth: CurrentAuth, session: DbSession, settings: SettingsDep,
) -> dict:
    from ling.domains.memory.purge import has_open_purge
    from ling.domains.memory.self_timeline import SelfTimelineService

    missing = LingError(ErrorCode.not_found, "活动依据不可用", status_code=404)
    if await has_open_purge(session, subject_id=auth.user.subject_id):
        raise missing
    evidence = await SelfTimelineService(session, actor_id=settings.actor_id).library_source(
        memory_id, allow_actor_private=auth.user.role == "owner",
    )
    if evidence is None:
        raise missing
    return evidence


@router.post("/memory/{memory_id}/forget")
async def forget_memory_source(
    memory_id: str, auth: CurrentAuth, session: DbSession,
) -> dict:
    from ling.kernel.forget_source import forget_source

    if not await forget_source(session, subject_id=auth.user.subject_id, memory_id=memory_id):
        raise LingError(ErrorCode.not_found, "没有找到可遗忘的原始发言", status_code=404)
    audit_event(
        "memory_source_forgotten", actor=auth.user.id, target_type="memory", target_id=memory_id,
    )
    return {"memory_id": memory_id, "forgotten": True}


@router.put("/memory/{memory_id}/pin")
async def set_memory_pin(
    memory_id: str, body: MemoryPin, auth: CurrentAuth, session: DbSession, config: ConfigDep,
) -> dict:
    from ling.domains.memory.core import CoreMemoryService

    try:
        changed = await CoreMemoryService(session, policy=(await config.effective()).memory).set_pin(
            auth.user.subject_id, memory_id, body.pinned,
        )
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from exc
    if not changed:
        raise LingError(ErrorCode.not_found, "这条记忆无法固定或取消固定", status_code=404)
    return {"memory_id": memory_id, "pinned": body.pinned}


@router.post("/memory/forget")
async def forget_all(auth: CurrentAuth, session: DbSession) -> dict:
    """**真删**这个账号的记忆：请求阶段（同步）+ 清理阶段（后台）。

    用户原话三句合起来只有一个意思：这些东西不该继续存在。所以这个端点
    不再走 ``MemoryService.forget_subject()`` 的软清除（只打 retracted /
    archived 标记、原文仍在库里），而是走 ``purge.request_purge()``。

    ## 为什么请求阶段与"投递清理任务"必须在同一个事务里

    墓碑与清理任务分开提交，就会出现一个**两个方向都坏**的中间态：

    - 墓碑写了、事件没写 → 读侧按墓碑封住一切，但永远没有人去物理删除，
      数据留在库里直到下一次请求（而用户可能再也不来）；
    - 事件写了、墓碑没写 → 清理任务找不到墓碑，直接 no-op。

    同一事务提交保证「**墓碑存在 ⇒ 清理任务必然存在**」。这是整条链能收敛
    的唯一前提，不能靠"先写一个再写另一个、失败了重试"。

    ## 为什么清理不在这里同步跑

    数据量可能几十万行（记忆 + 情节 + 向量 + 实体 + 检索日志），卡在请求里
    会让前端转圈几十秒。而且删除必须**幂等可重试**：删到一半崩了要能续，
    这在 HTTP 请求的生命周期里做不到。

    返回值里 ``state`` 恒为 ``pending``：它描述的是**墓碑**此刻的状态，不是
    "已经删完了"。进度看 ``GET /v1/memory/purge/status``。
    """
    from ling.domains.memory.purge import MemoryPurgeError, request_purge
    from ling.infra.models import OutboxEvent
    from ling.infra.security import new_id

    try:
        request = await request_purge(
            session, subject_id=auth.user.subject_id, requested_by=auth.user.id
        )
    except MemoryPurgeError as exc:
        # 主体不存在 = 没有记忆可删。这不是错误，如实告诉调用方"无事可做"，
        # 而不是编一个 200 出来让前端以为删过了。
        raise LingError(ErrorCode.not_found, exc.message, status_code=404) from exc

    session.add(
        OutboxEvent(
            id=new_id("obx"),
            topic="memory.purge",
            # subject_id / forget_generation 一起写上：前者让清理阶段能按主体
            # 兜底脱敏，后者让代次栅栏在调度层有一份可读的快照。
            subject_id=auth.user.subject_id,
            forget_generation=request.generation,
            payload={"tombstone_id": request.tombstone_id},
        )
    )
    # 一次清空整份记忆：只记数量与代次，不记清掉了什么。
    #
    # 字段口径变更（相对软清除时代）：`retracted_count` 换成了
    # `events_cancelled` + `generation` + `tombstone_id`。软清除的"影响行数"
    # 在真删里没有意义——真实删除数在清理阶段才知道，那时另记一条
    # `memory_purged`（见 worker.handle_memory_purge）。
    audit_event(
        "memory_forgotten",
        actor=auth.user.id,
        target_type="subject",
        target_id=auth.user.subject_id,
        attributes={
            "tombstone_id": request.tombstone_id,
            "generation": request.generation,
            "events_cancelled": request.events_cancelled,
            "mode": "purge",
        },
    )
    return {
        "tombstone_id": request.tombstone_id,
        "generation": request.generation,
        "events_cancelled": request.events_cancelled,
        "state": "pending",
    }


@router.get("/memory/purge/status")
async def memory_purge_status(auth: CurrentAuth, session: DbSession) -> dict:
    """最近的记忆清理进度（**不含任何被删内容**）。

    为什么要有这个端点：真删是两段式的，请求返回 `state=pending` 之后，
    用户需要能回答"到底删完了没有"。只说"已提交"等于把不确定性丢给用户。

    返回的每一项都只有计数与状态码：墓碑表本身就不存正文（见
    `MemoryPurgeTombstone` 的注释），这里也不额外拼任何文本。
    """
    from ling.domains.memory.purge import list_tombstones

    rows = await list_tombstones(session, subject_id=auth.user.subject_id, limit=5)
    return {
        "items": [
            {
                "tombstone_id": row.id,
                "state": row.state,
                "requested_at": row.requested_at.isoformat()
                if row.requested_at
                else None,
                "completed_at": row.completed_at.isoformat()
                if row.completed_at
                else None,
                "memories_deleted": int(row.memories_deleted or 0),
                "episodes_deleted": int(row.episodes_deleted or 0),
                "core_deleted": int(row.core_deleted or 0),
                "awareness_deleted": int(row.awareness_deleted or 0),
                "embeddings_deleted": int(row.embeddings_deleted or 0),
                "entities_deleted": int(row.entities_deleted or 0),
                # 检索日志存的是用户原话，单独报——这是"原文真的清掉了吗"的证据。
                "retrieval_logs_deleted": int(row.retrieval_logs_deleted or 0),
                "events_cancelled": int(row.events_cancelled or 0),
                "events_scrubbed": int(row.events_scrubbed or 0),
                "error_code": row.error_code,
            }
            for row in rows
        ],
        "note": (
            "真删是两段式的：请求阶段（同步）已封住读写，清理阶段（后台）物理删除。"
            "state=done 才是真的删完了。"
        ),
    }


# ------------------------------------------------------------------ 关系与情绪


class RelationshipEventBody(BaseModel):
    kind: str
    origin: str = "user_statement"
    source_event_ids: list[str] = Field(min_length=1)
    note: str | None = None
    weight: float = 1.0


@router.get("/relationship")
async def get_relationship(auth: CurrentAuth, session: DbSession, settings: SettingsDep) -> dict:
    service = RelationshipService(session, actor_id=_actor_id(settings))
    current = await service.current(auth.user.subject_id)
    # 保留旧客户端读取的零值与外显提示，has_record 区分未建立和实际零值。
    view = current or RelationshipView.initial(auth.user.subject_id)
    events = await service.recent_events(auth.user.subject_id, limit=10)
    return {
        "has_record": current is not None,
        "familiarity": view.familiarity,
        "trust": view.trust,
        "boundaries": view.boundaries,
        "last_interaction_at": view.last_interaction_at.isoformat()
        if view.last_interaction_at
        else None,
        "external_hint": service.external_hint(view),
        "recent_events": [
            {
                "kind": e.kind,
                "origin": e.origin,
                "weight": e.weight,
                "occurred_at": e.occurred_at.isoformat() if e.occurred_at else None,
            }
            for e in events
        ],
    }


@router.post("/relationship/events")
async def record_relationship_event(
    body: RelationshipEventBody, auth: CurrentAuth, session: DbSession, settings: SettingsDep
) -> dict:
    service = RelationshipService(session, actor_id=_actor_id(settings))
    try:
        event = await service.record_event(
            subject_id=auth.user.subject_id,
            kind=body.kind,
            origin=Origin(body.origin),
            source_event_ids=body.source_event_ids,
            note=body.note,
            weight=body.weight,
        )
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from exc
    return {"event_id": event.id, "kind": event.kind}


@router.get("/affect")
async def get_affect(auth: CurrentAuth, session: DbSession, settings: SettingsDep) -> dict:
    service = AffectService(session, actor_id=_actor_id(settings))
    current = await service.current()
    snapshot = await service.snapshot()
    return {
        "current": {
            "emotion": current.emotion,
            "intensity": current.intensity,
            "tone_hint": current.tone_hint(),
            "cause": current.cause,
        },
        "all": [{"emotion": v.emotion, "intensity": v.intensity} for v in snapshot],
        "note": "情绪只影响措辞，不放宽权限",
    }


# ------------------------------------------------------------------ 世界与活动


@router.get("/world/places")
async def list_places(auth: CurrentAuth, session: DbSession, settings: SettingsDep) -> dict:
    service = WorldService(session, actor_id=_actor_id(settings))
    places = await service.ensure_defaults()
    return {
        "places": [
            {"place_id": p.place_id, "name": p.name, "description": p.description, "items": p.items}
            for p in places
        ]
    }


@router.get("/activity")
async def list_activity(auth: CurrentAuth, session: DbSession, settings: SettingsDep) -> dict:
    from ling.api.routes.life_timeline import viewer_is_owner
    from ling.domains.activity_sources import source_current
    from ling.domains.evidence_kinds import schedule_sources
    from ling.domains.media.library import activity_links
    from ling.infra.agenda_source_refs import stale_schedule_observations
    from ling.infra.video_library import VideoItem, VideoObservation
    from ling.kernel.calendar_lineage import CalendarLineage
    from ling.settings.user_preferences import owner_subject_id

    actor_id = _actor_id(settings)
    service = ActivityService(session, actor_id=actor_id)
    visibility = None if auth.user.role == "owner" else "public"
    now = datetime.now(UTC)
    exclude = None
    if visibility and not viewer_is_owner(
        role=auth.user.role, subject_id=auth.user.subject_id, owner_subject=await owner_subject_id(session),
    ):
        exclude = CalendarLineage(session, actor_id, member_subject_id=auth.user.subject_id, now=now).activity
    current = await service.current(visibility=visibility, exclude=exclude)
    history = await service.history(limit=10, visibility=visibility, exclude=exclude)
    views = {item.activity_id: item for item in [*history, current] if item}
    revoked = await stale_schedule_observations(
        session, actor_id=actor_id, now=now,
        segment_ids=[key for row in views.values() for key in schedule_sources(row)],
    )
    visible = {}
    for key, item in views.items():
        if (video := (item.checkpoint or {}).get("video_session")) and (
            auth.user.role != "owner" or not isinstance(video, dict) or video.get("subject") != auth.user.subject_id
        ):
            continue
        if revoked.intersection(schedule_sources(item)):
            continue
        # A goal in a handed-off activity can quote the original plan or step.
        linked = any(
            isinstance(ref, str) and ref.startswith(("segment:", "work:", "recurrence:"))
            for ref in item.source_event_ids
        )
        if linked and not await source_current(session, await service._get(key), now=now):
            continue
        visible[key] = _activity_dict(item, include_body=auth.user.role == "owner")
    if auth.user.role == "owner":
        links = await activity_links(
            session, actor=actor_id, subject=auth.user.subject_id, activities=list(visible),
        )
        for key, entries in links.items():
            visible[key]["video_items"] = entries
    # Older public reading receipts have no shelf entry. Preserve those. New tracked
    # observations cannot be reconstructed from the checkpoint after removal or hiding.
    tracked = {
        receipt["receipt_ref"] for item_view in visible.values()
        for receipt in (item_view["checkpoint"] or {}).get("public_searches", [])
        if (receipt.get("reading") or {}).get("tracked")
    }
    if tracked:
        retained = set(await session.execute(select(VideoObservation.activity_id, VideoObservation.id)
            .join(VideoItem).where(
                VideoObservation.id.in_(tracked), VideoObservation.activity_id.in_(list(visible)),
                VideoItem.actor_id == actor_id, VideoItem.subject_id == "", ~VideoItem.hidden,
            ))) if auth.user.role == "owner" else set()
        for key, item_view in visible.items():
            checkpoint = item_view["checkpoint"] or {}
            if receipts := checkpoint.get("public_searches"):
                item_view["checkpoint"] = {**checkpoint, "public_searches": [
                    entry for entry in receipts
                    if entry.get("receipt_ref") not in tracked or (key, entry["receipt_ref"]) in retained
                ]}
    return {
        "current": visible.get(current.activity_id) if current else None,
        "history": [visible[a.activity_id] for a in history if a.activity_id in visible],
        "can_manage": auth.user.role == "owner",
        "note": "模拟活动不是现实人体经历；完成必须有证据",
    }


class ActivityTransition(BaseModel):
    to_state: str
    completion_evidence: str | None = None
    checkpoint: dict | None = None


@router.post("/activity/{activity_id}/transition")
async def transition_activity(
    activity_id: str,
    body: ActivityTransition,
    auth: OwnerWrite,
    session: DbSession,
    settings: SettingsDep,
) -> dict:
    service = ActivityService(session, actor_id=_actor_id(settings))
    try:
        current = await service._get(activity_id)
        if current.intent_id or current.kind == "video_browse":
            raise InvalidTransition("独立活动的状态由实际执行回执推进；请使用改期或取消入口")
        view = await service.transition(
            activity_id,
            body.to_state,
            completion_evidence=body.completion_evidence,
            checkpoint=body.checkpoint,
        )
    except (InvalidTransition, KeyError) as exc:
        raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc
    return _activity_dict(view, include_body=True)


def _activity_dict(view, *, include_body: bool = False) -> dict:
    from ling.domains.activity_phrasing import simulation_category
    from ling.domains.evidence_kinds import schedule_choice, schedule_outcome

    checkpoint = view.checkpoint
    outcome = schedule_outcome(view)
    # A public schedule can contain a private body result. Use the same role
    # as /life/body and the timeline without hiding the public activity itself.
    private_action = outcome is not None and schedule_choice(view) == "body" and not include_body
    if checkpoint and ("inspiration" in checkpoint or "video_session" in checkpoint):
        # Only the dedicated owner read may reopen a private draft.
        checkpoint = {k: v for k, v in checkpoint.items() if k in {"step", "goal", "outcome", "not_before"}}
    return {
        "activity_id": view.activity_id,
        "kind": view.kind,
        "state": view.state,
        "place_id": view.place_id,
        "checkpoint": checkpoint,
        "started_at": view.started_at.isoformat() if view.started_at else None,
        "ended_at": view.ended_at.isoformat() if view.ended_at else None,
        "completion_evidence": None if private_action or outcome == "unverified" else view.completion_evidence,
        "simulation_name": simulation_category(view),
        "schedule_outcome": outcome,
        # 前端 ActivityRecord 必填 origin；漏掉会让生活页渲染出空徽标。
        "origin": view.origin,
    }


# ------------------------------------------------------------------ 目标与承诺


class GoalCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=200)
    horizon: Literal["short", "long"] = "short"
    note: str | None = Field(default=None, max_length=800)


class GoalEdit(DirectionChange):
    expected: str = Field(min_length=1, max_length=80)


class CommitmentCreate(BaseModel):
    request_key: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"\S")
    text: str = Field(min_length=1, max_length=1000)
    due_at: datetime
    duration_minutes: int | None = Field(default=None, strict=True, ge=0, description="0 仅提醒，正数预留时段")
    timezone: str = "Asia/Shanghai"
    window_id: str | None = None
    source_event_ids: list[str] = Field(default_factory=list)


@router.get("/goals")
async def list_goals(
    auth: OwnerAuth, session: DbSession, settings: SettingsDep, response: Response,
) -> dict:
    service = GoalsService(session, actor_id=_actor_id(settings))
    response.headers["Cache-Control"] = "private, no-store"
    return {"goals": [asdict(goal) for goal in await service.list_goals()]}


@router.post("/goals")
async def create_goal(
    body: GoalCreate, auth: OwnerWrite, session: DbSession, settings: SettingsDep,
    request_key: str | None = Header(None, alias="Idempotency-Key", min_length=1, max_length=128),
) -> dict:
    await serialize_work(session, _actor_id(settings))
    service = GoalsService(session, actor_id=_actor_id(settings))
    try:
        goal = await service.create_goal(
            title=body.title, horizon=body.horizon, note=body.note or None, request_key=request_key,
        )
    except GoalConflict as exc:
        raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc
    return asdict(goal)


@router.patch("/goals/{goal_id}")
async def revise_goal(
    goal_id: str, body: GoalEdit, auth: OwnerWrite, session: DbSession, settings: SettingsDep,
) -> dict:
    await serialize_work(session, _actor_id(settings))
    service = GoalsService(session, actor_id=_actor_id(settings))
    try:
        goal = await service.update_goal(
            goal_id, expected=body.expected, title=body.title, state=body.state, note=body.note,
        )
    except KeyError as exc:
        raise not_found("方向不可用") from exc
    except GoalConflict as exc:
        raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc
    return asdict(goal)


class GoalForget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected: str = Field(min_length=1, max_length=80)


@router.post("/goals/{goal_id}/forget")
async def forget_goal(
    goal_id: str, body: GoalForget, auth: OwnerWrite, session: DbSession, settings: SettingsDep,
) -> dict:
    await serialize_work(session, _actor_id(settings))
    service = GoalsService(session, actor_id=_actor_id(settings))
    try:
        await service.forget_goal(goal_id, expected=body.expected)
    except KeyError as exc:
        raise not_found("方向不可用") from exc
    except GoalConflict as exc:
        raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc
    return {"forgotten": True}


@router.get("/commitments")
async def list_commitments(
    auth: CurrentAuth,
    session: DbSession,
    settings: SettingsDep,
    state: str | None = None,
) -> dict:
    """承诺列表。**默认只返回仍待履行的 ``active``**。

    契约变更（2026-10）：此前不加状态过滤，``cancelled`` / ``undeliverable``
    会和待履行的一起返回，界面上"已取消的事"看起来和"还欠着的事"一样。
    记录**没有删除**，只是默认可见集收窄；查历史要显式传 ``state``：

    - 不传 → ``active``（待履行）
    - ``?state=cancelled`` / ``undeliverable`` / ``delivered`` / ``missed``
      → 该状态的记录
    - ``?state=all`` → 全部状态（含历史）
    - 其它值 → 422 ``invalid_request``（不静默返回空列表）

    响应新增 ``state_filter`` 回显实际生效的默认值，方便客户端区分
    "没有待履行"和"我查的是历史"。
    """
    service = GoalsService(session, actor_id=_actor_id(settings))
    try:
        items = await service.list_commitments(auth.user.subject_id, state=state)
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from exc
    return {
        "commitments": [
            {
                "commitment_id": c.commitment_id,
                "text": c.text,
                "due_at": c.due_at.isoformat(),
                "duration_minutes": c.duration_minutes,
                "window_id": c.window_id,
                "timezone": c.timezone,
                "state": c.state,
                "delivery_operation_id": c.delivery_operation_id,
                "delivery_state": c.delivery_state,
            }
            for c in items
        ],
        "state_filter": state or "active",
        "note": "提醒送达只说明消息已送到，是否履约仍需核实",
    }


async def _project_commitment(
    session: DbSession, actor: str, view: CommitmentView, *, previous: datetime | None = None,
) -> None:
    try:
        await reconcile_reservation(
            session, actor_id=actor, now=datetime.now(UTC), commitment_id=view.commitment_id,
            due_at=view.due_at, duration_minutes=view.duration_minutes, previous=previous,
            cancelled=view.state == "cancelled",
        )
    except OverflowError as exc:
        raise LingError(ErrorCode.invalid_request, "约定超出可排程的时间范围", status_code=422) from exc


@router.post("/commitments")
async def create_commitment(
    body: CommitmentCreate, auth: CurrentAuth, session: DbSession, settings: SettingsDep
) -> dict:
    actor = _actor_id(settings)
    if body.duration_minutes != 0:
        await lock_calendar(session, actor)
    service = GoalsService(session, actor_id=actor)
    try:
        view = await service.create_commitment(
            subject_id=auth.user.subject_id,
            text=body.text,
            due_at=body.due_at,
            duration_minutes=body.duration_minutes,
            timezone=body.timezone,
            window_id=body.window_id,
            source_event_ids=body.source_event_ids,
            request_key=body.request_key,
        )
    except GoalConflict as exc:
        raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from exc
    if not view.request_replayed:
        await _project_commitment(session, actor, view)
    return {"commitment_id": view.commitment_id, "due_at": view.due_at.isoformat()}


# ------------------------------------------------------------------ 主动性


class SharePauseBody(BaseModel):
    paused: bool
    until: datetime | None = None


class TopicBoundaryBody(BaseModel):
    text: str = Field(min_length=2, max_length=160)
    proactive_only: StrictBool = False


class RelationshipPreferenceEdit(BaseModel):
    state: Literal["active", "disabled"]
    proactive_only: StrictBool | None = None
    text: str | None = Field(default=None, min_length=2, max_length=160)


@router.get("/relationship/preferences")
async def relationship_preferences(auth: CurrentAuth, session: DbSession, settings: SettingsDep) -> dict:
    from ling.domains.relationship.preferences import preference_record, preferences, share_pause

    subject_id = auth.user.subject_id
    pause = await share_pause(session, subject_id)
    rules = await preferences(session, actor_id=_actor_id(settings), subject_id=subject_id)
    return {
        "share_pause": {"paused": pause.paused, "until": pause.until},
        "preferences": [preference_record(row) for row in rules],
    }


@router.put("/relationship/preferences/pause")
async def change_share_pause(body: SharePauseBody, auth: CurrentAuth, session: DbSession) -> dict:
    from ling.domains.relationship.preferences import set_share_pause

    if body.until is not None and (
        not body.paused or body.until.tzinfo is None or body.until <= datetime.now(UTC)
    ):
        raise LingError(ErrorCode.invalid_request, "暂停截止时间必须是带时区的未来时间", status_code=422)
    pause = await set_share_pause(
        session, auth.user.subject_id, paused=body.paused, until=body.until,
    )
    return {"paused": pause.paused, "until": pause.until}


@router.delete("/proactive/{opportunity_id}")
async def cancel_proactive_share(
    opportunity_id: str, auth: CurrentAuth, session: DbSession, settings: SettingsDep,
) -> dict:
    from ling.infra.models import ProactiveOpportunity

    row = await session.get(ProactiveOpportunity, opportunity_id, with_for_update=True, populate_existing=True)
    if row is None or row.subject_id != auth.user.subject_id or row.actor_id != _actor_id(settings) or not row.related_memory_id:
        raise LingError(ErrorCode.not_found, "没有找到这项分享", status_code=404)
    if row.state not in {"candidate", "drafting", "bound_candidate"}:
        if row.state == "rejected" and row.rejected_reason == "用户撤销了这次分享":
            return {"opportunity_id": row.id, "state": "rejected"}
        raise LingError(ErrorCode.conflict, "这项分享已经进入处理或结算", status_code=409)
    row.state = "rejected"
    row.rejected_reason = "用户撤销了这次分享"
    row.draft_text = None
    return {"opportunity_id": row.id, "state": row.state}


@router.post("/relationship/preferences/boundary")
async def add_topic_boundary(
    body: TopicBoundaryBody, auth: CurrentAuth, session: DbSession, settings: SettingsDep,
) -> dict:
    from ling.domains.relationship.preferences import preference_record, save_preference

    try:
        row = await save_preference(
            session, actor_id=_actor_id(settings), subject_id=auth.user.subject_id,
            scope="private", kind="boundary", text=body.text.strip(), state="active",
            proactive_only=body.proactive_only,
        )
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from exc
    await RelationshipService(session, actor_id=_actor_id(settings)).record_event(
        subject_id=auth.user.subject_id, kind="boundary", origin=Origin.user_statement,
        source_event_ids=[f"preference:{row.id}"], apply_to_projection=False,
    )
    return preference_record(row)


@router.patch("/relationship/preferences/{preference_id}")
async def edit_relationship_preference(
    preference_id: str, body: RelationshipPreferenceEdit,
    auth: CurrentAuth, session: DbSession, settings: SettingsDep,
) -> dict:
    from ling.domains.relationship.preferences import (
        normalize_key,
        preference_record,
        preference_view,
    )
    from ling.infra.models import Message, RelationshipPreference

    row = await session.get(RelationshipPreference, preference_id, with_for_update=True)
    if row is None or row.subject_id != auth.user.subject_id or row.actor_id != _actor_id(settings):
        raise LingError(ErrorCode.not_found, "关系设置不可用", status_code=404)
    source = None
    if row.source_message_id is not None:
        source = await session.get(Message, row.source_message_id)
        if (source is None or source.role != "user" or source.sender_subject_id != row.subject_id
                or source.memory_hidden_at or source.retracted_at or source.recalled_at
                or row.scope not in ("private", source.window_id)):
            raise LingError(ErrorCode.not_found, "关系设置不可用", status_code=404)
    previous = preference_view(row, source.text if source else None)
    if row.kind == "boundary":
        row.proactive_only = previous.proactive_only if body.proactive_only is None else body.proactive_only
    elif body.proactive_only is not None:
        raise LingError(ErrorCode.invalid_request, "只有话题设置可以选择适用范围", status_code=422)
    if body.text is not None:
        replacement = body.text.strip()
        key = normalize_key(replacement)
        if not 2 <= len(key) <= 160:
            raise LingError(ErrorCode.invalid_request, "请输入具体的话题或表达", status_code=422)
        if row.kind == "boundary":
            row.key = key
        row.text = replacement
    row.state = body.state
    if previous.state == "pending" and body.state == "active":
        row.updated_at = datetime.now(UTC)
    try:
        await session.flush()
    except IntegrityError as exc:
        constraint = (
            getattr(exc.orig, "constraint_name", None)
            or getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
            or getattr(getattr(exc.orig, "__cause__", None), "constraint_name", None)
        )
        if constraint != "uq_relationship_preference":
            raise
        raise LingError(ErrorCode.conflict, "这个话题已有设置，请直接修改已有条目", status_code=409) from exc
    return preference_record(preference_view(row, source.text if source else None))


class CommitmentMoveBody(BaseModel):
    expected_due_at: datetime
    due_at: datetime


@router.post("/commitments/{commitment_id}/reschedule")
async def reschedule_commitment(
    commitment_id: str, body: CommitmentMoveBody, auth: CurrentAuth,
    session: DbSession, settings: SettingsDep,
) -> dict:
    """仅移动自己待处理的约定，保留原收件人、时区、出处和占用时长。"""
    if body.due_at.tzinfo is None or body.due_at <= datetime.now(UTC):
        raise LingError(ErrorCode.invalid_request, "请提供带时区的未来时间", status_code=422)
    try:
        await lock_calendar(session, settings.actor_id)
        view = await GoalsService(session, actor_id=_actor_id(settings)).reschedule(
            commitment_id, body.due_at, subject_id=auth.user.subject_id, expected_due_at=body.expected_due_at,
        )
    except KeyError as exc:
        raise LingError(ErrorCode.not_found, "约定不可用", status_code=404) from exc
    except GoalConflict as exc:
        raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from exc
    await _project_commitment(session, settings.actor_id, view, previous=body.expected_due_at)
    return {"commitment_id": view.commitment_id, "due_at": view.due_at.isoformat()}


class CommitmentCancelBody(BaseModel):
    reason: str | None = Field(default=None, max_length=500)
    expected_due_at: datetime | None = None


@router.post("/commitments/{commitment_id}/cancel")
async def cancel_commitment(
    commitment_id: str,
    body: CommitmentCancelBody,
    auth: CurrentAuth,
    session: DbSession,
    settings: SettingsDep,
) -> dict:
    """取消承诺（终态，不可再改期）。

    取消是 设计文档 §6.2 里 Commitment 的合法终态之一，
    但原实现没有任何路径能到达它——用户撤回不了自己的承诺。
    """
    try:
        await lock_calendar(session, settings.actor_id)
        view = await GoalsService(session, actor_id=settings.actor_id).cancel(
            commitment_id, subject_id=auth.user.subject_id, reason=body.reason,
            expected_due_at=body.expected_due_at,
        )
    except KeyError as exc:
        raise LingError(ErrorCode.not_found, str(exc), status_code=404) from exc
    except GoalConflict as exc:
        raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from exc
    await _project_commitment(session, settings.actor_id, view)
    return {
        "commitment_id": view.commitment_id,
        "state": view.state,
        "cancel_reason": view.cancel_reason,
    }


@router.get("/proactive")
async def list_proactive(
    request: Request,
    auth: CurrentAuth,
    session: DbSession,
    settings: SettingsDep,
    config: ConfigDep,
    view: str = "participant",
) -> dict:
    from ling.api.deps import authorize_message_view
    from ling.domains.proactive.history import recent_opportunities
    from ling.domains.relationship.preferences import share_pause
    from ling.kernel.proactive.preview import pending_previews

    operator = authorize_message_view(auth, view)
    service = ProactivityService(session, actor_id=_actor_id(settings))
    try:
        effective_dialogue = (await config.effective()).dialogue
    except Exception:  # noqa: BLE001 - 读不到配置就按"未开启"报，不假装已开
        effective_dialogue = None
    pending = await pending_previews(session, service, auth.user.subject_id, config, operator=operator)
    recent = await recent_opportunities(
        session,
        actor_id=_actor_id(settings),
        subject_id=auth.user.subject_id,
        operator=operator,
        preview_ids={item.opportunity_id for item in pending},
    )
    # **必须真的探测**渠道能力，不能硬编码 False。
    # 原来这里写死 False，于是 gate 永远说"当前渠道不支持主动投递"——
    # 无论 OneBot 配置得多完整，主动联系都不可能出现。
    # `proactive_connector()` 看的是能力自检结果：配了变量但平台不给权限
    # 同样返回 None（那种情况下如实标记不可达，不能假装能发）。
    from ling.capabilities.channels import proactive_connector_status

    _connector, _why_not = proactive_connector_status(request.app)
    # 免打扰窗必须来自**已发布配置**，不能留给服务里的默认值：
    # 面板上改了 0-0（关闭）却仍然报「处于勿扰时段（23:00-08:00）」，
    # 用户会以为设置没保存。这里把生效值显式传下去。
    # 日限额同理：不传 policy 时 `gate()` 用默认值 2，于是面板上"今日已达
    # 上限（n/2）"会和用户配的值（例如 5）对不上——一个只在**面板**里生效
    # 的数字，比不显示更糟。免打扰仍显式传（下面两个参数优先于 policy）。
    _qs = getattr(effective_dialogue, "quiet_start_minute", None) if effective_dialogue else None
    _qe = getattr(effective_dialogue, "quiet_end_minute", None) if effective_dialogue else None
    # 必须传用户时区：勿扰时段和"今日已发几条"都按当地作息算。
    # 原来这里什么都没传，于是永远按 UTC——东八区用户的
    # "23:00-08:00 勿扰"实际是 07:00-16:00，白天静音、深夜可打扰。
    #
    # 现在走**唯一解析出口**（DB 偏好 > LING_USER_TIMEZONE > Asia/Shanghai）。
    # 直接读 `settings.user_timezone` 时，没配环境变量就传 None，`gate` 会
    # 把整条主动联系停掉——生活页那句"用户时区未设置"就是这么来的。
    from ling.settings.user_preferences import effective_user_timezone

    subject_timezone = await effective_user_timezone(
        session, subject_id=auth.user.subject_id, env=settings.user_timezone
    )
    pause = await share_pause(session, auth.user.subject_id)
    gate = await service.gate(
        subject_id=auth.user.subject_id,
        quiet_start=time(_qs // 60, _qs % 60) if _qs is not None else None,
        quiet_end=time(_qe // 60, _qe % 60) if _qe is not None else None,
        daily_limit=(
            getattr(effective_dialogue, "proactive_daily_limit", None)
            if effective_dialogue is not None
            else None
        ),
        channel_can_proactive=_connector is not None,
        channel_proactive_reason=_why_not,
        subject_timezone=subject_timezone,
        user_opted_out=pause.paused,
    )
    return {
        "pending": [
            {
                "opportunity_id": o.opportunity_id,
                "kind": o.kind,
                "reason": o.reason,
                # 生成好的开场白；None 表示还没生成（不是"生成了空的"）
                "draft_text": o.draft_text if operator or o.output_modality != "voice" else "",
                "draft_available": o.draft_text is not None,
                "draft_state": o.draft_state,
                "draft_origin": o.draft_origin,
                **({"reconsider_at": o.reconsider_at.isoformat()} if o.reconsider_at else {}),
                "output_modality": o.output_modality,
                "expires_at": o.expires_at.isoformat(),
            }
            for o in pending
        ],
        "recent": recent,
        "gate": gate.allowed,
        "gate_reasons": gate.reasons,
        "share_pause": {"paused": pause.paused, "until": pause.until},
        # 区分实现、已发布设置与本次门控。任何一项都不能证明已送达。
        "delivery_implemented": True,
        "draft_implemented": True,
        "delivery_enabled": bool(effective_dialogue and effective_dialogue.proactive_delivery_enabled),
        "note": (
            "暂时无法读取主动联系设置，已暂停发送。"
            if effective_dialogue is None
            else "主动发送已开启。受勿扰时段、每日限额与渠道能力约束。"
            if effective_dialogue.proactive_delivery_enabled
            else "主动发送已关闭。草稿会保留到过期。"
        ),
    }


# ------------------------------------------------------------------ 授权


class ConsentBody(BaseModel):
    scope: str
    granted: bool
    valid_until: datetime | None = None
    note: str | None = None
    renew_revision: int | None = None


async def _needs_reconfirmation(session: DbSession, subject_id: str, revision: int) -> bool:
    from ling.domains.identity.service import IdentityService
    from ling.infra.models import ActorAccount

    members = await IdentityService(session).subject_group(subject_id)
    return bool(await session.scalar(select(ActorAccount.id).where(
        ActorAccount.subject_id.in_(members), ActorAccount.proof.in_(IdentityService.PROVEN_LEVELS),
        ActorAccount.revoked_at.is_(None), ActorAccount.consent_revision >= revision,
    ).limit(1)))


@router.get("/consents")
async def list_consents(auth: CurrentAuth, session: DbSession) -> dict:
    views = await ConsentService(session).list_all(auth.user.subject_id)
    now = datetime.now(UTC)
    return {
        "consents": [
            {
                "scope": v.scope,
                "granted": v.granted,
                "revision": v.revision,
                "valid_until": v.valid_until.isoformat() if v.valid_until else None,
                "note": v.note,
                **({"needs_reconfirmation": True} if (
                    v.scope == "memory.cross_device" and v.granted and (not v.valid_until or v.valid_until > now)
                    and await _needs_reconfirmation(session, auth.user.subject_id, v.revision)
                ) else {}),
            }
            for v in views
        ],
        "known_scopes": sorted(KNOWN_SCOPES),
        "defaults": {
            "camera": False,
            "location": False,
            "public_publish": False,
            "memory.cross_device": False,
        },
    }


@router.put("/consents")
async def set_consent(body: ConsentBody, auth: CurrentAuth, session: DbSession) -> dict:
    service = ConsentService(session)
    if body.renew_revision is not None:
        from ling.infra.models import ConsentRule

        # Reconfirmation must not restore a revoked grant or extend its original expiry.
        current = await session.scalar(select(ConsentRule).where(
            ConsentRule.subject_id == auth.user.subject_id, ConsentRule.scope == "memory.cross_device",
        ).with_for_update().execution_options(populate_existing=True))
        if (body.scope != "memory.cross_device" or not body.granted or not current or not current.granted
                or current.revision != body.renew_revision
                or (current.valid_until is not None and current.valid_until <= datetime.now(UTC))
                or not await _needs_reconfirmation(session, auth.user.subject_id, current.revision)):
            raise LingError(ErrorCode.conflict, "授权已变化，请刷新后再试", status_code=409)
        body = body.model_copy(update={"valid_until": current.valid_until, "note": current.note})
    try:
        if body.granted:
            view = await service.grant(
                subject_id=auth.user.subject_id,
                scope=body.scope,
                valid_until=body.valid_until,
                note=body.note,
            )
        else:
            view = await service.revoke(
                subject_id=auth.user.subject_id, scope=body.scope, note=body.note
            )
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from exc
    # 授权变更直接决定"她能看什么/能做什么"，是审计里最该有的一类
    audit_event(
        "consent_changed",
        actor=auth.user.id,
        target_type="consent",
        target_id=view.scope,
        attributes={"granted": view.granted, "revision": view.revision},
    )
    return {"scope": view.scope, "granted": view.granted, "revision": view.revision}


# ------------------------------------------------------------------ 知识


class KnowledgeCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: str = Field(min_length=1, max_length=160)
    claim: str = Field(min_length=1, max_length=4000)
    source_url: str | None = None
    source_kind: Literal["user_statement", "verified_source", "external_observation"] = "user_statement"
    ttl_hours: int | None = Field(default=None, ge=1, le=87600)
    visibility: Literal["subject_private", "public"] = "subject_private"
    allow_work: StrictBool = False


class KnowledgeImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=200000)
    ttl_hours: int | None = Field(default=None, ge=1, le=87600)
    visibility: Literal["subject_private", "public"] = "subject_private"
    allow_work: StrictBool = False


class KnowledgeUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_updated_at: AwareDatetime | None = None

    topic: str | None = Field(default=None, min_length=1, max_length=160)
    claim: str | None = Field(default=None, min_length=1, max_length=4000)
    ttl_hours: int | None = Field(default=None, ge=1, le=87600)
    visibility: Literal["subject_private", "public"] | None = None
    allow_work: StrictBool | None = None


def _knowledge_item_dict(k: KnowledgeView) -> dict[str, Any]:
    return {
        "item_id": k.item_id,
        "editable": k.editable,
        "updated_at": k.updated_at.isoformat() if k.updated_at else None,
        "visibility": k.visibility,
        "allow_work": k.allow_work,
        "topic": k.topic,
        "claim": k.claim,
        "source_url": k.source_url,
        "source_kind": k.source_kind,
        "observed_at": k.observed_at.isoformat(),
        "valid_until": k.valid_until.isoformat() if k.valid_until else None,
        "confidence": k.confidence,
        "expired": k.expired,
    }


@router.get("/knowledge")
async def list_knowledge(
    auth: CurrentAuth,
    session: DbSession,
    q: str | None = None,
    include_expired: bool = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> dict:
    items = await KnowledgeService(session).list_items(
        owner_subject_id=auth.user.subject_id,
        q=q,
        include_expired=include_expired,
        limit=limit,
    )
    return {"items": [_knowledge_item_dict(k) for k in items]}


@router.post("/knowledge")
async def add_knowledge(
    body: KnowledgeCreateRequest, auth: CurrentAuth, session: DbSession,
) -> dict:
    try:
        view = await KnowledgeService(session).add(
            topic=body.topic,
            claim=body.claim,
            source_url=body.source_url,
            source_kind=body.source_kind,
            ttl_hours=body.ttl_hours,
            owner_subject_id=auth.user.subject_id,
            visibility=body.visibility,
            allow_work=body.allow_work,
        )
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from exc
    return _knowledge_item_dict(view)


@router.post("/knowledge/import")
async def import_knowledge(
    body: KnowledgeImportRequest, auth: CurrentAuth, session: DbSession,
) -> dict:
    try:
        items = await KnowledgeService(session).import_document(
            owner_subject_id=auth.user.subject_id,
            filename=body.filename,
            content=body.content,
            ttl_hours=body.ttl_hours,
            visibility=body.visibility,
            allow_work=body.allow_work,
        )
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from exc
    return {
        "imported": len(items),
        "items": [_knowledge_item_dict(k) for k in items],
    }


@router.patch("/knowledge/{item_id}")
async def update_knowledge(
    item_id: str, body: KnowledgeUpdateRequest, auth: CurrentAuth, session: DbSession,
) -> dict:
    ttl_arg: Any = body.ttl_hours if "ttl_hours" in body.model_fields_set else ...
    try:
        view = await KnowledgeService(session).update_item(
            item_id,
            owner_subject_id=auth.user.subject_id,
            topic=body.topic,
            claim=body.claim,
            ttl_hours=ttl_arg,
            visibility=body.visibility,
            allow_work=body.allow_work,
            expected_updated_at=body.expected_updated_at,
        )
    except KnowledgeChanged as exc:
        raise LingError(ErrorCode.conflict, "条目已有更新，请重新读取。", status_code=409) from exc
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from exc
    if view is None:
        raise LingError(ErrorCode.not_found, "知识条目不存在", status_code=404)
    return _knowledge_item_dict(view)


@router.delete("/knowledge/{item_id}")
async def delete_knowledge(
    item_id: str, auth: CurrentAuth, session: DbSession, expected_updated_at: AwareDatetime | None = None,
) -> dict:
    try:
        deleted = await KnowledgeService(session).delete_item(
            item_id, owner_subject_id=auth.user.subject_id, expected_updated_at=expected_updated_at,
        )
    except KnowledgeChanged as exc:
        raise LingError(ErrorCode.conflict, "条目已有更新，未删除。", status_code=409) from exc
    if not deleted:
        raise LingError(ErrorCode.not_found, "知识条目不存在", status_code=404)
    return {"item_id": item_id, "deleted": True}


# ------------------------------------------------------------------ 会话隔离与跨会话意识


class IsolationBody(BaseModel):
    mode: str = Field(pattern="^(sealed|per_window|continuous)$")


@router.get("/isolation")
async def get_isolation(auth: CurrentAuth, session: DbSession) -> dict:
    """当前隔离模式与它对各项能力的影响。"""
    from ling.domains.awareness.service import AwarenessService, IsolationMode

    policy = await AwarenessService(session).policy(auth.user.subject_id)
    return {
        "mode": policy.mode.value,
        "revision": policy.revision,
        "modes": [m.value for m in IsolationMode],
        "effects": {
            "long_term_memory": policy.allows_long_term_memory,
            "cross_window_awareness": policy.allows_awareness,
            "handoff_capsule": policy.mode is not IsolationMode.sealed,
        },
        "notes": {
            "sealed": "会话之间完全隔离；不读长期记忆、不读交接胶囊、不积累意识",
            "per_window": "默认：窗口读自己消息 + 本人长期记忆；群聊只读群内可见内容",
            "continuous": "像一个人：知道别处发生过的事实与自己的动作，但按受众裁剪后才可能说出",
        },
    }


@router.put("/isolation")
async def set_isolation(body: IsolationBody, auth: CurrentAuth, session: DbSession) -> dict:
    from ling.domains.awareness.service import AwarenessService, IsolationMode

    policy = await AwarenessService(session).set_mode(
        auth.user.subject_id, IsolationMode(body.mode)
    )
    return {
        "mode": policy.mode.value,
        "revision": policy.revision,
        "invalidated": body.mode == "sealed",
        "note": "切到 sealed 时已有跨会话意识立即失效（不物理删除，保留审计）",
    }


@router.get("/awareness")
async def list_awareness(
    auth: CurrentAuth, session: DbSession, window_id: str | None = None
) -> dict:
    """列出跨会话意识条目。

    ``window_id`` 给出时按该窗口的可见性过滤——这正好演示"数据层拦截"：
    群聊窗口查不到 subject_fact，私聊窗口查不到别的群的内容。
    """
    from ling.domains.awareness.service import AwarenessService
    from ling.domains.memory.purge import has_open_purge

    service = AwarenessService(session)
    policy = await service.policy(auth.user.subject_id)
    # 清理进行中不返回任何条目：它同样是派生记忆，请求到物理删除之间还在库里。
    # 判断放在路由层（而不是 awareness 域里）是因为域边界闸门不允许
    # awareness import memory（ADR-0001 §2）。
    if await has_open_purge(session, subject_id=auth.user.subject_id):
        items = []
        scope = "purge_pending"
    elif window_id:
        window = await ConversationService(session).get_window(
            window_id, subject_id=auth.user.subject_id
        )
        items = await service.visible_for_window(
            subject_id=auth.user.subject_id,
            window_visibility=window.visibility,
            window_id=window_id,
        )
        scope = window.visibility
    else:
        items = [
            *await service.visible_for_window(
                subject_id=auth.user.subject_id,
                window_visibility="subject_private",
                window_id="",
            )
        ]
        scope = "subject_private"
    return {
        "mode": policy.mode.value,
        "scope": scope,
        "items": [
            {
                "item_id": i.item_id,
                "kind": i.kind.value,
                "text": i.text,
                "audience": i.audience.value,
                "created_at": i.created_at.isoformat(),
                "expires_at": i.expires_at.isoformat() if i.expires_at else None,
            }
            for i in items
        ],
        "forbidden_cross_window": sorted(
            __import__(
                "ling.domains.awareness.service", fromlist=["FORBIDDEN_CROSS_WINDOW"]
            ).FORBIDDEN_CROSS_WINDOW
        ),
    }


# ------------------------------------------------------------------ 跨端交接


class HandoffCreate(BaseModel):
    source_window_id: str
    recent_topic: str | None = None
    open_questions: list[str] = Field(default_factory=list)
    short_quote: str | None = None
    ttl_minutes: int = 30


@router.get("/handoff")
async def read_handoff(
    auth: CurrentAuth, session: DbSession, settings: SettingsDep, current_window_id: str
) -> dict:
    from ling.kernel.handoff import HandoffService

    service = HandoffService(session, actor_id=_actor_id(settings))
    view = await service.read(
        subject_id=auth.user.subject_id, current_window_id=current_window_id, validate_window=True,
    )
    if view is None:
        return {
            "capsule": None,
            "note": "没有可用的交接胶囊（未授权跨端、已过期，或只有当前窗口）",
        }
    return {
        "capsule": {
            "capsule_id": view.capsule_id,
            "source_window_id": view.source_window_id,
            "recent_topic": view.recent_topic,
            "open_questions": view.open_questions,
            "short_quote": view.short_quote,
            "expires_at": view.expires_at.isoformat(),
            "remaining_seconds": view.remaining_seconds,
        }
    }


@router.post("/handoff")
async def create_handoff(
    body: HandoffCreate, auth: CurrentAuth, session: DbSession, settings: SettingsDep
) -> dict:
    from ling.kernel.handoff import HandoffService

    service = HandoffService(session, actor_id=_actor_id(settings))
    try:
        view = await service.create(
            subject_id=auth.user.subject_id,
            source_window_id=body.source_window_id,
            recent_topic=body.recent_topic,
            open_questions=body.open_questions,
            short_quote=body.short_quote,
            ttl_minutes=body.ttl_minutes,
        )
    except PermissionError as exc:
        raise LingError(ErrorCode.forbidden, str(exc), status_code=403) from exc
    return {"capsule_id": view.capsule_id, "expires_at": view.expires_at.isoformat()}


@router.delete("/handoff/{capsule_id}")
async def revoke_handoff(
    capsule_id: str, auth: CurrentAuth, session: DbSession, settings: SettingsDep
) -> dict:
    from ling.kernel.handoff import HandoffService

    ok = await HandoffService(session, actor_id=_actor_id(settings)).revoke(
        capsule_id, subject_id=auth.user.subject_id,
    )
    if not ok:
        raise LingError(ErrorCode.not_found, "交接胶囊不存在", status_code=404)
    return {"capsule_id": capsule_id, "revoked": True}


# ------------------------------------------------------------------ 语音


@router.get("/speech")
async def speech_status(auth: CurrentAuth, config: ConfigDep) -> dict:
    """语音现状。**TTS 一栏是按当前已发布配置真的装配出来的。**

    从前这里硬编码 `UnconfiguredSpeechProvider()` 并返回写死的
    `configured: False`——绑了 `speech.tts` 也没有任何代码去读它。
    现在走 `build_tts_provider`，`tts.available` 反映的是「那家适配器到底
    造没造出来」，不再是常量。

    **它仍不等于「她会说话」。** 出站触发链路（`[speak]` → 合成 → 投递）
    还没有生产调用点，`speech.tts` 也仍留在 `RESERVED_PROFILES` 里；
    `tts.outbound_wired` 把这个事实写进响应，别让 `available: true`
    被读成"绑上就能听见"。
    """
    from ling.domains.speech.providers import build_tts_provider
    from ling.ports.speech import SPEECH_PROFILE_REQUIREMENTS

    effective = await config.effective()

    # 密钥**只从库里现读**：`app.state.secret_cache` 是同一个 provider_id 的
    # 一份进程内副本，用 `.get` 兜底会让「缓存里还是旧密钥」盖住「库里已经换成
    # 新密钥」——而这里的代价是拿一把废密钥去碰供应商。查询本身就是一次
    # 主键查找，没有缓存它的理由。
    async def secret_reader(provider_id: str) -> str | None:
        return await config.read_secret(provider_id)

    tts = await build_tts_provider(effective, secret_reader=secret_reader)
    from ling.domains.speech.asr_providers import build_asr_provider

    asr = await build_asr_provider(effective, secret_reader=secret_reader)

    return {
        "configured": tts.ok or asr.ok,
        "provider_id": tts.provider.provider_id,
        "requirements": SPEECH_PROFILE_REQUIREMENTS,
        "status": "语音识别与合成按已发布配置独立装配",
        "asr": {"available": asr.ok, "provider_id": asr.provider_id,
                "model_id": asr.model_id, "kind": asr.kind, "reason": asr.reason,
                "file_input": asr.ok, "realtime_input": False},
        "tts": {
            # 装配结论：真的造出了那家的适配器才为 True。
            "available": tts.ok,
            "implementation": tts.implementation,
            "provider_id": tts.provider_id,
            "model_id": tts.model_id,
            "kind": tts.kind,
            "source": tts.source,
            "reason": tts.reason,
            # 表示 `[speak]` 到合成与渠道投递的生产调用已接通。
            "outbound_wired": True,
        },
        "rules": [
            "ASR partial 只做字幕，不写记忆、不触发工具",
            "只有 final 进入主链",
            "TTS 必须有播放回执才能声称已播放",
            "插话取消旧轮，迟到音频按 turn_id 丢弃",
        ],
    }


# ------------------------------------------------------------------ 核心记忆


class CoreMemoryBody(BaseModel):
    label: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=2000)
    priority: int = Field(default=100, ge=1, le=999)
    # 作用域是契约枚举，用 pattern 写进 /openapi.json；非法值由记忆端点上
    # 的 RequestValidationError 前缀处理器转成统一 ErrorResponse。
    scope: str = Field(default="private", pattern="^(private|group|global)$")


def _core_memory_dict(view: CoreMemoryView) -> dict:
    """核心记忆的公开字段（列表与 PUT 共用，避免两处形状漂移）。"""
    return {
        "core_id": view.core_id,
        "label": view.label,
        "text": view.text,
        "priority": view.priority,
        "scope": view.scope,
        "origin_kind": view.origin_kind,
        **({"source_memory_id": view.source_memory_id} if view.source_memory_id else {}),
        "created_at": view.created_at.isoformat() if view.created_at else None,
        "updated_at": view.updated_at.isoformat() if view.updated_at else None,
    }


@router.get("/core-memory")
async def list_core_memory(auth: CurrentAuth, session: DbSession, config: ConfigDep) -> dict:
    """列出当前主体的全部有效核心记忆，按优先级和标签排序。"""
    from ling.domains.memory.core import DEFAULT_CHAR_BUDGET, CoreMemoryService

    items = await CoreMemoryService(session, policy=(await config.effective()).memory).list_active(
        auth.user.subject_id
    )
    return {
        "items": [_core_memory_dict(item) for item in items],
        "limit": None,
        "char_budget": DEFAULT_CHAR_BUDGET,
        "note": "每轮按作用域和优先级选取，放不下的条目会跳过，原文仍保留。",
    }


@router.put("/core-memory")
async def upsert_core_memory(
    body: CoreMemoryBody, auth: CurrentAuth, session: DbSession, config: ConfigDep,
) -> dict:
    """写入或更新核心记忆（同 label 覆盖，避免互相矛盾的重复条目）。"""
    from ling.domains.memory.core import CoreMemoryService

    try:
        view = await CoreMemoryService(session, policy=(await config.effective()).memory).upsert(
            subject_id=auth.user.subject_id,
            label=body.label,
            text=body.text,
            priority=body.priority,
            scope=body.scope,
        )
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from exc
    return _core_memory_dict(view)


@router.delete("/core-memory/{core_id}")
async def delete_core_memory(core_id: str, auth: CurrentAuth, session: DbSession) -> dict:
    from ling.domains.memory.core import CoreMemoryService

    ok = await CoreMemoryService(session).deactivate(core_id, auth.user.subject_id)
    if not ok:
        raise LingError(ErrorCode.not_found, "核心记忆不存在", status_code=404)
    return {"core_id": core_id, "active": False}


# ------------------------------------------------------------------ 渠道账号绑定


class BindAccountBody(BaseModel):
    connector_instance: str = Field(min_length=1, max_length=64)
    external_account_id: str = Field(min_length=1, max_length=128)
    # 是否已完成控制证明。默认 pending：绑定不等于证明，
    # 未证明的绑定不能用于身份解析（否则"自称"某账号就拿到那个人）。
    proof: str = Field(default="pending", pattern="^(pending|proven|admin)$")
    note: str | None = Field(default=None, max_length=200)


@router.get("/accounts")
async def list_accounts(request: Request, auth: CurrentAuth, session: DbSession) -> dict:
    """列出当前自然人的渠道账号绑定。"""
    from ling.domains.identity.service import IdentityService

    rows = await IdentityService(session).list_accounts(auth.user.subject_id)
    return {
        "accounts": [
            {
                "account_id": row.id,
                "connector_instance": row.connector_instance,
                "external_account_id": row.external_account_id,
                "proof": row.proof,
                "revoked_at": row.revoked_at.isoformat() if row.revoked_at else None,
                "private_route": row.private_route,
            }
            for row in rows
        ]
    }


class MergeSubjectBody(BaseModel):
    """把 source 合并到 target（同一个人）。"""

    source_id: str
    target_id: str


# ------------------------------------------------------------------ 关系（subjects）
#
# 这个列表**天然无界**：`IdentityService.resolve_or_provision` 在群里见到任何
# 一个新账号就建一个 known 级 subject，跑几个群、几周下来就是几千行。原来它
# 一次全吐（2000 行 = 561 KB），前端又给每张卡片渲染一个含全部候选的下拉
# （n² 个 `<option>`），于是「点开关系页就卡死」。
# 现在：**默认只给一页**（50 条），要更多用 `offset` 翻；`total` / `has_more`
# 让调用方知道还剩多少，不用自己猜。
SUBJECTS_LIMIT_DEFAULT = 50
SUBJECTS_LIMIT_MAX = 200


def _escape_like(text: str) -> str:
    """把用户输入转成 `LIKE` 的字面量片段（`\\`、`%`、`_` 都当普通字符）。

    不转义的话，搜 `100%` 会变成"以 100 开头的所有人"，搜 `_` 会匹配任意字符——
    用户看到的结果和他输入的字面意思对不上。
    """
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _account_row(a: object) -> dict:
    return {
        "account_id": a.id,  # type: ignore[attr-defined]
        "connector_instance": a.connector_instance,  # type: ignore[attr-defined]
        "external_account_id": a.external_account_id,  # type: ignore[attr-defined]
        "proof": a.proof,  # type: ignore[attr-defined]
        "revoked": a.revoked_at is not None,  # type: ignore[attr-defined]
    }


async def _merged_member_counts(
    session: DbSession, subject_ids: list[str]
) -> dict[str, tuple[int, int]]:
    """这一页每个 subject 的合并组：**并入了几个身份、一共几个账号**。

    返回 ``{target_id: (身份数, 账号数)}``，一条递归 CTE 沿 `merged_into` 展开。

    ## 口径必须与详情接口一致（这条是回归修出来的）

    早先这里只数**直接**指向本行的记录（`merged_into = 本行`）。单次合并看不出
    问题，**连续合并**就露馅：A(2 个号) 并入 B(1 个号)，随后 B 并入 C(1 个号)。
    此时只有 B 直接指向 C，于是列表说「并入 1 个身份」，而详情接口走
    `IdentityService.subject_group()`——它沿链传递展开——给出 A、B、C 的 4 个账号。
    同一份数据在两个地方各说各的（验收实测：`merged_member_count=1` vs 2 个身份/3 个账号）。

    现在两边都用**传递闭包**：列表用一条递归 CTE（分组很便宜，不能为 50 行各跑
    一次 `subject_group`），详情继续用 `subject_group`。两者算法不同、口径相同。

    ## 为什么不直接调 `subject_group`

    它是逐条主体的异步查询（`canonical_subject` 每步一次 `session.get`，
    再迭代展开）。一页 50 人就是一串往返；而这里要的只是**计数**，
    用 SQL 一条递归 CTE 就能算完。递归有上限（PostgreSQL 不会无限展开），
    `UNION` 去重也顺手挡掉了成环的历史脏数据。

    ## 账号数为什么用 `DISTINCT`

    身份与账号是一对多。不做 `DISTINCT` 时，"一个身份两个号"会让 JOIN 出来两行，
    身份数与账号数同时被放大。`DISTINCT` 是正确性前提，不是优化。
    """
    from sqlalchemy import text

    if not subject_ids:
        return {}

    # 每一步都受 `merged_into` 约束，PostgreSQL 会用到该列上的真实数据；
    # `UNION`（不是 `UNION ALL`）自动去重，历史脏数据成环时不会无限展开。
    closure = text(
        """
        WITH RECURSIVE
        -- 1) 先把每个被查的 id 解析到它的**根**（与 `canonical_subject` 同义：
        --    沿 merged_into 走到底；`UNION` 去重顺带挡掉成环的历史脏数据）。
        roots(requested, node, depth) AS (
            SELECT unnest(CAST(:ids AS varchar[])), unnest(CAST(:ids AS varchar[])), 0
            UNION
            SELECT r.requested, s.merged_into, r.depth + 1
            FROM roots r
            JOIN subjects s ON s.id = r.node
            WHERE s.merged_into IS NOT NULL AND r.depth < 32
        ),
        canonical AS (
            SELECT requested, node AS root
            FROM roots r
            WHERE NOT EXISTS (
                SELECT 1 FROM subjects s WHERE s.id = r.node AND s.merged_into IS NOT NULL
            )
        ),
        -- 2) 从根向下展开整组（与 `subject_group` 的迭代展开同义）。
        closure(root, member) AS (
            SELECT root, root FROM canonical
            UNION
            SELECT c.root, s.id
            FROM closure c
            JOIN subjects s ON s.merged_into = c.member
        ),
        members AS (
            SELECT root, member FROM closure WHERE member <> root
        )
        SELECT
            c.requested AS target_id,
            count(DISTINCT m.member) AS member_count,
            count(DISTINCT a.id) AS account_count
        FROM canonical c
        LEFT JOIN members m ON m.root = c.root
        LEFT JOIN actor_accounts a ON a.subject_id = m.member
        GROUP BY c.requested
        """
    )
    rows = (await session.execute(closure, {"ids": list(subject_ids)})).all()
    return {target: (int(member_count), int(account_count)) for target, member_count, account_count in rows}


def _applies_to_own_row(subject: Subject) -> bool:
    """这一行是不是"拥有者"，即它的汇总值该不该对外声称。

    已被合并的身份（`merged_into` 非空）**不**声称成员：它已经是别人的一部分，
    谈"它并入了谁"没有意义，而且会让调用方误以为它是独立的一组。详情接口对它
    也是先解析到根再展开，与这里一致。
    """
    return subject.merged_into is None


async def _accounts_by_subject(session: DbSession, subject_ids: list[str]) -> dict[str, list[dict]]:
    """只取这一页的账号，仍然是一条 SQL（不是逐条再查）。"""
    from sqlalchemy import select

    from ling.infra.models import ActorAccount

    if not subject_ids:
        return {}
    rows = (
        (
            await session.execute(
                select(ActorAccount)
                .where(ActorAccount.subject_id.in_(subject_ids))
                .order_by(ActorAccount.connector_instance, ActorAccount.external_account_id)
            )
        )
        .scalars()
        .all()
    )
    by_subject: dict[str, list[dict]] = {}
    for a in rows:
        by_subject.setdefault(a.subject_id, []).append(_account_row(a))
    return by_subject


def _subject_row(
    s: Subject,
    by_subject: dict[str, list[dict]],
    merged_counts: dict[str, tuple[int, int]],
    *,
    operator: bool,
) -> dict:
    """一行的对外形状（与 `SubjectRow` 契约同源，见 contracts/v1.py）。"""
    # 只有根（未被合并的行）才报告成员数；被合并的行报 0。
    # 这与详情接口"先解析到根再展开"是同一口径：详情看这一行会给出整组，
    # 但列表里这一行代表的是"已经被并进去的那个身份"本身。
    member_count, member_account_count = (
        merged_counts.get(s.id, (0, 0)) if _applies_to_own_row(s) else (0, 0)
    )
    return {
        "subject_id": s.id,
        "display_name": s.display_name,
        "trust_level": s.trust_level,
        "merged_into": s.merged_into,
        "can_rename": operator and s.merged_into is None,
        "accounts": by_subject.get(s.id, []),
        "merged_member_count": member_count,
        "merged_member_account_count": member_account_count,
    }


async def _subjects_page(
    session: DbSession, where: list, limit: int, offset: int
) -> tuple[Sequence[Subject], int]:
    """按 `Subject.created_at, Subject.id` 的**稳定全序**取一页，并给出总数。

    必须带 `id` 兜底排序：`created_at` 在同一批自动建档里会撞（同一毫秒 / 同一批
    INSERT 的默认值），只按时间排的话翻页会重复或漏行。
    """
    from sqlalchemy import func, select

    from ling.infra.models import Subject

    stmt = select(Subject)
    count_stmt = select(func.count()).select_from(Subject)
    for cond in where:
        stmt = stmt.where(cond)
        count_stmt = count_stmt.where(cond)
    rows = (
        (
            await session.execute(
                stmt.order_by(Subject.created_at, Subject.id).limit(limit).offset(offset)
            )
        )
        .scalars()
        .all()
    )
    total = int((await session.execute(count_stmt)).scalar() or 0)
    return rows, total


@router.get("/accounts/subjects")
async def list_subjects(
    auth: CurrentAuth,
    session: DbSession,
    # 范围在端点里判定（与 `list_memory` 同一个口径）：OpenAPI 只写说明、
    # 不写 minimum/maximum，非法值统一走 422 + 统一错误形状。
    limit: Annotated[
        int,
        Query(description="单次最多返回条数，范围 1..200，默认 50；超出范围返回 422。"),
    ] = SUBJECTS_LIMIT_DEFAULT,
    offset: Annotated[
        int,
        Query(description="跳过前多少条（按创建时间正序），默认 0；负数返回 422。"),
    ] = 0,
    q: Annotated[
        str | None,
        Query(
            description=(
                "按昵称、subject_id 或任一绑定账号的外部 id 在服务端做子串筛选；留空不筛选。"
            ),
        ),
    ] = None,
) -> dict:
    """列出 subject 及其账号与合并状态（分页），给"关系"页面用。

    只读。合并是**人的决定**，系统不自动做——这里只把现状摊开。

    分页是必需的而不是优化：这张表会随"群里见过的人"无界增长。默认一页 50 条，
    `limit` 上限 200；`total` 是**筛选后**的总行数（不是这一页的行数），
    `has_more` 说明 `offset + len(subjects) < total`。

    「合并到谁」的候选**不随整页返回**：`q` 在服务端搜（昵称 / subject_id /
    账号 id），页面按需取前 20 条。把全部候选塞进首屏正是这次卡死的形态之一，
    重演一遍只是把 n 从"几行"换成"几万字节"。
    """
    from sqlalchemy import exists, or_

    from ling.infra.models import ActorAccount, Subject

    if not 1 <= limit <= SUBJECTS_LIMIT_MAX:
        raise LingError(
            ErrorCode.invalid_request,
            f"limit 必须在 1..{SUBJECTS_LIMIT_MAX} 之间",
            status_code=422,
        )
    if offset < 0:
        raise LingError(ErrorCode.invalid_request, "offset 不能为负", status_code=422)

    where: list = []
    needle = (q or "").strip()
    if needle:
        pattern = f"%{_escape_like(needle)}%"
        # 账号匹配用 EXISTS 而不是 JOIN：JOIN 会让"一个人挂两个号"变成两行，
        # 分页和 total 就都错了。
        where.append(
            or_(
                Subject.display_name.ilike(pattern, escape="\\"),
                Subject.id.ilike(pattern, escape="\\"),
                exists().where(
                    ActorAccount.subject_id == Subject.id,
                    ActorAccount.external_account_id.ilike(pattern, escape="\\"),
                ),
            )
        )

    page, total = await _subjects_page(session, where, limit, offset)
    page_ids = [s.id for s in page]
    by_subject = await _accounts_by_subject(session, page_ids)
    merged_counts = await _merged_member_counts(session, page_ids)

    return {
        "schema_version": SCHEMA_VERSION,
        "subjects": [
            _subject_row(
                s, by_subject, merged_counts, operator=auth.user.role in {"owner", "admin"}
            )
            for s in page
        ],
        "limit": limit,
        "offset": offset,
        "total": total,
        "has_more": offset + len(page) < total,
        "q": needle or None,
    }


def _subject_detail_cursor(section: str, row_id: str, at: datetime | None = None) -> str:
    payload = {"section": section, "id": row_id}
    if at is not None:
        payload["at"] = at.isoformat()
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(encoded).decode("ascii").rstrip("=")


def _parse_subject_detail_cursor(
    section: str, cursor: str | None
) -> tuple[str | None, datetime | None]:
    if cursor is None:
        return None, None
    try:
        if len(cursor) > 1024:
            raise ValueError
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        payload = json.loads(raw)
        row_id = payload["id"]
        if (
            payload["section"] != section
            or not isinstance(row_id, str)
            or not 1 <= len(row_id) <= 64
        ):
            raise ValueError
        if section == "accounts":
            return row_id, None
        at = datetime.fromisoformat(payload["at"])
        if at.tzinfo is None:
            raise ValueError
        return row_id, at
    except (
        binascii.Error,
        UnicodeDecodeError,
        json.JSONDecodeError,
        KeyError,
        TypeError,
        ValueError,
    ):
        raise LingError(ErrorCode.invalid_request, "分页位置无效", status_code=422) from None


@router.get("/accounts/subjects/{subject_id}/details")
async def subject_details(
    subject_id: str,
    response: Response,
    auth: CurrentAuth,
    session: DbSession,
    settings: SettingsDep,
    section: Literal["accounts", "interactions", "memories"],
    limit: int = 20,
    cursor: str | None = None,
) -> dict:
    """按需读取一个人的账号、互动或记忆，并在数据库中过滤可见范围。"""
    from sqlalchemy import and_, exists, or_, select

    from ling.domains.identity.service import IdentityService
    from ling.domains.memory.purge import open_purge_subjects
    from ling.domains.memory.service import active_source
    from ling.domains.persona.current import effective_persona_id
    from ling.infra.models import (
        ActorAccount,
        MemoryPurgeTombstone,
        MemoryRow,
        Message,
        RelationshipEvent,
        SessionPolicyRow,
        Subject,
        Turn,
        Window,
    )

    if not 1 <= limit <= 100:
        raise LingError(ErrorCode.invalid_request, "limit 必须在 1..100 之间", status_code=422)
    cursor_id, cursor_at = _parse_subject_detail_cursor(section, cursor)
    response.headers["Cache-Control"] = "no-store"
    subject = await session.get(Subject, subject_id)
    if subject is None:
        raise LingError(ErrorCode.not_found, "身份不存在", status_code=404)

    # 合并只改变账号的归属视图，不向其他主体授予私有内容的权限。
    own_subject = subject_id == auth.user.subject_id
    access = "full"
    # Each section selects a different ORM model, then projects its own fields.
    query: Any
    if section == "accounts":
        group = await IdentityService(session).subject_group(subject_id)
        query = select(ActorAccount).where(ActorAccount.subject_id.in_(list(group)))
        if cursor_id is not None:
            query = query.where(ActorAccount.id > cursor_id)
        query = query.order_by(ActorAccount.id)
    elif section == "interactions":
        if not own_subject:
            return {
                "section": section,
                "access": "restricted",
                "items": [],
                "next_cursor": None,
            }
        query = select(RelationshipEvent).where(
            RelationshipEvent.subject_id == subject_id,
            RelationshipEvent.actor_id == _actor_id(settings),
            # 关系事件本身不带受众。只有能追溯到本人私聊且原消息未撤回的
            # 事件才可展示；缺少轮次或窗口的历史记录保持未知。
            exists().where(
                Turn.id == RelationshipEvent.turn_id,
                Window.id == Turn.window_id,
                Window.subject_id == subject_id,
                Window.actor_id == _actor_id(settings),
                Window.visibility.in_(("subject_private", "window_private", "public")),
                exists().where(
                    Message.turn_id == Turn.id,
                    Message.window_id == Window.id,
                    Message.role == "user",
                    or_(
                        Message.sender_subject_id.is_(None),
                        Message.sender_subject_id == subject_id,
                    ),
                ),
                ~exists().where(
                    Message.turn_id == Turn.id,
                    Message.window_id == Window.id,
                    Message.role == "user",
                    Message.retracted_at.is_not(None),
                ),
            ),
        )
        if cursor_id is not None and cursor_at is not None:
            query = query.where(
                or_(
                    RelationshipEvent.occurred_at < cursor_at,
                    and_(
                        RelationshipEvent.occurred_at == cursor_at,
                        RelationshipEvent.id < cursor_id,
                    ),
                )
            )
        query = query.order_by(RelationshipEvent.occurred_at.desc(), RelationshipEvent.id.desc())
    else:
        group = await IdentityService(session).subject_group(subject_id)
        if own_subject and await open_purge_subjects(session, subject_ids=list(group)):
            return {"section": section, "subject_name": subject.display_name, "access": "purging",
                    "items": [], "next_cursor": None}
        access = "full" if own_subject else "public"
        visible = ("subject_private", "public") if own_subject else ("public",)
        # 两个字段都要核验：从群聊或私聊得来的内容不能仅因 visibility 标为
        # public 就跨来源公开。清理墓碑也参与每次查询，避免清理前残留被读到。
        persona_id = await effective_persona_id(session)
        query = select(MemoryRow).where(
            MemoryRow.subject_id == subject_id,
            active_source(MemoryRow),
            # Global/manual records have no source window. Window-bound evidence must
            # still belong to this actor/persona and be visible at its actual source.
            or_(
                and_(MemoryRow.source_window_id.is_(None), MemoryRow.turn_id.is_(None)),
                exists().where(
                    Window.id == MemoryRow.source_window_id,
                    Window.actor_id == _actor_id(settings), Window.persona_id == persona_id,
                    Window.subject_id == subject_id, Window.visibility.in_(visible),
                ),
            ),
            MemoryRow.retracted.is_(False),
            MemoryRow.archived_at.is_(None),
            MemoryRow.visibility.in_(visible),
            MemoryRow.source_visibility.in_(visible),
            ~exists().where(
                MemoryPurgeTombstone.subject_id.in_(list(group)),
                MemoryPurgeTombstone.state.in_(("pending", "running", "failed")),
            ),
        )
        if not own_subject:
            query = query.where(~exists().where(
                SessionPolicyRow.subject_id == subject_id, SessionPolicyRow.mode == "sealed",
            ))
        if cursor_id is not None and cursor_at is not None:
            query = query.where(
                or_(
                    MemoryRow.created_at < cursor_at,
                    and_(MemoryRow.created_at == cursor_at, MemoryRow.id < cursor_id),
                )
            )
        query = query.order_by(MemoryRow.created_at.desc(), MemoryRow.id.desc())

    rows = list((await session.execute(query.limit(limit + 1))).scalars())
    page = rows[:limit]
    next_cursor = None
    if len(rows) > limit:
        last = page[-1]
        at = None
        if section == "interactions":
            at = last.occurred_at
        elif section == "memories":
            at = last.created_at
        next_cursor = _subject_detail_cursor(section, last.id, at)

    if section == "accounts":
        from ling.domains.conversation.group_directory import speaker_groups

        by_account = await speaker_groups(
            session, subject=auth.user.subject_id, actor=_actor_id(settings), accounts=[a.id for a in page],
        )
        items = [{**_account_row(row), "subject_id": row.subject_id} for row in page]
        for account, item in zip(page, items, strict=True):
            if account.id in by_account:
                item["group_records"] = by_account[account.id]
        if page and auth.user.role == "owner":
            names = {sid: name for sid, name in await session.execute(
                select(Subject.id, Subject.display_name).where(Subject.id.in_({a.subject_id for a in page})),
            )}
            for account, item in zip(page, items, strict=True):
                item["source_name"] = names.get(account.subject_id)
                route = account.private_route or {}
                if route.get("instance") and route.get("receiver"):
                    item["instance"] = route["instance"]
                    item["receiver"] = route["receiver"]
    elif section == "interactions":
        items = [
            {
                "event_id": row.id,
                "kind": row.kind,
                "origin": row.origin,
                "occurred_at": row.occurred_at.isoformat() if row.occurred_at else None,
            }
            for row in page
        ]
    else:
        items = [
            {
                "memory_id": row.id,
                "kind": row.kind,
                "text": row.text,
                "visibility": row.visibility,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "valid_until": row.valid_until.isoformat() if row.valid_until else None,
            }
            for row in page
        ]
    return {
        "section": section, "access": access, "items": items, "next_cursor": next_cursor,
        **({"subject_name": subject.display_name} if section == "memories" else {}),
    }


@router.get("/accounts/subjects/{subject_id}/profile")
async def subject_profile(
    subject_id: str, response: Response, auth: CurrentAuth, session: DbSession, settings: SettingsDep,
) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    service = ProfileService(
        session, _actor_id(settings), auth.user.subject_id,
        owner=auth.user.role == "owner", completed_reply=completed_actor_message,
    )
    return await service.view(subject_id)


@router.patch("/accounts/subjects/{subject_id}/profile")
async def update_subject_profile(
    subject_id: str, body: ProfileUpdate, response: Response, auth: SameOriginWrite,
    session: DbSession, settings: SettingsDep,
) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    service = ProfileService(
        session, _actor_id(settings), auth.user.subject_id,
        owner=auth.user.role == "owner", completed_reply=completed_actor_message,
    )
    return await service.update(subject_id, body)


class RenameSubjectBody(BaseModel):
    display_name: str = Field(max_length=128)


@router.patch("/accounts/subjects/{subject_id}")
async def rename_subject(
    subject_id: str, body: RenameSubjectBody, auth: OwnerWrite, session: DbSession
) -> dict:
    from ling.domains.identity.service import IdentityService

    subject = await IdentityService(session).rename_subject(subject_id, body.display_name)
    return {"subject_id": subject.id, "display_name": subject.display_name}


@router.get("/accounts/subjects/{source_id}/impact")
async def subject_change_impact(
    source_id: str, auth: OwnerAuth, session: DbSession, response: Response, target_id: str | None = None,
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await subject_impact.impact(session, source_id, target_id)
    except ValueError as exc:
        raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc


async def _check_subject_change(session: DbSession, source: str, target: str | None, expected: str) -> dict:
    try:
        current = await subject_impact.impact(session, source, target, lock=True)
    except ValueError as exc:
        raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc
    if expected != f'"{current["revision"]}"':
        raise LingError(ErrorCode.conflict, "账号、归属或涉及的资料已变化，请重新核对", status_code=409)
    return current


@router.post("/accounts/subjects/merge")
async def merge_subjects(
    body: MergeSubjectBody, auth: OwnerWrite, session: DbSession, if_match: str | None = Header(None),
) -> dict:
    """把两个 subject 认成同一个人。**只写一个指针，不搬数据。**

    数据不搬动是为了能拆：拆开时只需要清掉指针，账号和记忆立刻回到原主。
    把 B 的记忆"搬"到 A 名下之后，一行写错就再也分不清谁是谁。
    """
    from ling.api.errors import LingError
    from ling.contracts.v1 import ErrorCode
    from ling.domains.identity.service import IdentityService

    if if_match is not None:
        await _check_subject_change(session, body.source_id, body.target_id, if_match)
    try:
        result = await IdentityService(session).merge_subjects(body.source_id, body.target_id)
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from exc
    return result


@router.post("/accounts/subjects/{source_id}/unmerge")
async def unmerge_subject(
    source_id: str, auth: OwnerWriteAction, session: DbSession, if_match: str | None = Header(None),
) -> dict:
    """把某个 subject 从合并里拆出来。

    除了清指针，还会按 `source_account` 把**合并期间写在别人名下**的记忆
    送回原主——否则拆开之后 A 还会想起 B 说过的话。
    """
    current = await _check_subject_change(session, source_id, None, if_match) if if_match is not None else None
    try:
        result = await subject_split.unmerge_subject(session, source_id)
        if current and result["restored_memories"] != current["restored_memories"]:
            raise LingError(ErrorCode.conflict, "待归还的记忆数量已变化，请重新核对", status_code=409)
        return result
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from exc


@router.post("/accounts/bind")
async def bind_account(body: BindAccountBody, auth: OwnerWrite, session: DbSession) -> dict:
    """绑定渠道账号（QQ 号 / 微信 openid 等）。

    **这一步是 OneBot/QQ 接入的前置条件**：入站事件要先解析成自然人，
    未绑定的账号会被拒（不猜身份）。

    ``proof=pending`` 只能建关系、不能用于身份解析；
    确认账号确实属于本人后再改成 ``proven``（控制证明有人工确认、
    验证码、既有渠道互证等做法，本服务只管记录结果）。
    """
    from ling.api.errors import LingError
    from ling.contracts.v1 import ErrorCode
    from ling.domains.identity.service import IdentityService

    try:
        row = await IdentityService(session).bind_account(
            subject_id=auth.user.subject_id,
            connector_instance=body.connector_instance,
            external_account_id=body.external_account_id,
            proof=body.proof,
        )
    except LingError:
        raise
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from exc
    return {
        "account_id": row.id,
        "connector_instance": row.connector_instance,
        "external_account_id": row.external_account_id,
        "proof": row.proof,
    }


@router.post("/accounts/{account_id}/prove")
async def prove_account(account_id: str, auth: OwnerWriteAction, session: DbSession) -> dict:
    """把绑定标记为已证明（人工确认账号归属后调用）。"""
    from ling.api.errors import LingError
    from ling.contracts.v1 import ErrorCode
    from ling.domains.identity.service import IdentityService

    service = IdentityService(session)
    accounts = await service.list_accounts(auth.user.subject_id)
    match = next((a for a in accounts if a.id == account_id), None)
    if match is None:
        raise LingError(ErrorCode.not_found, "账号绑定不存在", status_code=404)
    if match.private_route and match.private_route.get("instance"):
        if match.revoked_at:
            raise LingError(ErrorCode.conflict, "请从对应接入重新验证本人 QQ", status_code=409)
        return {"account_id": match.id, "proof": match.proof}
    row = await service.bind_account(
        subject_id=auth.user.subject_id,
        connector_instance=match.connector_instance,
        external_account_id=match.external_account_id,
        proof="proven",
    )
    return {"account_id": row.id, "proof": row.proof}


@router.delete("/accounts/{account_id}")
async def unbind_account(
    account_id: str, auth: OwnerWriteAction, session: DbSession, if_match: str | None = Header(None),
) -> dict:
    """解绑。保留 revoked_at 供审计，解绑后不再解析成该自然人。"""
    from ling.api.errors import LingError
    from ling.contracts.v1 import ErrorCode
    from ling.domains.identity.service import IdentityService
    from ling.infra.models import ActorAccount

    service = IdentityService(session)
    await session.get(ActorAccount, account_id, with_for_update=True, populate_existing=True)
    if if_match is None or if_match.startswith('"binding-'):
        from ling.api.routes.onebot_identity import binding_revision

        accounts = await service.list_accounts(auth.user.subject_id)
        account = next((a for a in accounts if a.id == account_id), None)
        if account is None:
            raise LingError(ErrorCode.not_found, "账号绑定不存在", status_code=404)
        if if_match is not None and if_match != f'"{binding_revision(auth.user.subject_id, account)}"':
            raise LingError(ErrorCode.conflict, "绑定已变化，请刷新本人账号后重新核对", status_code=409)
    else:
        from ling.api.routes.onebot_identity import removal_impact

        impact = await removal_impact(session, auth.user.subject_id, account_id)
        if if_match != f'"{impact["revision"]}"':
            raise LingError(ErrorCode.conflict, "绑定或涉及的资料已变化，请重新核对解绑影响", status_code=409)
    await service.revoke_account(account_id)
    return {"account_id": account_id, "revoked": True}


# ------------------------------------------------------------------ 工具


class ToolCallBody(BaseModel):
    """`POST /v1/tools/{id}/call` 的请求体。

    ## 为什么这里**没有** `confirmed` 字段

    原来有一个 ``confirmed: bool = False``，直接透传给
    ``ToolRegistry.call(confirmed=...)``——也就是**请求体自己给自己发确认**。
    那等于把"不可逆动作需要二次确认"这条硬门做成摆设：任何拿到 token 的调用方
    在 body 里写 ``"confirmed": true`` 就能执行撤回这类不可逆工具。今天打不穿
    纯属巧合（``message.recall`` 的 handler 需要 `session` / `connector` 两个
    非 JSON 对象，wire 上给不出来），而"靠 handler 恰好要不到参数"不是防线。

    改成**结构性拒绝**而不是"读到了但忽略"：忽略意味着字段仍在、仍出现在
    ``/openapi.json`` 里，下一个人接一条"顺手用 body.confirmed"的代码时不会有
    任何提示。``extra="forbid"`` 让带这个字段的请求直接 422，且**连 handler 都
    不进**。

    真正的确认入口只有一个：``POST /v1/sessions/{id}/recall-proposals/{pid}/confirm``
    ——那里由**服务端**在用户点击后传 ``confirmed=True``，事实来源是"一条待确认
    的提议行 + owner 本人"，不是请求体里的一个 bool。
    """

    model_config = ConfigDict(extra="forbid")

    args: dict = Field(default_factory=dict)
    window_id: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _reject_self_confirmation(cls, data: object) -> object:
        """带 ``confirmed`` 的请求给一句**能指路**的拒绝。

        结构性拒绝已经在 ``extra="forbid"`` 里了（422、连 handler 都不进），
        但 pydantic 的原话是 "Extra inputs are not permitted"——调用方看到的是
        "你多传了一个字段"，而不是"确认不能在这种请求里给"。这两句的差别决定
        下一个人是去改请求体还是去改确认流程。

        拒绝仍然**必须是拒绝**：这里绝不"读到就忽略"，也不会替调用方改成
        ``False`` 然后继续——那样请求会 200，调用方会以为自己的确认生效了。
        """
        if isinstance(data, dict) and "confirmed" in data:
            raise PublicValidationError(
                "confirmed",
                "这个端点不能自证确认（confirmed 不是请求体字段）："
                "不可逆动作的确认必须走提议端点，"
                "即 POST /v1/sessions/{id}/recall-proposals/{proposal_id}/confirm"
            )
        return data


@router.get("/tools")
async def list_tools(request: Request, auth: CurrentAuth) -> dict:
    """列出已注册工具及其风险等级。

    只读/诊断工具默认可用；不可逆与公开发布默认**不注册**，
    需要显式授权（见 capabilities/tools.py）。
    """
    registry = getattr(request.app.state, "tools", None)
    if registry is None:
        return {"tools": [], "note": "工具注册表未装配"}
    return {
        "tools": [
            {
                "tool_id": spec.tool_id,
                "version": spec.version,
                "description": spec.description,
                "risk": spec.risk.value,
                "requires_confirmation": spec.requires_confirmation,
                "reversible": spec.reversible,
                "timeout_seconds": spec.timeout_seconds,
            }
            for spec in registry.list_specs()
        ]
    }


@router.post("/tools/{tool_id}/call")
async def call_tool(
    tool_id: str,
    body: ToolCallBody,
    request: Request,
    auth: OwnerWrite,
    session: DbSession,
) -> dict:
    """执行工具（**永远以"未确认"身份执行**）。

    工具结果是**不可信数据**（untrusted=True），调用方必须包裹后再进提示。

    ## 只能"提议"，不能"确认"

    这个端点的身份是**模型侧/诊断侧的执行入口**，所以它永远传
    ``confirmed=False``。``requires_confirmation`` 的工具在这里最多走到
    ``needs_confirmation``，绝不真的执行——不可逆动作的确认只能由用户在
    ``/v1/sessions/{id}/recall-proposals/{pid}/confirm`` 点出来。

    请求体里带 ``confirmed`` 会直接 422（``ToolCallBody`` 的
    ``extra="forbid"``），所以"在 wire 上自证确认"这条路口是**关着的**。
    """
    registry = getattr(request.app.state, "tools", None)
    if registry is None:
        raise LingError(ErrorCode.unsupported_capability, "工具注册表未装配", status_code=503)

    spec = next((s for s in registry.list_specs() if s.tool_id == tool_id), None)
    if spec is None:
        raise LingError(
            ErrorCode.unsupported_capability, f"未注册的工具: {tool_id}", status_code=404
        )

    # 工具执行必须过权限硬门（设计文档 §1 第 7 条）：
    # 不可逆动作与公开发布由系统裁决，不由模型或调用方决定。
    # 风险等级映射到动作类别，再按 ConsentService 的实际授权填充上下文。
    from ling.domains.consent.service import ConsentService
    from ling.kernel.policy import PolicyContext, PolicyGate

    grants = await ConsentService(session).granted_scopes(auth.user.subject_id)
    verdict = PolicyGate().evaluate(
        ActionIntent(intent_id=f"tool:{tool_id}", kind=f"tool.{spec.risk.value}"),
        PolicyContext(
            subject_id=auth.user.subject_id,
            window_id=body.window_id or "",
            visibility=Visibility.subject_private,
            is_group=False,
            device_granted="device" in grants,
            publish_granted="public_publish" in grants,
            cross_device_granted="memory.cross_device" in grants,
            camera_granted="camera" in grants,
            location_granted="location" in grants,
        ),
    )
    if not verdict.allowed:
        raise LingError(
            ErrorCode.forbidden,
            "该工具需要额外授权：" + "；".join(verdict.reasons),
            status_code=403,
        )
    # **这个端点永远传 confirmed=False**，不给任何例外。
    #
    # 为什么写死而不是"读一个请求体字段"：见 `ToolCallBody` 的注释。确认这件事
    # 只能由**服务端在用户点击之后**给出，来源是"有一条待确认的提议行 + owner
    # 本人"，而不是调用方在 body 里写的一个 bool。请求体里就算带了
    # ``confirmed``，模型层（``extra="forbid"``）也已经 422 掉了，走不到这里。
    #
    # 需要"用户已确认"的工具必须在 `verdict.requires_confirmation` 这一步就
    # 返回 `needs_confirmation`，并指向 `/v1/sessions/{id}/recall-proposals/{pid}/confirm`。
    if verdict.requires_confirmation:
        # 需要二次确认时**不能**直接执行，把决定权交回用户
        return {
            "tool_id": tool_id,
            "call_id": "",
            "outcome": "needs_confirmation",
            "output": None,
            "detail": (
                "该操作不可逆或会公开发布，需要二次确认；"
                "确认要走提议端点（如 /v1/sessions/{id}/recall-proposals/{pid}/confirm），"
                "不能在这里自证"
            ),
            "untrusted": True,
            "observed_at": datetime.now(UTC).isoformat(),
        }

    result = await registry.call(tool_id, body.args, confirmed=False)
    return {
        "tool_id": result.tool_id,
        "call_id": result.call_id,
        "outcome": result.outcome.value,
        "output": result.output,
        "detail": result.detail,
        "untrusted": result.untrusted,
        "observed_at": result.observed_at.isoformat(),
    }


# ------------------------------------------------------------------ 共处 / 发布 / 语音


class TogetherCreate(BaseModel):
    kind: str = Field(pattern="^(read|watch|listen|game)$")
    title: str = Field(min_length=1, max_length=200)


class PublishDraftBody(BaseModel):
    channel: str = Field(min_length=1, max_length=32)
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=20000)


class SpeechSegmentBody(BaseModel):
    window_id: str
    text: str = Field(min_length=1, max_length=8000)
    kind: str = Field(default="final", pattern="^(partial|final)$")
    turn_id: str | None = None
    model_label: str | None = None


def _together(session: DbSession) -> object:
    """共处服务。

    不再缓存到 `app.state`：服务现在绑在数据库会话上，
    缓存一个实例等于让所有请求共用一个 session——那是并发的坑。
    """
    from ling.capabilities.together import TogetherService

    return TogetherService(session)


def _publishing(request: Request) -> object:
    service = getattr(request.app.state, "publishing", None)
    if service is None:
        from ling.capabilities.publishing import PublishingService

        service = PublishingService(
            capability_enabled=request.app.state.settings.allow_public_publish
        )
        request.app.state.publishing = service
    return service


@router.get("/together")
async def list_together(request: Request, auth: CurrentAuth, session: DbSession) -> dict:
    service = _together(session)
    sessions = await service.list_sessions()  # type: ignore[attr-defined]
    return {
        "sessions": [
            {
                "session_id": s.session_id,
                "kind": s.kind,
                "title": s.title,
                "state": s.state,
                "participants": [p.display_name for p in s.participants],
                "progress": s.progress,
            }
            for s in sessions
        ],
        "note": (
            "共处会话已持久化（重启不丢）。进度只来自客户端真实回报，服务端不猜「看到哪了」。"
        ),
    }


@router.post("/together")
async def create_together(
    body: TogetherCreate, request: Request, auth: CurrentAuth, session: DbSession
) -> dict:
    service = _together(session)
    try:
        created = await service.create(  # type: ignore[attr-defined]
            kind=body.kind,
            title=body.title,
            host_subject_id=auth.user.subject_id,
            host_name=auth.user.display_name,
        )
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from exc
    return {"session_id": created.session_id, "kind": created.kind}


@router.get("/publishing")
async def publishing_status(request: Request, auth: CurrentAuth, session: DbSession) -> dict:
    """发布的授权状态。两层分开报，避免把"宿主有能力"误读成"我已授权"。"""
    from ling.capabilities.publishing import PUBLISH_SCOPE
    from ling.domains.consent.service import ConsentService

    service = _publishing(request)
    capability_enabled = bool(getattr(service, "capability_enabled", False))
    consent = await ConsentService(session).get(auth.user.subject_id, PUBLISH_SCOPE)
    can_publish = capability_enabled and consent.granted
    return {
        "capability_enabled": capability_enabled,
        "consent_granted": consent.granted,
        "consent_valid_until": (
            consent.valid_until.isoformat() if consent.valid_until is not None else None
        ),
        "can_publish": can_publish,
        "note": (
            "两层都要满足：宿主启用发布能力（启动配置 LING_ALLOW_PUBLIC_PUBLISH）"
            f"且你已获授权（授权记录 scope={PUBLISH_SCOPE}）。"
            "授权后每条内容仍需二次确认 + 真实平台回执。"
        ),
    }


@router.post("/publishing/drafts")
async def create_publish_draft(
    body: PublishDraftBody, request: Request, auth: CurrentAuth, session: DbSession
) -> dict:
    from ling.capabilities.publishing import PublishError
    from ling.domains.consent.service import ConsentService

    service = _publishing(request)
    try:
        draft = await service.create_draft(  # type: ignore[attr-defined]
            subject_id=auth.user.subject_id,
            channel=body.channel,
            title=body.title,
            body=body.body,
            consent=ConsentService(session),
        )
    except PublishError as exc:
        raise LingError(ErrorCode.forbidden, str(exc), status_code=403) from exc
    return {"draft_id": draft.draft_id, "state": draft.state.value}


@router.post("/speech/segments")
async def record_speech_segment(
    body: SpeechSegmentBody, auth: CurrentAuth, session: DbSession
) -> dict:
    """记录语音分段。

    **partial 只做字幕，不写记忆、不触发工具**；只有 final 进主链。
    这个约束在 SpeechService 里是硬编码的，不靠调用方自觉。
    """
    from ling.domains.speech.service import SpeechService

    service = SpeechService(session)
    try:
        if body.kind == "final":
            view = await service.record_final(
                window_id=body.window_id,
                text=body.text,
                turn_id=body.turn_id,
                model_label=body.model_label,
            )
        else:
            view = await service.record_partial(
                window_id=body.window_id,
                text=body.text,
                turn_id=body.turn_id,
                model_label=body.model_label,
            )
    except ValueError as exc:
        # 领域层的校验错误必须翻译成契约错误，否则会以 500 漏出去
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from exc
    return {
        "segment_id": view.segment_id,
        "kind": view.kind,
        "text": view.text,
        "note": "partial 不进入认知管线；只有 final 会被当作正式输入",
    }


# ------------------------------------------------------------------ 渠道


@router.get("/attention/stats")
async def attention_stats(auth: CurrentAuth, session: DbSession) -> dict:
    """群聊轮询的影子数据：她的判断分布 + 省了多少次决策调用。

    轮询目前是**影子模式**（只决策不发送），这一页用来判断
    "她的判断像不像人"、要不要开真实发送。
    """
    from sqlalchemy import func, select

    from ling.infra.models import AttentionPollLogRow

    totals = (
        await session.execute(
            select(
                func.count(AttentionPollLogRow.id),
                func.coalesce(func.sum(AttentionPollLogRow.llm_calls), 0),
                func.coalesce(func.sum(AttentionPollLogRow.baseline_calls), 0),
                func.coalesce(func.sum(AttentionPollLogRow.unseen_count), 0),
            )
        )
    ).one()
    polls, calls, baseline, unseen = (int(v or 0) for v in totals)

    by_decision = (
        await session.execute(
            select(AttentionPollLogRow.decision, func.count(AttentionPollLogRow.id)).group_by(
                AttentionPollLogRow.decision
            )
        )
    ).all()

    recent = (
        (
            await session.execute(
                select(AttentionPollLogRow).order_by(AttentionPollLogRow.polled_at.desc()).limit(20)
            )
        )
        .scalars()
        .all()
    )
    return {
        "polls": polls,
        "unseen_total": unseen,
        "llm_calls": calls,
        # 逐条处理的影子基线；两者相减就是省下的决策次数
        "baseline_calls": baseline,
        "saved_calls": max(0, baseline - calls),
        "by_decision": {str(k): int(v) for k, v in by_decision},
        "recent": [
            {
                "window_id": r.window_id,
                "polled_at": r.polled_at.isoformat() if r.polled_at else None,
                "unseen_count": r.unseen_count,
                "decision": r.decision,
                "reason": r.reason,
            }
            for r in recent
        ],
        "note": (
            "影子模式：只决策不发送。llm_calls 只统计「要不要说」的判断；"
            "「说什么」的生成是另一次调用。"
        ),
    }


@router.get("/channels")
async def list_channels(request: Request, auth: CurrentAuth, settings: SettingsDep, session: DbSession) -> dict:
    from connectors.wechat import describe_account_types

    from ling.capabilities.channels import channel_connectivity

    connectivity = await channel_connectivity(session, settings=settings, app=request.app)
    onebot = next(item for item in connectivity if item["channel"] == "onebot")
    runtime = getattr(request.app.state, "connector_runtime", None)
    caps = [c.capabilities() for c in runtime.connectors("onebot")] if runtime else []
    return {
        "web": {"enabled": True, "status": "Web 已实测", "capabilities": ["text", "streaming"]},
        "onebot": {
            "enabled": any(c.enabled for c in caps),
            "status": "已配置，连接详情请查看接入设置" if onebot["configured"] else "尚未配置接入",
            "capabilities_readonly": {
                "supports_group": any(c.enabled and c.supports_group for c in caps),
                "supports_proactive": onebot["proactive_ready"],
            },
            "note": "实际接收和发送还需核对当前实例、登录账号和操作权限。",
        },
        "qq": {
            "enabled": settings.qq_enabled,
            "status": "已实现未测试（W1 只开发）",
            "blocked_by": "需要 QQ 官方 appid/secret 与已开通的私聊/群聊权限",
            "note": "QQ 官方自 2025-04-21 起不再提供主动推送，主动能力必须以账号探测为准",
        },
        # QQ 官方机器人是**另一条**接入路径（openid 身份 + Webhook），
        # 与上面的 `qq`（旧的 W1 骨架）不是同一个东西，也不共用入口。
        "qqbot": {
            "enabled": settings.qqbot_enabled,
            "status": (
                "Webhook 模式，未与真实平台联调（本仓库无凭据）"
                if settings.qqbot_enabled
                else "未启用（LING_QQBOT_ENABLED=0）"
            ),
            "capabilities_readonly": _qqbot_capabilities(settings),
            "blocked_by": (
                "需要开放平台的 app_id/client_secret 与 BotSecret；"
                "被动回复有次数与时效限制，主动推送需单独申请权限"
            ),
            "note": (
                "openid 不是 QQ 号：同一个人在不同机器人下 openid 不同，也拿不到 QQ 号。"
                "能力位是权限探测结果，只读展示。"
            ),
        },
        "wechat": {
            "enabled": settings.wechat_enabled,
            "status": "已实现未测试（W2 只开发）",
            "account_types": describe_account_types(),
            "blocked_by": "需要确定账号类型并取得对应资质",
        },
        "embodiment": {
            "enabled": True,
            "status": "已实现未测试（协议层）",
            "blocked_by": "需要手机/VR/桌面设备联调",
        },
    }


def _qqbot_capabilities(settings: Settings) -> dict:
    """QQ 官方机器人的能力位（只读）。

    从连接器自检读，而不是把开关原样抄一遍：`supports_proactive` 反映的是
    平台权限，配置里写 1 也未必真能发——界面必须看到同一份判定结果。
    凭据不全时返回"未配置"，而不是编一组默认值。
    """
    from ling.capabilities.channels import qqbot_config

    try:
        config = qqbot_config(settings)
    except Exception as exc:  # noqa: BLE001 - 读配置失败按未配置处理
        return {"configured": False, "detail": f"配置读取失败（{type(exc).__name__}）"}
    return {
        "configured": config.configured,
        "sandbox": config.sandbox,
        "supports_private": True,
        "supports_group": config.supports_group,
        "supports_proactive": config.supports_proactive,
        "supports_media": config.supports_media,
        "max_text_length": config.max_text_length,
        "webhook_signing_configured": bool(config.bot_secret or config.webhook_public_key_hex),
    }
