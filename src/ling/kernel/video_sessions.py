"""One persisted viewing activity per actor. Checkpoints contain references, never private materials."""

from __future__ import annotations

from datetime import datetime, timedelta
from hashlib import sha256

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.activity.service import ActivityService
from ling.domains.activity_promises import on_completion
from ling.domains.consent.service import ConsentService
from ling.domains.evidence_kinds import EvidenceKind
from ling.domains.media import library
from ling.domains.media.describe import VIDEO_PROFILE
from ling.domains.media.slot import DEFAULT_LEASE_SECONDS
from ling.domains.memory.self_timeline import SelfTimelineService
from ling.infra.models import ActivityRow, IdempotencyKey, LiveSessionRow, User
from ling.infra.security import new_id
from ling.infra.video_library import VideoItem
from ling.kernel import activity_continuity as continuity
from ling.kernel import video_popular, video_reading
from ling.settings.user_preferences import owner_subject_id

KIND = "video_browse"
ACTION = "video_library"
KEY = "video_session"
ACTIVE = ("running", "paused")
IDEMPOTENCY = "video.invitation"


def is_session(row: ActivityRow) -> bool:
    return bool(
        row.visibility == "actor_private" and (row.kind == KIND or row.intent_id)
        and isinstance(row.checkpoint.get(KEY), dict)
    )


async def active(db, actor: str, *, lock: bool = False) -> ActivityRow | None:
    query = sa.select(ActivityRow).where(
        ActivityRow.actor_id == actor, ActivityRow.state.in_(ACTIVE),
        ActivityRow.visibility == "actor_private",
        sa.or_(ActivityRow.kind == KIND, ActivityRow.intent_id.is_not(None)),
        ActivityRow.checkpoint[KEY]["platform"].as_string().is_not(None),
    ).order_by(ActivityRow.updated_at.desc()).limit(1)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return await db.scalar(query)


def claim_expired(claim: dict, now: datetime) -> bool:
    # Keep the original recovery window for sessions started before per-stage leases.
    seconds = claim.get("lease_seconds", DEFAULT_LEASE_SECONDS)
    return now >= datetime.fromisoformat(claim["at"]) + timedelta(seconds=seconds)


async def recover(db, actor: str, now: datetime) -> None:
    """A dead worker must not leave its claim visible as a live viewing session."""
    row = await active(db, actor)
    if not row:
        return
    state = row.checkpoint[KEY]
    token = state.get("claim")
    stale = token and claim_expired(token, now)
    if not stale and await owner_current(db, state["subject"]):
        try:
            if await library.generation(db, state["subject"]) == state["generation"]:
                return
        except library.ShelfChanged:
            pass
    row = await db.get(ActivityRow, row.id, with_for_update=True, populate_existing=True)
    if not row or row.state not in ACTIVE or row.checkpoint[KEY] != state:
        return
    if stale:
        await pause(db, row, "上次执行未完成，确认后可继续", now)
    else:
        await end(db, row, now, "原来的授权或资料已不可用", cancelled=True)


async def live(db, actor) -> bool:
    return bool(await db.scalar(sa.select(LiveSessionRow.id).where(
        LiveSessionRow.actor_id == actor, LiveSessionRow.state.in_(("starting", "live", "stopping")),
    )))


async def owner_current(db, subject: str) -> bool:
    return bool(subject and await db.scalar(sa.select(User.id).where(
        User.subject_id == subject, User.role == "owner", ~User.disabled,
    ).limit(1)))


async def clip_consent(db, subject: str, config) -> tuple[int, int] | None:
    consent = ConsentService(db)
    if not await consent.is_active(subject, "media.inbound"):
        return None
    inbound = await consent.get(subject, "media.inbound")
    provider = config.providers.get(config.resolve_profile(VIDEO_PROFILE).provider_id or "")
    external = provider and provider.kind not in {"fake", "local"}
    if external and not await consent.is_active(subject, "media_upload"):
        return None
    upload = await consent.get(subject, "media_upload")
    return inbound.revision, upload.revision if external else 0


