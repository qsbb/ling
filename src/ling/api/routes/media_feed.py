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
    media_material,
    topic_preferences,
)
from ling.domains.persona.service import PersonaIdSnapshot, PersonaService
from ling.domains.world import bili_watch
from ling.domains.world.bili_video import BiliVideoError, parse_video_input, resolve_lines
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


@router.post("/select")
async def select_feed(
    body: FeedInput, auth: OwnerWrite, settings: SettingsDep, session: DbSession,
    config: ConfigDep, models: RouterDep,
) -> dict:
    if not settings.bili_watch_enabled:
        return {"persona_id": "", "revision": None, "candidates": [], "state": "disabled"}
    if not any(parse_video_input(value) for value in body.videos):
        raise LingError(ErrorCode.invalid_request, "请输入 BV 号、av 号或有效的 B 站视频链接", status_code=422)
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
        lines = await resolve_lines(client, body.videos)
        catalog = {line.target.selection_id: line.target for line in lines if line.target}
        response["issues"] = [
            {"line": line.line, "reason": line.issue} for line in lines if line.issue
        ]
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
                lease_seconds=effective.model_lease("life.action").total_seconds(),
            )
        if not reservation.call_id:
            return {**response, "state": "busy"}
        selection_state = "failed"
        try:
            narrative, _ = media_material(
                profile, persona.traits.get("interests") if persona else None, audience="background",
            )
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
