"""Preview and confirm a personal AstrBot memory import."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from tempfile import TemporaryFile
from time import perf_counter
from typing import Annotated, BinaryIO, Literal
from urllib.parse import unquote

from fastapi import APIRouter, Depends, Header, Request, Response
from pydantic import BaseModel, ValidationError
from sqlalchemy.exc import DBAPIError
from starlette.concurrency import run_in_threadpool

from ling.api.deps import AuthContext, ConfigDep, DbSession
from ling.api.errors import LingError
from ling.api.guards import OwnerWriteGuard
from ling.audit import audit_event
from ling.capabilities.channels import onebot_config
from ling.config import Settings
from ling.contracts.v1 import ErrorCode
from ling.domains.identity.service import IdentityService
from ling.domains.memory import archive_formats, archive_gists
from ling.domains.memory import astrbot_import as importer
from ling.domains.memory.purge import has_open_purge
from ling.domains.memory.service import MemoryService
from ling.infra.models import utcnow
from ling.infra.security import load_signing_root_key
from ling.logging_setup import emit_event
from ling.settings.connector_fields import SCOPE_ONEBOT
from ling.settings.connector_instances import DEFAULT_INSTANCE_ID, ConnectorInstanceService
from ling.settings.connector_overrides import resolve_field_values

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/memory/import", tags=["memory"])
UPLOAD_PATHS = ("/v1/memory/import/preview", "/v1/memory/import/commit")
CONTENT_TYPE = "application/x-ndjson"
OwnerImport = Annotated[AuthContext, Depends(OwnerWriteGuard(content_type=CONTENT_TYPE))]

_FILE_BODY = {
    "requestBody": {"required": True, "content": {CONTENT_TYPE: {
        "schema": {"type": "string", "format": "binary"},
    }}},
}
_ERRORS = {
    "invalid_encoding": (422, ErrorCode.invalid_request, "导入文件需要使用 UTF-8 编码"),
    "unsupported_archive": (422, ErrorCode.invalid_request, "请选择我会牢牢记住你、LivingMemory 的导出文件或 Ling 迁移 JSONL"),
    "incomplete_archive": (422, ErrorCode.invalid_request, "文件长度、记录数或访问规则与导出声明不一致，请检查原文件"),
    "invalid_library": (422, ErrorCode.invalid_request, "来源库名称最多 64 个字符，请勿使用控制字符"),
    "qq_binding_required": (
        409, ErrorCode.conflict, "请先确认此 QQ 已绑定到你在 Ling 的自然人",
    ),
    "astrbot_source_unmatched": (
        422, ErrorCode.invalid_request, "没有找到与你已绑定 QQ 对应的私聊记忆来源",
    ),
    "invalid_source_pair": (
        422, ErrorCode.invalid_request, "请填写两个不同的 QQ 号，分别对应你本人和旧 Bot",
    ),
    "memory_purge_in_progress": (409, ErrorCode.conflict, "记忆正在清理，请稍后重新预览"),
    "preview_invalid": (409, ErrorCode.conflict, "预览已失效，请重新预览"),
}


class PreviewOut(importer.ImportCounts):
    destination: importer.Destination
    binding_id: str
    binding_namespace: str
    accepted: int
    sample: list[importer.ImportSample]
    confirmation_token: str | None
    expires_at: datetime | None
    windows: list[dict[str, str]]
    window_id: str | None
    gist_mode: str
    can_consolidate: bool


class SourceChoicesOut(BaseModel):
    sources: list[dict[str, str]]


class BindingChoicesOut(BaseModel):
    bindings: list[dict[str, str]]


class CommitOut(importer.ImportCounts):
    destination: importer.Destination
    imported: int
    queued: int


async def _destination(
    session: DbSession, target: importer.ImportTarget, enabled: bool, window_id: str | None, archive: importer.Archive,
) -> tuple[importer.ImportTarget, list[dict[str, str]]]:
    from dataclasses import replace

    from ling.domains.memory.archive_lineage import plan_restrictions

    target = await plan_restrictions(session, archive, target)
    choices = await archive_gists.destinations(
        session, target.destination.subject_id, actor=target.actor_id, persona=target.persona_id,
    ) if enabled else []
    dest = archive_gists.choose(choices, window_id)
    if window_id and not dest:
        raise importer.ArchiveError("preview_invalid")
    if dest:
        target = replace(target, window_id=dest.window.id, window_stamp=dest.stamp)
    return target, [d.public() for d in choices]


def _public_error(exc: importer.ArchiveError) -> LingError:
    status, code, message = _ERRORS[exc.detail]
    return LingError(code, message, status_code=status, detail=exc.detail)


@asynccontextmanager
async def _uploaded_archive(
    request: Request, settings: Settings, timing: importer.ArchiveTiming,
) -> AsyncIterator[tuple[BinaryIO, str, importer.ArchiveHeader | importer.AstrBotNativeHeader, archive_formats.Inventory]]:
    # Use the data volume: /tmp may be a memory-backed filesystem in Compose.
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    with TemporaryFile(dir=settings.data_dir) as file, TemporaryFile(dir=settings.data_dir) as normalized:
        # This is stream wait + disk spool + hashing, not pure network time.
        with timing.stage("upload"):
            async for chunk in request.stream():
                if chunk:
                    timing.received_bytes += len(chunk)
                    await run_in_threadpool(file.write, chunk)
                    digest.update(chunk)
        with timing.stage("header"):
            await run_in_threadpool(file.seek, 0)
            records, header, inventory = await run_in_threadpool(
                archive_formats.prepare, file, normalized, settings.data_dir,
            )
        yield records, digest.hexdigest(), header, inventory


def _log_archive_timing(
    timing: importer.ArchiveTiming,
    *,
    started: float,
    phase: Literal["preview", "commit"],
    outcome: Literal["processed", "choose_source", "rejected", "failed", "incomplete"],
) -> None:
    emit_event(
        logger, logging.INFO, event_name="memory_archive_import_timing",
        message="旧记忆导入分阶段计时",
        attributes={
            "phase": phase, "outcome": outcome, "received_bytes": timing.received_bytes,
            "duration_ms": round((perf_counter() - started) * 1_000, 2),
            **{f"{name}_ms": round(seconds * 1_000, 2) for name, seconds in timing.seconds.items()},
        },
    )


def _requested_source(request: Request) -> importer.SourcePair | None:
    owner_qq = request.headers.get("X-Ling-Import-Owner-QQ")
    bot_qq = request.headers.get("X-Ling-Import-Bot-QQ")
    if owner_qq is None and bot_qq is None:
        return None
    try:
        return importer.SourcePair.model_validate({
            "owner_qq": owner_qq, "bot_qq": bot_qq or "",
            "persona_id": unquote(request.headers.get("X-Ling-Import-Persona", "")),
        })
    except ValidationError as exc:
        raise importer.ArchiveError("invalid_source_pair") from exc


def _library(request: Request) -> str:
    value = unquote(request.headers.get("X-Ling-Import-Library", "")).strip()
    if len(value) > 64 or (value and not value.isprintable()):
        raise importer.ArchiveError("invalid_library")
    return value


async def _source(
    request: Request, file: BinaryIO, timing: importer.ArchiveTiming, session: DbSession,
    auth: AuthContext, namespaces: set[str],
) -> importer.SourcePair | SourceChoicesOut:
    requested = _requested_source(request)
    if requested and "X-Ling-Import-Persona" in request.headers:
        return requested
    owners = await IdentityService(session).proven_login_account_ids(auth.user.subject_id, namespaces)
    if not owners or (requested and requested.owner_qq not in owners):
        raise importer.ArchiveError("qq_binding_required")
    with timing.stage("source_discovery"):
        choices = await run_in_threadpool(importer.find_native_sources, file, owners)
    if requested:
        choices = [item for item in choices
                   if item.owner_qq == requested.owner_qq and item.bot_qq in ("", requested.bot_qq)]
        if not choices:
            return requested  # A group-only export needs the owner's explicit selection.
        choices = [item.model_copy(update={"bot_qq": requested.bot_qq}) for item in choices]
    if not choices:
        raise importer.ArchiveError("astrbot_source_unmatched")
    if len(choices) > 1:
        return SourceChoicesOut(sources=[item.model_dump(exclude_defaults=True) for item in choices])
    return choices[0]


async def _onebot_namespaces(session: DbSession, settings: Settings) -> set[str]:
    instances = await ConnectorInstanceService(session).list_instances(scope=SCOPE_ONEBOT)
    ids = {DEFAULT_INSTANCE_ID, *(instance.instance_id for instance in instances)}
    baseline = onebot_config()
    values = set()
    for instance_id in ids:
        resolved = await resolve_field_values(
            session, scope=SCOPE_ONEBOT, instance_id=instance_id, settings=settings, onebot=baseline,
        )
        values.add(str(resolved.get("LING_ONEBOT_INSTANCE_ID")))
    return values


async def _resolve_target(
    session: DbSession, auth: AuthContext, source: importer.SourcePair, onebot_namespaces: set[str],
    settings: Settings, *, persona_id: str, include_group: bool, library: str, lock: bool = False,
    binding_id: str | None = None,
) -> importer.ImportTarget:
    subject, binding = await IdentityService(session).resolve_proven_login_binding(
        subject_id=auth.user.subject_id,
        connector_instances=onebot_namespaces,
        external_account_id=source.owner_qq,
        binding_id=binding_id,
        lock=lock,
    )
    if await has_open_purge(session, subject_id=subject.id):
        raise importer.ArchiveError("memory_purge_in_progress")
    return importer.ImportTarget(
        destination=importer.Destination(
            subject_id=subject.id, display_name=subject.display_name,
            qq=source.owner_qq, bot_qq=source.bot_qq,
        ),
        binding_id=binding.id,
        binding_revision=binding.updated_at.isoformat(),
        forget_generation=subject.forget_generation,
        actor_id=settings.actor_id,
        persona_id=persona_id,
        instance_id=binding.connector_instance,
        include_group=include_group,
        source_persona=source.persona_id, library=library,
    )


@router.post("/preview", response_model=PreviewOut | SourceChoicesOut | BindingChoicesOut, openapi_extra=_FILE_BODY)
async def preview(
    request: Request, response: Response, auth: OwnerImport, session: DbSession, config: ConfigDep,
    include_group: bool = False, window_id: str | None = None,
    binding_id: str | None = None,
) -> PreviewOut | SourceChoicesOut | BindingChoicesOut:
    settings: Settings = request.app.state.settings
    response.headers["Cache-Control"] = "no-store"
    timing, started = importer.ArchiveTiming(), perf_counter()
    outcome: Literal["processed", "choose_source", "rejected", "incomplete"] = "incomplete"
    try:
        async with _uploaded_archive(request, settings, timing) as (file, digest, header, inventory):
            namespaces = await _onebot_namespaces(session, settings)
            source = None
            if isinstance(header, importer.AstrBotNativeHeader):
                selection = await _source(request, file, timing, session, auth, namespaces)
                if isinstance(selection, SourceChoicesOut):
                    outcome = "choose_source"
                    return selection
                source = selection
            archive = importer.open_archive(file, digest=digest, header=header, source=source, inventory=inventory)
            with timing.stage("authorization"):
                if not binding_id:
                    bindings = await IdentityService(session).login_choices(
                        auth.user.subject_id, namespaces, archive.source.owner_qq,
                    )
                    if len(bindings) > 1:
                        outcome = "choose_source"
                        return BindingChoicesOut(bindings=[{
                            "id": item.id, "namespace": item.connector_instance,
                            "receiver": (item.private_route or {}).get("receiver") or "",
                            "account": item.external_account_id,
                        } for item in bindings])
                effective = await config.effective()
                target = await _resolve_target(
                    session, auth, archive.source, namespaces, settings, persona_id=effective.persona_id,
                    include_group=include_group, library=_library(request), binding_id=binding_id,
                )
                reviewed_at = utcnow().replace(microsecond=0)
                target, windows = await _destination(session, target, effective.memory.can_consolidate, window_id, archive)
                retention = MemoryService(session, policy=effective.memory).write_retention_days()
            result = await importer.process_archive(
                session, archive=archive, target=target, now=reviewed_at, retention_days=retention,
                timing=timing,
            )
        outcome = "processed"
    except importer.ArchiveError as exc:
        outcome = "rejected"
        raise _public_error(exc) from None
    finally:
        _log_archive_timing(timing, started=started, phase="preview", outcome=outcome)

    expires = utcnow().replace(microsecond=0) + importer.TOKEN_TTL
    return PreviewOut(
        **result.counts.model_dump(),
        destination=target.destination,
        binding_id=target.binding_id, binding_namespace=target.instance_id,
        windows=windows, window_id=target.window_id,
        gist_mode=effective.memory.gist_mode, can_consolidate=effective.memory.can_consolidate,
        accepted=result.accepted,
        sample=result.sample,
        confirmation_token=importer.sign_confirmation(
            load_signing_root_key(settings),
            user_id=auth.user.id, target=target, digest=archive.digest,
            reviewed_at=int(reviewed_at.timestamp()), expires=int(expires.timestamp()), retention_days=retention,
        ) if result.writable else None,
        expires_at=expires if result.writable else None,
    )


@router.post("/commit", response_model=CommitOut, openapi_extra=_FILE_BODY)
async def commit(
    request: Request, response: Response, auth: OwnerImport, session: DbSession, config: ConfigDep,
    token: Annotated[str, Header(alias="X-Ling-Import-Token")] = "",
    include_group: bool = False, window_id: str | None = None,
    binding_id: str | None = None,
) -> CommitOut:
    settings: Settings = request.app.state.settings
    submitted_at = utcnow()
    timing, started = importer.ArchiveTiming(), perf_counter()
    outcome: Literal["processed", "rejected", "failed", "incomplete"] = "incomplete"
    try:
        if not token:
            raise importer.ArchiveError("preview_invalid")
        async with _uploaded_archive(request, settings, timing) as (file, digest, header, inventory):
            namespaces = await _onebot_namespaces(session, settings)
            source = None
            if isinstance(header, importer.AstrBotNativeHeader):
                if not _requested_source(request):
                    raise importer.ArchiveError("preview_invalid")
                selection = await _source(request, file, timing, session, auth, namespaces)
                if isinstance(selection, SourceChoicesOut):
                    raise importer.ArchiveError("preview_invalid")
                source = selection
            archive = importer.open_archive(file, digest=digest, header=header, source=source, inventory=inventory)
            with timing.stage("authorization"):
                effective = await config.effective()
                target = await _resolve_target(
                    session, auth, archive.source, namespaces,
                    settings, persona_id=effective.persona_id, include_group=include_group, library=_library(request),
                    binding_id=binding_id, lock=True,
                )
                target, _ = await _destination(session, target, effective.memory.can_consolidate, window_id, archive)
                retention = MemoryService(session, policy=effective.memory).write_retention_days()
                reviewed_at = importer.check_confirmation(
                    load_signing_root_key(settings),
                    token=token, user_id=auth.user.id, target=target, digest=archive.digest,
                    now=submitted_at, retention_days=retention,
                )
            result = await importer.process_archive(
                session, archive=archive, target=target, now=utcnow(), retention_days=retention,
                reviewed_at=reviewed_at, write=True, timing=timing,
            )
        with timing.stage("db_commit"):
            await session.commit()
        outcome = "processed"
    except importer.ArchiveError as exc:
        outcome = "rejected"
        raise _public_error(exc) from None
    except DBAPIError as exc:
        outcome = "failed"
        logger.error("写入迁移记忆失败（%s）", type(exc).__name__)
        raise LingError(
            ErrorCode.internal, "导入未完成，可以重试", status_code=500, retriable=True,
        ) from None
    finally:
        _log_archive_timing(timing, started=started, phase="commit", outcome=outcome)

    if result.writable:
        audit_event(
            "memory_imported", actor=auth.user.id, target_type="subject",
            target_id=target.destination.subject_id,
            attributes={
                "imported": result.accepted,
                "duplicates": result.counts.duplicates,
                "skipped": result.counts.skipped,
                "speaker_links": result.counts.speaker_links,
            },
        )
    response.headers["Cache-Control"] = "no-store"
    return CommitOut(
        **result.counts.model_dump(),
        destination=target.destination, imported=result.accepted,
        queued=result.counts.experiences if target.window_id else 0,
    )