async def candidates(
    db: AsyncSession, actor: str, subject: str, platform: str,
    *, item_id: str | None = None, replay: bool = False, start_sec: int | None = None,
) -> list[dict]:
    base = library.query_items(actor, subject, platform).where(
        ~VideoItem.hidden, VideoItem.details["kind"].as_string() != "link",
    )
    pinned = None
    if item_id:
        pinned = await db.scalar(base.where(VideoItem.id == item_id))
        if not pinned:
            raise library.ShelfChanged("这条内容已移除、隐藏或只能在原站打开")
    # The model sees a short list, never the full archive. Preserve distinct requested positions.
    choices: list[dict] = []
    query = base.where(library.waiting()).order_by(
        library.pending().desc(), VideoItem.last_seen_at.desc().nulls_last(), VideoItem.updated_at.asc(), VideoItem.id,
    )
    offset = 0
    while len(choices) < 8:
        batch = list(await db.scalars(query.limit(8).offset(offset)))
        items = [v for v in batch if v is not pinned]
        if pinned and not offset:
            items.insert(0, pinned)
        by_item = await library.picks_for(db, items)
        for item in items:
            picks = {p.start_sec: p for p in by_item.get(item.id, []) if p.state == "pending"}
            saved = library.saved_starts(item)
            starts = list(dict.fromkeys([*picks, *saved]))
            resume = not picks and not (item is pinned and (start_sec is not None or replay)) and any(
                "next_sec" in p or "earlier_sec" in p for p in item.progress.values()
            )
            if resume:
                # Continue is separate from any optional bookmarks. Explicit points still win.
                starts = list(dict.fromkeys([0, *starts]))
            if item is pinned and start_sec is not None:
                if start_sec not in starts:
                    raise library.ShelfChanged("指定起点已撤回，请重新选择")
                starts = [start_sec]
            for start in starts or [0]:
                pick = picks.get(start)
                restart = replay and item is pinned
                if not video_reading.available(item, start, replay=restart):
                    if not pick:
                        continue
                    # A new suggestion for an exhausted point is an invitation to revisit it.
                    restart = True
                choices.append({
                    "item": item.id, "pick": pick.id if pick else None,
                    "start": start, "restart": restart, "resume": resume and start == 0,
                    "bookmark": not pick and start in saved and not (resume and start == 0),
                })
        if len(batch) < 8:
            break
        offset += len(batch)
    if pinned and not any(c["item"] == pinned.id for c in choices):
        raise library.ShelfChanged("这个位置没有新的材料，可以重新看")
    return choices[:8]


async def offer(db, settings, config) -> list[str]:
    """Reveal only source names to the general life decision. Never names of clips or senders."""
    if await active(db, settings.actor_id):
        return []
    owner = await owner_subject_id(db)
    if not owner or not await owner_current(db, owner):
        return []
    items = sa.select(VideoItem.platform).where(
        VideoItem.actor_id == settings.actor_id, VideoItem.subject_id.in_([owner, ""]), library.waiting(),
    ).distinct()
    platforms = set(await db.scalars(items))
    names = []
    if "bilibili" in platforms and settings.bili_watch_enabled:
        names.append("bilibili")
    if "douyin" in platforms and await clip_consent(db, owner, config):
        names.append("douyin")
    if video_popular.enabled(settings, config):
        names.append(video_popular.SOURCE)
    return names


async def begin(
    db: AsyncSession, *, actor: str, subject: str, platform: str, now: datetime,
    item_id: str | None = None, request_id: str | None = None, replay: bool = False,
    independent: ActivityRow | None = None, start_sec: int | None = None, popular_page: int | None = None,
) -> ActivityRow:
    await library.lock_shelf(db, actor)
    key = sha256(f"{actor}:{subject}:{request_id}".encode()).hexdigest()
    if request_id:
        prior = await db.scalar(sa.select(IdempotencyKey).where(
            IdempotencyKey.scope == IDEMPOTENCY, IdempotencyKey.key == key,
        ))
        if prior and prior.result_ref:
            old = await db.get(ActivityRow, prior.result_ref)
            original = old.checkpoint[KEY] if old and is_session(old) else {}
            if old and original and (
                original["platform"], original["requested"], original["replay"], original.get("requested_start"),
                original.get("popular", {}).get("page"),
            ) == (platform, item_id, replay, start_sec, popular_page):
                return old
            raise library.ShelfChanged("邀请已经处理，请刷新")
    current = await active(db, actor)
    if current:
        raise library.ShelfChanged("已有一轮视频浏览，结束后可以重新邀请")
    if popular_page is not None and (
        platform != "bilibili" or item_id or replay or start_sec is not None or popular_page < 1
    ):
        raise library.ShelfChanged("热门浏览不能混用指定的作品或起点")
    choices = [] if popular_page else await candidates(
        db, actor, subject, platform, item_id=item_id, replay=replay, start_sec=start_sec,
    )
    if not popular_page and not choices:
        raise library.ShelfChanged("还没有可看的内容，请先添加建议或选择一条片库记录")
    generation = await library.generation(db, subject)
    video = {
        "platform": platform, "subject": subject, "generation": generation, "queue": choices,
        "requested": item_id, "requested_start": start_sec, "replay": replay, "current": None, "control": 0,
        "count": 0, "stage": "queued", "reason": "", "tried": [],
    }
    if popular_page:
        video["popular"] = {"page": popular_page, "cards": None}
    svc = ActivityService(db, actor_id=actor)
    if independent:
        row = independent
        cp = {**row.checkpoint, "step": row.checkpoint["step"] + 1, KEY: video}
        await svc.save_checkpoint(row.id, cp)
    else:
        created = await svc.propose(kind=KIND, origin="user_stated", visibility="actor_private", now=now)
        row = await svc._get(created.activity_id)
        await svc.transition(row.id, "running", checkpoint={"step": 0, KEY: video}, now=now)
        db.add(IdempotencyKey(id=new_id("idem"), scope=IDEMPOTENCY, key=key, result_ref=row.id))
    continuity.enqueue(db, row, now)
    return row


