"""Owner console for videos. A GET never triggers discovery, playback or a model call."""

from __future__ import annotations

from asyncio import timeout
from contextlib import contextmanager
from dataclasses import asdict
from math import ceil
from typing import Literal

import sqlalchemy as sa
from fastapi import APIRouter, Form, Query, Response, UploadFile
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from ling.api.deps import ConfigDep, DbSession, SettingsDep
from ling.api.errors import LingError, forbidden, invalid, not_found
from ling.api.guards import OwnerAuth, OwnerWrite, OwnerWriteAction, OwnerWriteUpload
from ling.capabilities.web_search import search_sources
from ling.contracts.v1 import ErrorCode
from ling.domains.awareness.service import AwarenessService
from ling.domains.media import library, local_clips
from ling.domains.media.video import MAX_FRAMES, MAX_VIDEO_BYTES, VideoReadError, ffmpeg_available
from ling.domains.world import bili_watch, douyin_player
from ling.domains.world.bili_video import (
    BiliRateLimitedError,
    BiliVideoClient,
    BiliVideoError,
    parse_video_input,
    watch_video,
)
from ling.infra.models import ActivityRow, Window, WindowDialogueOverride, utcnow
from ling.infra.video_library import VideoItem, VideoObservation, VideoSamples
from ling.kernel import video_popular, video_reading, video_review, video_sessions
from ling.kernel.private_practice import emergency_stopped
from ling.kernel.video_sources import resolve

router = APIRouter(prefix="/media/videos", tags=["media"])
Platform = Literal["bilibili", "douyin"]
Filter = Literal["all", "pending", "continue", "saved", "favorite", "history", "hidden", "links", "local", "feed"]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Links(Input):
    links: list[str] = Field(min_length=1, max_length=8)


class Materials(Links):
    expected_cid: int | None = Field(None, strict=True, gt=0)


class Add(Links):
    action: Literal["suggest", "save"]
    message: str = Field(default="", max_length=300)
    expected_cids: list[int | None] | None = Field(default=None, max_length=8)


class Change(Input):
    revision: int = Field(strict=True, ge=1)
    action: Literal["save", "unsave", "favorite", "unfavorite", "hide", "unhide", "withdraw", "remove"]
    suggestion_id: str | None = None
    start_sec: int | None = Field(None, strict=True, ge=0)


class Discover(Input):
    source: Literal["search", "popular", "related"]
    query: str = Field(default="", max_length=100)
    bvid: str = ""
    page: int = Field(default=1, strict=True, ge=1, le=2147483647)


class Invite(Input):
    request_id: str = Field(min_length=1, max_length=128, pattern=r"^[0-9a-zA-Z._-]+$")
    item_id: str | None = None
    replay: bool = False
    start_sec: int | None = Field(None, strict=True, ge=0)
    popular_page: int | None = Field(None, strict=True, ge=1, le=2147483647)


class Command(Input):
    action: Literal["pause", "resume", "end"]
    version: int = Field(strict=True, ge=0)


async def _session_view(db, row: ActivityRow):
    summary = video_sessions.summary(row)
    scope = row.checkpoint[video_sessions.KEY]
    ids = list(dict.fromkeys(q["item"] for q in scope["queue"] if not q.get("done")))
    items = {i.id: i for i in await db.scalars(library.query_items(
        row.actor_id, scope["subject"], scope["platform"],
    ).where(VideoItem.id.in_(ids), ~VideoItem.hidden))}
    summary["items"] = await _entries(db, [items[i] for i in ids if i in items])
    if summary["current"] not in items:
        summary["current"] = None
    return summary


@contextmanager
def shelf_errors():
    try:
        yield
    except library.ShelfChanged as exc:
        raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc


def _can_search(config, settings) -> bool:
    return "bilibili" in search_sources(config.dialogue, settings.brave_search_api_key)


