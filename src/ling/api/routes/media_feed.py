"""Run one background candidate selection for the role's active persona."""

from __future__ import annotations

from asyncio import timeout
from dataclasses import asdict

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from ling.api.deps import ConfigDep, DbSession, RouterDep, SettingsDep
from ling.api.errors import LingError
from ling.api.guards import OwnerWrite
from ling.contracts.v1 import ErrorCode
from ling.domains.media import feed, slot
from ling.domains.media.budget import finish_video_call, reserve_video_call
from ling.domains.persona.profile import (
    TopicName,
    render_entries,
    topic_preferences,
    visible_entries,
)
from ling.domains.persona.service import PersonaIdSnapshot, PersonaService
from ling.domains.world import bili_watch
from ling.domains.world.bili_video import BiliVideoError, parse_video_url
from ling.infra.db import short_session_scope
from ling.infra.security import new_id
from ling.ports.model import ModelError
from ling.settings.window_policy import lock_dialogue_config

router = APIRouter(prefix="/media/feed", tags=["media"])


class FeedInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    videos: list[str] = Field(min_length=1, max_length=8)
    blocked_topics: tuple[TopicName, ...] = Field(default=(), max_length=24)
    preview: bool = False


def _video_ids(values: list[str]) -> list[str]:
    ids = []
    for value in values:
        text = value.strip()
        if len(text) > 300:
            raise ValueError("video")
        ref = parse_video_url(text if "://" in text else f"https://www.bilibili.com/video/{text}")
        if ref is None or ref.bvid is None:
            raise ValueError("video")
        ids.append(ref.bvid)
    return list(dict.fromkeys(ids))


@router.post("/select")
async def select_feed(
    body: FeedInput, auth: OwnerWrite, settings: SettingsDep, session: DbSession,
    config: ConfigDep, models: RouterDep,
) -> dict:
    if not settings.bili_watch_enabled:
        return {"persona_id": "", "revision": None, "candidates": [], "state": "disabled"}
    try:
        video_ids = _video_ids(body.videos)
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, "请输入有效的 B 站 BV 号或视频链接", status_code=422) from exc
    effective = await config.effective()
    persona_id = PersonaIdSnapshot(effective.persona_id or "")
    persona = await PersonaService(session).get_or_none(persona_id)
    profile = persona.profile if persona else None
    revision = persona.revision if persona else None
    await session.commit()
    preferences = topic_preferences(
        profile, persona.traits.get("interests") if persona else None, audience="background",
    )
    response: dict = {"persona_id": str(persona_id), "revision": revision, "candidates": []}
    async with bili_watch._open_client() as client:
        catalog = {}
        try:
            async with timeout(25):
                for video_id in video_ids:
                    try:
                        info = await client.view(video_id)
                    except BiliVideoError:
                        continue
                    if info.bvid == video_id:
                        catalog[video_id] = info
        except TimeoutError:
            pass
        ranked = feed.rank_candidates(
            [feed.feed_candidate(info) for info in catalog.values()], preferences, body.blocked_topics,
        )
        response["candidates"] = [asdict(item) for item in ranked]
        if not ranked:
            return {**response, "state": "metadata_unavailable"}
        if body.preview:
            return {**response, "state": "preview"}
        if all(item.blocked for item in ranked):
            return {**response, "state": "blocked"}
        async with short_session_scope() as short:
            reservation = await reserve_video_call(
                short, actor_id=settings.actor_id, idempotency_key=new_id("feed"),
            )
        if not reservation.call_id:
            return {**response, "state": "budget"}
        selection_state = "failed"
        try:
            async with timeout(30):
                narrative = render_entries(visible_entries(
                    profile, purpose="media", audience="background", decision=True,
                ), limit=4000)
                chosen = await feed.choose_video(
                    ranked=ranked, persona=narrative, router=models, config=effective,
                )
                if chosen is not None:
                    selection_state = "committed"
        except (TimeoutError, ModelError):
            return {**response, "state": "selection_unavailable"}
        finally:
            async with short_session_scope() as short:
                await finish_video_call(short, call_id=reservation.call_id, state=selection_state)
        if chosen is None:
            return {**response, "state": "selection_unavailable"}
        if chosen == "skip":
            return {**response, "state": "skipped"}
        response["selected_video_id"] = chosen

        async with short_session_scope() as short:
            await lock_dialogue_config(short)
            current_config = await config.with_session(short).effective()
            live_id = PersonaIdSnapshot(current_config.persona_id or "")
            current = await PersonaService(short).get_or_none(live_id)
            if (
                live_id != persona_id or (current.revision if current else None) != revision
                or (current.profile if current else None) != profile
            ):
                return {**response, "state": "persona_changed"}
            lease = await slot.acquire(
                short, kind=slot.KIND_BILIBILI_FEED, window_id="", actor_id=settings.actor_id,
                subject_id=auth.user.subject_id, call_id=reservation.call_id,
            )
            handle = lease.handle
            if handle is None:
                return {**response, "state": lease.outcome}
        try:
            async with short_session_scope() as short:
                if not await slot.mark_active(short, handle):
                    return {**response, "state": "lease_lost"}
            try:
                async with timeout(bili_watch.WATCH_TIMEOUT_SECONDS):
                    receipt = await feed.read_candidate(client, catalog[chosen])
            except (BiliVideoError, TimeoutError):
                return {**response, "state": "content_unavailable"}
            async with short_session_scope() as short:
                if not await slot.fence_ok(short, handle):
                    return {**response, "state": "lease_lost"}
                if receipt.video_id != chosen or receipt.state != "read":
                    return {**response, "state": "content_unavailable"}
            return {**response, "state": "read", "receipt": asdict(receipt)}
        finally:
            async with short_session_scope() as short:
                await slot.release(short, handle)