def replace_state(row: ActivityRow, video: dict, **fields) -> None:
    row.checkpoint = {**row.checkpoint, KEY: dict(video), **fields}


async def pause(db, row, reason: str, now: datetime, *, manual=False, due=None, voluntary=False) -> None:
    video = dict(row.checkpoint[KEY])
    video.pop("claim", None)
    video.pop("reconsider_after", None)
    if voluntary and not manual and due is None:
        video.pop("return_epoch", None)
        video["reconsider_after"] = now.isoformat()
    video.update(stage="paused", reason=reason, manual=manual, control=video["control"] + 1)
    cp = {**row.checkpoint, "step": row.checkpoint["step"] + 1, KEY: video}
    cp.pop("not_before", None)
    cp.pop("resume_scheduled", None)
    if due:
        cp.update(not_before=due.isoformat(), resume_scheduled=True)
    if row.state == "paused":
        row.checkpoint = cp
    else:
        await ActivityService(db, actor_id=row.actor_id).transition(row.id, "paused", checkpoint=cp, now=now)
    if due:
        continuity.enqueue(db, row, due)


async def end(db, row: ActivityRow, now: datetime, reason: str, *, cancelled: bool = False) -> None:
    video = dict(row.checkpoint[KEY])
    video.pop("claim", None)
    video.pop("reconsider_after", None)
    if popular := video.get("popular"):
        video["popular"] = {"page": popular["page"], "more": bool(popular.get("more")), "cards": []}
    video.update(stage="ended", reason=reason, control=video["control"] + 1)
    cp = {**row.checkpoint, "step": row.checkpoint["step"] + 1, KEY: video}
    cp.pop("resume_scheduled", None)
    cp.pop("not_before", None)
    svc = ActivityService(db, actor_id=row.actor_id)
    if cancelled or not video["count"]:
        await svc.transition(row.id, "cancelled", checkpoint=cp, now=now)
    else:
        # The wider timeline only receives a count. Material and attribution stay on the shelf.
        row.origin = "tool_receipt"
        await svc.transition(
            row.id, "completed", checkpoint=cp, now=now, evidence_kind=EvidenceKind.observed,
            completion_evidence=f"结束视频浏览，确认理解了 {video['count']} 批材料。",
            on_intent_completed=on_completion,
        )
        if not row.intent_id:
            await SelfTimelineService(db, actor_id=row.actor_id).record_completed_activity(row.id)


async def command(
    db, row, action: str, version: int, now: datetime, *, return_epoch: int | None = None,
) -> None:
    video = dict(row.checkpoint[KEY])
    if video["control"] != version or row.state not in ACTIVE:
        raise library.ShelfChanged("另一处已更新浏览状态，请刷新")
    if action == "end":
        await end(db, row, now, "你结束了本轮", cancelled=True)
    elif action == "pause" and (row.state == "running" or not video.get("manual")):
        await pause(db, row, "你暂停了本轮", now, manual=True)
    elif action == "resume" and row.state == "paused":
        video.pop("reconsider_after", None)
        video.pop("return_epoch", None)
        if return_epoch is not None:
            video["return_epoch"] = return_epoch
        video.update(control=version + 1, manual=False, stage="queued", reason="", tried=[])
        cp = {**row.checkpoint, "step": row.checkpoint["step"] + 1, KEY: video}
        cp.pop("not_before", None)
        cp.pop("resume_scheduled", None)
        await ActivityService(db, actor_id=row.actor_id).transition(row.id, "running", checkpoint=cp, now=now)
        continuity.enqueue(db, row, now)
    else:
        raise library.ShelfChanged("当前不能执行此操作，请刷新")


def summary(row: ActivityRow) -> dict:
    v = row.checkpoint[KEY]
    return {
        "id": row.id, "version": v["control"], "state": row.state,
        "stage": v["stage"], "reason": v["reason"], "current": v["current"],
        "count": v["count"], "manual": v.get("manual", False),
        "not_before": row.checkpoint.get("not_before"),
        "popular": {
            "page": v["popular"]["page"], "more": bool(v["popular"].get("more")),
            "remaining": len(v["popular"]["cards"]) if v["popular"]["cards"] is not None else None,
        } if "popular" in v else None,
    }