async def _entries(session, items):
    picks = await library.picks_for(session, items)
    latest = await library.latest(session, items)
    clips = [item.id for item in items if item.details["kind"] == "clip"]
    points = dict((await session.execute(sa.select(VideoSamples.item_id, VideoSamples.positions_ms).where(
        VideoSamples.item_id.in_(clips),
    ))).all()) if clips else {}
    return [
        {**library.present(item, picks.get(item.id, [])), "latest": latest.get(item.id),
         "can_continue": bool(video_reading.available(item, 0)),
         **({"local_points_ms": points[item.id]} if item.id in points else {})}
        for item in items
    ]


def _readable(platform, settings):
    if platform == "bilibili" and not settings.bili_watch_enabled:
        raise forbidden("B 站视频读取未启用，仍可查看已有片库")


@router.get("/{platform}")
async def overview(
    platform: Platform, auth: OwnerAuth, session: DbSession, settings: SettingsDep,
    config: ConfigDep, response: Response,
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    actor, subject = settings.actor_id, auth.user.subject_id
    cfg = await config.effective()
    with shelf_errors():
        await library.generation(session, subject)
    scope = library.query_items(actor, subject, platform)
    pending = scope.where(library.pending(), ~VideoItem.hidden).order_by(
        VideoItem.updated_at.desc(), VideoItem.id.desc(),
    )
    recent = scope.where(VideoItem.last_seen_at.is_not(None), ~VideoItem.hidden).order_by(
        VideoItem.last_seen_at.desc(), VideoItem.id.desc(),
    )
    queued = list(await session.scalars(pending.limit(8)))
    history = list(await session.scalars(recent.limit(3)))
    running = await video_sessions.active(session, actor)
    active = running.checkpoint[video_sessions.KEY] if running else {}
    own = active.get("subject") == subject
    last = await session.scalar(sa.select(ActivityRow).where(
        ActivityRow.actor_id == actor, ActivityRow.visibility == "actor_private",
        ActivityRow.state.in_(("completed", "cancelled")),
        ActivityRow.checkpoint[video_sessions.KEY]["platform"].as_string() == platform,
        ActivityRow.checkpoint[video_sessions.KEY]["subject"].as_string() == subject,
    ).order_by(ActivityRow.updated_at.desc()).limit(1))
    return {
        "platform": platform,
        "session": await _session_view(session, running) if running and own and active["platform"] == platform else None,
        "last_session": video_sessions.summary(last) if last else None,
        "other_platform": active.get("platform") if own and active.get("platform") != platform else None,
        "capabilities": {
            "search": platform == "bilibili" and _can_search(cfg, settings),
            "read": platform == "bilibili" and settings.bili_watch_enabled,
            "local_clips": platform == "douyin" and ffmpeg_available(),
            "can_analyze_uploads": bool(await video_sessions.clip_consent(session, subject, cfg)),
            "account": False,
        },
        "pending": await _entries(session, queued), "recent": await _entries(session, history),
    }


@router.post("/{platform}/sessions")
async def invite(
    platform: Platform, body: Invite, auth: OwnerWrite, session: DbSession, settings: SettingsDep, config: ConfigDep,
) -> dict:
    _readable(platform, settings)
    if body.start_sec is not None and (not body.item_id or platform != "bilibili"):
        raise invalid("请指定保留了起点的 B 站分集")
    if emergency_stopped(settings):
        raise forbidden("自主工具已暂停")
    if body.popular_page is not None and (
        platform != "bilibili" or not video_popular.enabled(settings, await config.effective())
    ):
        raise forbidden("浏览热门需要启用 B 站搜索与视频读取")
    subject = auth.user.subject_id
    if platform == "douyin" and not await video_sessions.clip_consent(session, subject, await config.effective()):
        raise forbidden("请在权限与隐私中核对媒体描述和外部上传授权")
    with shelf_errors():
        row = await video_sessions.begin(
            session, actor=settings.actor_id, subject=subject, platform=platform, now=utcnow(),
            item_id=body.item_id, request_id=body.request_id, replay=body.replay, start_sec=body.start_sec,
            popular_page=body.popular_page,
        )
    return await _session_view(session, row)


@router.post("/{platform}/sessions/{activity_id}")
async def control(
    platform: Platform, activity_id: str, body: Command, auth: OwnerWrite, session: DbSession, settings: SettingsDep,
) -> dict:
    row = await session.get(ActivityRow, activity_id, with_for_update=True)
    if not row or row.actor_id != settings.actor_id or not video_sessions.is_session(row):
        raise not_found()
    scope = row.checkpoint[video_sessions.KEY]
    if scope["platform"] != platform or scope["subject"] != auth.user.subject_id:
        raise not_found()
    with shelf_errors():
        await video_sessions.command(session, row, body.action, body.version, utcnow())
    return await _session_view(session, row)


@router.get("/{platform}/items")
async def list_items(
    platform: Platform, auth: OwnerAuth, session: DbSession, settings: SettingsDep, response: Response,
    view: Filter = "all", q: str = Query("", max_length=120),
    before: str | None = None, limit: int = Query(30, ge=1, le=100),
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    base = library.query_items(settings.actor_id, auth.user.subject_id, platform)
    query = base
    if view in {"saved", "favorite", "hidden"}:
        query = query.where(getattr(VideoItem, view))
    elif view == "pending":
        query = query.where(library.pending(), ~VideoItem.hidden)
    elif view == "history":
        query = query.where(VideoItem.last_seen_at.is_not(None))
    elif view == "continue":
        query = query.where(~VideoItem.hidden, library.unfinished())
    elif view in {"links", "local", "feed"}:
        if platform != "douyin":
            raise invalid("预览片单仅用于抖音和自有素材")
        kinds = {"links": ["link"], "local": ["clip", "album"], "feed": ["link", "clip", "album"]}
        query = query.where(~VideoItem.hidden, VideoItem.details["kind"].as_string().in_(kinds[view]))
    if term := q.strip():
        query = query.where(library.matches(term))
    order = VideoItem.last_seen_at if view == "history" else VideoItem.updated_at
    if before:
        anchor = await session.scalar(base.where(VideoItem.id == before))
        if not anchor or not (time := getattr(anchor, order.key)):
            raise invalid("片库已更新，请从头查看")
        query = query.where(sa.tuple_(order, VideoItem.id) < (time, before))
    items = list(await session.scalars(query.order_by(order.desc(), VideoItem.id.desc()).limit(limit + 1)))
    return {
        "items": await _entries(session, items[:limit]),
        "next": items[limit - 1].id if len(items) > limit else None,
    }


@router.get("/{platform}/history")
async def history(
    platform: Platform, auth: OwnerAuth, session: DbSession, settings: SettingsDep, response: Response,
    q: str = Query("", max_length=120), kind: Literal["intro", "frames", "album", "subtitles"] | None = None,
    source: Literal["owner", "autonomous", "popular"] | None = None,
    start: AwareDatetime | None = None, end: AwareDatetime | None = None,
    before: str | None = None, limit: int = Query(30, ge=1, le=100),
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    if start and end and start >= end:
        raise invalid("请检查查询的起止时间")
    with shelf_errors():
        await library.generation(session, auth.user.subject_id)
        return await library.history(
            session, actor=settings.actor_id, subject=auth.user.subject_id, platform=platform, term=q.strip(),
            kind=kind, source=source, start=start, end=end, before=before, limit=limit,
        )


@router.get("/{platform}/items/{item_id}")
async def detail(
    platform: Platform, item_id: str, auth: OwnerAuth, session: DbSession, settings: SettingsDep,
    response: Response, before: str | None = None, activity_id: str | None = Query(None, min_length=1, max_length=64),
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    item = await session.scalar(library.query_items(
        settings.actor_id, auth.user.subject_id, platform,
    ).where(VideoItem.id == item_id))
    if not item:
        raise not_found("这条记录已不可用")
    query = sa.select(VideoObservation).where(VideoObservation.item_id == item.id)
    if activity_id is not None:
        query = query.where(VideoObservation.activity_id == activity_id)
    if before:
        anchor = await session.scalar(query.where(VideoObservation.id == before))
        if not anchor:
            raise invalid("记录已更新，请从头查看")
        query = query.where(sa.tuple_(VideoObservation.created_at, VideoObservation.id) < (anchor.created_at, before))
    rows = list(await session.scalars(query.order_by(
        VideoObservation.created_at.desc(), VideoObservation.id.desc(),
    ).limit(31)))
    return {
        "item": (await _entries(session, [item]))[0],
        "history": [library.visible_evidence(r) for r in rows[:30]],
        "next": rows[29].id if len(rows) > 30 else None,
    }


@router.get("/{platform}/reviews/{observation_id}")
async def preview_review(
    platform: Platform, observation_id: str, auth: OwnerAuth, session: DbSession, settings: SettingsDep,
    config: ConfigDep, response: Response,
) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    actor, subject = settings.actor_id, auth.user.subject_id
    with shelf_errors():
        seen, item = await video_review.witness(
            session, actor=actor, subject=subject, observation_id=observation_id, watch=settings.bili_watch_enabled,
        )
    if item.platform != platform:
        raise not_found()
    if not (await AwarenessService(session).policy(subject)).allows_long_term_memory:
        raise LingError(ErrorCode.conflict, "当前隔离模式不允许引用过去的记录", status_code=409)
    cfg = await config.effective()
    rows = await session.execute(sa.select(Window, WindowDialogueOverride.overrides).outerjoin(
        WindowDialogueOverride, WindowDialogueOverride.window_id == Window.id,
    ).where(
        Window.actor_id == actor, Window.subject_id == subject, Window.channel == "web",
        Window.visibility == "subject_private", ~Window.archived, Window.contact_unavailable_reason.is_(None),
        Window.recovery_owner_subject_id.is_(None),
    ).order_by(Window.updated_at.desc(), Window.id))
    return {
        "id": seen.id, "title": item.title, "page": item.details.get("page"), "at": seen.created_at,
        "evidence": library.visible_evidence(seen)["evidence"],
        "windows": [{"id": window.id, "title": window.title} for window, overrides in rows
                    if video_review.window_persona(cfg, overrides) == seen.persona_id],
        "can_create": cfg.persona_id == seen.persona_id,
    }


@router.post("/{platform}/resolve")
async def resolve_links(
    platform: Platform, body: Links, auth: OwnerWrite, session: DbSession, settings: SettingsDep,
) -> dict:
    _readable(platform, settings)
    await session.commit()
    lines = await resolve(platform, body.links)
    return {"results": [
        {"line": r.line, "issue": r.issue, "parts": r.parts, **(r.source.preview() if r.source else r.correction or {})}
        for r in lines
    ]}


@router.post("/{platform}/items")
async def add_items(
    platform: Platform, body: Add, auth: OwnerWrite, session: DbSession, settings: SettingsDep,
) -> dict:
    _readable(platform, settings)
    if body.expected_cids is not None and len(body.expected_cids) != len(body.links):
        raise invalid("分集与链接数量不符")
    if platform == "douyin" and body.action != "save":
        raise invalid("抖音链接只可保存到片库，原站内容不会交给模型")
    actor, subject = settings.actor_id, auth.user.subject_id
    with shelf_errors():
        gen = await library.generation(session, subject)
        await session.commit()
        lines = await resolve(platform, body.links)
        await library.generation(session, subject, expected=gen)
        await library.lock_shelf(session, actor)
        results: list[dict] = []
        for r in lines:
            expected = body.expected_cids[r.line - 1] if body.expected_cids else None
            if not r.source:
                results.append({"line": r.line, "issue": r.issue})
                continue
            if expected is not None and expected != r.source.details.get("cid"):
                results.append({"line": r.line, "issue": "分集已变更，请重新确认"})
                continue
            try:
                item, changed = await library.add(
                    session, actor, subject, r.source, action=body.action, message=body.message,
                )
            except library.ShelfChanged as exc:
                results.append({"line": r.line, "issue": str(exc)})
                continue
            results.append({"line": r.line, "item_id": item.id, "changed": changed, "start_sec": r.source.start_sec})
    return {"results": results}


@router.post("/{platform}/items/{item_id}")
async def change_item(
    platform: Platform, item_id: str, body: Change, auth: OwnerWrite, settings: SettingsDep, session: DbSession,
) -> dict:
    actor, subject = settings.actor_id, auth.user.subject_id
    with shelf_errors():
        await library.lock_shelf(session, actor)
        item = await session.scalar(library.query_items(actor, subject, platform).where(
            VideoItem.id == item_id,
        ).with_for_update())
        if not item:
            raise not_found("这条记录已不可用")
        if body.start_sec is not None and body.action != "unsave":
            raise invalid("单独移除起点时请使用移出稍后看")
        await library.change(session, item, body.revision, body.action, body.suggestion_id, body.start_sec)
    return {"item": (await _entries(session, [item]))[0] if body.action != "remove" else None}


@router.post("/bilibili/discover")
async def discover(
    body: Discover, auth: OwnerWrite, settings: SettingsDep, config: ConfigDep, session: DbSession,
) -> dict:
    if not _can_search(await config.effective(), settings):
        raise forbidden("请先在工具设置中启用 B 站搜索")
    if body.source == "search" and (not body.query or not body.query.isprintable()):
        raise invalid("请输入搜索词")
    related = ""
    if body.source == "related":
        ref = parse_video_input(body.bvid)
        if not ref or not ref.bvid:
            raise invalid("请选择有效的 BV 号")
        related = ref.bvid
    await session.commit()
    try:
        async with BiliVideoClient.anonymous_search_client() as client:
            hits, more = await client.discover(
                page=body.page, query=body.query if body.source == "search" else "",
                related=related,
            )
    except BiliRateLimitedError as exc:
        raise LingError(
            ErrorCode.rate_limited, f"B 站限制了此来源，请至少 {ceil(exc.retry_after_sec)} 秒后再试",
            status_code=429, retriable=True,
        ) from exc
    except (BiliVideoError, TimeoutError) as exc:
        raise LingError(ErrorCode.provider_unavailable, "当前无法获取 B 站内容，请稍后重试", status_code=503) from exc
    if not _can_search(await config.effective(), settings):
        raise forbidden("B 站搜索权限已变更")
    unique = {hit["url"]: hit for hit in hits}
    return {"items": list(unique.values()), "next": body.page + 1 if more and unique else None}


@router.post("/douyin/items/{item_id}/preview")
async def douyin_preview(
    item_id: str, auth: OwnerWriteAction, settings: SettingsDep, session: DbSession, response: Response,
) -> dict:
    """An explicit request for a browser-only player. No episode, model input or watch receipt."""
    response.headers["Cache-Control"] = "private, no-store"
    subject = auth.user.subject_id
    lookup = sa.select(VideoItem.source_key).where(
        VideoItem.id == item_id, VideoItem.actor_id == settings.actor_id, VideoItem.subject_id == subject,
        VideoItem.platform == "douyin", VideoItem.details["kind"].as_string() == "link", ~VideoItem.hidden,
    )
    with shelf_errors():
        generation = await library.generation(session, subject)
        key = await session.scalar(lookup)
        if not key:
            raise not_found("这条抖音分享已不可用")
        if key.startswith("note:"):
            raise invalid("图文请直接去抖音查看")
        await session.commit()
        try:
            player = await douyin_player.preview(key)
        except douyin_player.Unavailable as exc:
            raise LingError(ErrorCode.provider_unavailable, str(exc), status_code=503) from exc
        await library.generation(session, subject, expected=generation)
        if await session.scalar(lookup) != key or not await video_sessions.owner_current(session, subject):
            raise not_found("这条抖音分享已不可用")
        return asdict(player)


@router.post("/bilibili/materials")
async def materials(body: Materials, auth: OwnerWrite, session: DbSession, settings: SettingsDep) -> dict:
    _readable("bilibili", settings)
    if len(body.links) != 1 or not (ref := parse_video_input(body.links[0])):
        raise invalid("请指定一条 B 站视频")
    await session.commit()
    try:
        async with timeout(bili_watch.WATCH_TIMEOUT_SECONDS), bili_watch._open_client() as client:
            digest = await watch_video(ref, client=client, expected_cid=body.expected_cid)
    except (BiliVideoError, TimeoutError) as exc:
        raise LingError(ErrorCode.provider_unavailable, "读取视频资料失败", status_code=503) from exc
    if "part_changed" in digest.missing:
        raise LingError(ErrorCode.conflict, "原站分集已变更，请重新选集后再查看", status_code=409)
    if any(reason.endswith("_rate_limited") for reason in digest.missing) and not digest.available:
        raise LingError(ErrorCode.rate_limited, "B 站暂时限制读取，请稍后重试", status_code=429)
    if not digest.available:
        raise not_found("当前无法读取这条作品的资料")
    return {
        "title": digest.title, "comments": digest.hot_comments, "danmaku": digest.danmaku_summary,
        "subtitles": [asdict(cue) for cue in digest.subtitle_excerpt], "intro": digest.description_summary,
        "missing": list(digest.missing),
    }


@router.post("/douyin/local")
async def add_clip(
    auth: OwnerWriteUpload, settings: SettingsDep, session: DbSession,
    files: list[UploadFile], title: str = Form(..., max_length=180),
    authorized: bool = Form(...), message: str = Form("", max_length=300),
) -> dict:
    """User supplied material, independent of any Douyin account or search permission."""
    actor, subject = settings.actor_id, auth.user.subject_id
    if not authorized:
        raise forbidden("仅限你有权提供并交给模型分析的素材")
    if not title.strip() or not title.isprintable() or "\x00" in message:
        raise invalid("请填写有效的标题和留言")
    if not 1 <= len(files) <= MAX_FRAMES:
        raise invalid(f"请一次上传一段视频或最多 {MAX_FRAMES} 张图片")
    with shelf_errors():
        gen = await library.generation(session, subject)
        await session.commit()
        remaining = MAX_VIDEO_BYTES
        data = []
        for file in files:
            part = await file.read(remaining + 1)
            remaining -= len(part)
            if remaining < 0:
                raise invalid("每份素材合计不能超过 20 MiB")
            data.append(part)
        try:
            kind, digest, positions, frames = await local_clips.samples(data)
        except (VideoReadError, TimeoutError, OSError, ValueError) as exc:
            raise invalid("无法读取素材，请检查文件格式、时长和解码支持") from exc
        await library.generation(session, subject, expected=gen)
        await library.lock_shelf(session, actor)
        source = library.Source(
            "douyin", f"{kind}:{digest}", title.strip(), "",
            {"kind": kind, "samples": len(frames)},
        )
        item, changed = await library.add(session, actor, subject, source, action="suggest", message=message)
        if not await session.scalar(sa.select(VideoSamples.item_id).where(VideoSamples.item_id == item.id)):
            session.add(VideoSamples(item_id=item.id, frames=frames, positions_ms=positions))
    return {"item_id": item.id, "changed": changed}


@router.get("/douyin/local/{item_id}/{index}")
async def sample_image(
    item_id: str, index: int, auth: OwnerAuth, session: DbSession, settings: SettingsDep,
) -> Response:
    if not 1 <= index <= MAX_FRAMES:
        raise not_found()
    image = await session.scalar(sa.select(VideoSamples.frames[index]).join(
        VideoItem, VideoItem.id == VideoSamples.item_id,
    ).where(
        VideoItem.id == item_id, VideoItem.platform == "douyin",
        VideoItem.subject_id == auth.user.subject_id, VideoItem.actor_id == settings.actor_id,
    ))
    if not image:
        raise not_found("这张样本已不可用")
    return Response(content=image, media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})
