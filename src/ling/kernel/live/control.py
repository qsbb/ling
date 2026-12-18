from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.activity.service import ActivityService
from ling.domains.memory.self_timeline import SelfTimelineService
from ling.infra.models import ConnectorInstance, LiveSessionRow, Operation, utcnow
from ling.infra.security import new_id
from ling.kernel.live.room import (
    finish_session,
    next_speech,
    observed_platform,
    request_stop,
    settle_speech,
)
from ling.models.call_evidence import record_delivery


class PlaybackReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    speech_id: str = Field(max_length=64)
    state: Literal["completed", "interrupted", "failed"]
    played_ms: int | None = Field(default=None, ge=0)  # older agents only reported OBS ended


class StageStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_id: str = Field(min_length=8, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    session_id: str | None = Field(default=None, max_length=64)
    obs_active: bool
    obs_reconnecting: bool = False
    ready: bool = True
    broadcast_ready: bool = False
    scene: str | None = Field(default=None, max_length=256)
    attachment_id: str | None = Field(default=None, max_length=64)
    control: Literal["started", "stopped", "blocked", "uncertain", "detached"] | None = None
    playback: PlaybackReport | None = None


def record_stage_observation(connector: ConnectorInstance, report: StageStatus) -> None:
    config = connector.custom_config or {}
    previous = config.get("stage_observation") or {}
    now = utcnow()
    status = {
        "device_id": report.device_id, "scene": report.scene, "obs_active": report.obs_active,
        "obs_reconnecting": report.obs_reconnecting,
    }
    seen = previous.get("seen_at")
    if seen and now - datetime.fromisoformat(seen) < timedelta(seconds=5) and all(
        previous.get(key) == value for key, value in status.items()
    ):
        return
    connector.custom_config = {**config, "stage_observation": {**status, "seen_at": now.isoformat()}}


async def _operation(
    session: AsyncSession, run: LiveSessionRow, verb: str, state: str,
) -> None:
    key = f"{verb}_operation"
    operation_id = run.runtime.get(key)
    if operation_id:
        row = await session.get(Operation, operation_id)
        if row is not None:
            row.state = state
        return
    operation_id = new_id("op")
    session.add(Operation(
        id=operation_id, actor_id=run.actor_id, kind=f"livestream.{verb}", state=state,
        payload={"session_id": run.id, "connector_id": run.connector_id, "room_id": run.room_id},
    ))
    run.runtime = {**run.runtime, key: operation_id}


async def _started_activity(session: AsyncSession, run: LiveSessionRow, now: datetime) -> str:
    service = ActivityService(session, actor_id=run.actor_id)
    view = await service.propose(
        kind="livestream", origin="tool_receipt", visibility="public", source_event_ids=[run.id],
    )
    await service.transition(view.activity_id, "running")
    await service.observe(
        view.activity_id, receipt_ref=f"live:{run.id}:attached", at=now, foreground=True,
        focus="直播间", step="舞台已接入，平台已确认开播", last_operation="核对本场舞台和平台状态",
        resume_point="查看本场新的公开弹幕",
    )
    return view.activity_id


async def _playback(session: AsyncSession, run: LiveSessionRow, report: PlaybackReport) -> None:
    pending = run.runtime.get("speech") or {}
    if pending.get("id") != report.speech_id or pending.get("phase") != "sent":
        return
    # Legacy stage reports are OBS ended events without a measured duration.
    state = "failed" if report.state == "completed" and report.played_ms == 0 else report.state
    settle_speech(run, speech_id=report.speech_id, state=state, played_ms=report.played_ms)
    observed = run.runtime.get("last_playback") or {}
    if observed.get("speech_id") == report.speech_id:
        await record_delivery(report.speech_id, "played" if state == "completed" else state)
    if observed.get("speech_id") == report.speech_id and (activity := run.runtime.get("activity_id")):
        step = {"completed": "舞台已播出一段语音", "interrupted": "本段语音中断", "failed": "本段语音未能播完"}[state]
        await ActivityService(session, actor_id=run.actor_id).observe(
            activity, receipt_ref=f"live:{run.id}:{report.speech_id}", at=datetime.fromisoformat(observed["at"]),
            focus="直播间", step=step, last_operation="收到本场舞台播放回执",
            resume_point="查看本场新的公开弹幕",
        )


async def update_stage(session: AsyncSession, run: LiveSessionRow, report: StageStatus) -> dict:
    now = utcnow()
    runtime = run.runtime
    role = runtime.get("role", "host")
    base = {
        "session_id": run.id, "deadline_at": run.deadline_at.isoformat(),
        "role": role, "mode": runtime["mode"],
    }
    if runtime.get("device_id") not in {None, report.device_id}:
        return {**base, "action": "hold"}
    # A device first learns the session ID, then reports evidence for that exact run.
    if report.session_id != run.id:
        return {**base, "action": "hold"}
    if run.state == "starting" and runtime.get("authorized_scene") not in {None, report.scene}:
        request_stop(run)
        run.runtime = {**run.runtime, "detail": "OBS 场景与本场开播授权不一致"}
        runtime = run.runtime
    run.runtime = {
        **runtime, "device_id": report.device_id, "stage_seen_at": now.isoformat(),
        "obs_active": report.obs_active, "obs_reconnecting": report.obs_reconnecting,
        "stage_ready": report.ready,
    }
    if report.playback and report.playback.state != "completed":
        # Even if OBS is now unready its matched driver's interruption is a fact.
        # Never count it as a completed reply or a known viewer interaction.
        await _playback(session, run, report.playback)
    broadcast = runtime["mode"] == "broadcast"
    platform_live = observed_platform(runtime, now)
    if now >= run.deadline_at:
        request_stop(run)
    if run.state == "live" and (
        platform_live is False
        or (not report.obs_active and not report.obs_reconnecting)
        or report.control == "uncertain"
    ):
        request_stop(run)
    if role == "companion":
        if run.state == "live" and runtime.get("attachment_id") != report.attachment_id:
            request_stop(run)
        if run.state == "stopping":
            if report.control == "detached":
                if activity := runtime.get("activity_id"):
                    await ActivityService(session, actor_id=run.actor_id).transition(
                        activity, "completed", completion_evidence="舞台已确认退出陪伴，不代表主播已下播",
                        evidence_kind="observed",
                    )
                finish_session(run, detail="陪伴已结束")
                return {"session_id": None, "action": "hold"}
            return {**base, "action": "detach"}
        if (
            run.state == "starting" and report.ready and report.attachment_id
            and report.obs_active and not report.obs_reconnecting and platform_live is True
        ):
            run.state = "live"
            run.runtime = {
                **run.runtime, "confirmed_live_at": now.isoformat(), "attachment_id": report.attachment_id,
                "activity_id": await _started_activity(session, run, now),
            }
        if not report.ready or not (
            (run.state == "preview" and not report.obs_active and platform_live is not True)
            or (run.state == "live" and report.obs_active and not report.obs_reconnecting and platform_live is True)
        ):
            return {**base, "action": "hold"}
        if report.playback:
            await _playback(session, run, report.playback)
        return {**base, **(next_speech(session, run, now=now) or {"action": "ready"})}
    if report.control == "started" and runtime.get("start_operation") and report.obs_active:
        run.runtime = {**run.runtime, "owns_output": True}
    if not report.obs_active and not report.obs_reconnecting or report.control == "uncertain":
        run.runtime = {**run.runtime, "owns_output": False}
    if report.control in {"blocked", "uncertain"} and run.state == "starting":
        await _operation(session, run, "start", "uncertain" if report.control == "uncertain" else "failed")
        request_stop(run)
        reason = "开播状态待核实" if report.control == "uncertain" else "OBS 已有其他推流或配置未就绪"
        run.runtime = {**run.runtime, "detail": reason}
    owns_output = bool(run.runtime.get("owns_output"))
    if run.state == "stopping":
        obs_stopped = not report.obs_active and not report.obs_reconnecting
        if report.control == "stopped" and obs_stopped:
            run.runtime = {**run.runtime, "owns_output": False}
            owns_output = False
        # Keep the output and platform receipts separate even during a failed start.
        stop_at = datetime.fromisoformat(run.runtime["stopping_at"])
        platform_at = runtime.get("platform_observed_at")
        platform_stopped = platform_live is False and platform_at and datetime.fromisoformat(platform_at) >= stop_at
        awaiting_platform = broadcast and not platform_stopped and (
            runtime.get("platform_live") is True or runtime.get("activity_id")
            or runtime.get("start_operation") and report.control != "blocked"
        )
        run.runtime = {
            **run.runtime, "stop_output_confirmed": obs_stopped,
            "stop_platform_confirmed": bool(platform_stopped),
        }
        if report.obs_reconnecting or (owns_output and report.obs_active) or awaiting_platform:
            await _operation(session, run, "stop", "running")
            return {**base, "action": "stop"} if owns_output and report.obs_active else {**base, "action": "hold"}
        if report.obs_active and broadcast and runtime.get("start_operation"):
            run.runtime = {**run.runtime, "detail": "OBS 仍在推流，请在舞台端核实归属"}
        else:
            activity = runtime.get("activity_id")
            public_completion = (
                broadcast and obs_stopped and bool(platform_stopped) and bool(activity)
                and bool(runtime.get("confirmed_live_at")) and bool(runtime.get("start_operation"))
            )
            if runtime.get("stop_operation") or public_completion:
                await _operation(session, run, "stop", "succeeded")
            if activity:
                receipt = None
                if public_completion:
                    receipt = {"live_public_result": {
                        "run": run.id, "start": runtime["start_operation"], "stop": run.runtime["stop_operation"],
                        "observed_at": now.isoformat(),
                    }}
                await ActivityService(session, actor_id=run.actor_id).transition(
                    activity, "completed", completion_evidence="舞台与平台状态已结束",
                    evidence_kind="observed", checkpoint=receipt, now=now,
                )
                if public_completion:
                    await SelfTimelineService(session, actor_id=run.actor_id).record_completed_activity(activity)
            if runtime.get("start_operation") and not runtime.get("activity_id"):
                operation = await session.get(Operation, runtime["start_operation"])
                if operation is not None and operation.state == "running":
                    operation.state = "cancelled"
            detail = run.runtime.get("detail")
            if not detail and broadcast and run.runtime.get("platform_live") is None:
                detail = "OBS 已停止，平台房间状态待核实"
            finish_session(run, detail=detail or "本场已结束")
        return {**base, "action": "hold"}

    if run.state == "starting":
        if owns_output and report.obs_active and not report.obs_reconnecting and platform_live is True:
            activity_id = await _started_activity(session, run, now)
            await _operation(session, run, "start", "succeeded")
            run.runtime = {**run.runtime, "activity_id": activity_id, "confirmed_live_at": now.isoformat()}
            run.state = "live"
        elif not runtime.get("start_operation") and not report.obs_active and not report.obs_reconnecting and report.ready:
            await _operation(session, run, "start", "running")
            run.runtime = {**run.runtime, "start_requested_at": now.isoformat()}
            return {**base, "action": "start"}
        elif not runtime.get("start_operation") and report.obs_active:
            run.runtime = {**run.runtime, "detail": "OBS 已有其他推流"}
        elif (
            not owns_output and runtime.get("start_requested_at")
            and now - datetime.fromisoformat(runtime["start_requested_at"]) > timedelta(seconds=25)
        ):
            await _operation(session, run, "start", "uncertain")
            request_stop(run)
            run.runtime = {**run.runtime, "detail": "开播回执超时，请核实 OBS"}

    if report.ready and (
        (run.state == "preview" and not report.obs_active and platform_live is not True)
        or (run.state == "live" and owns_output and report.obs_active and not report.obs_reconnecting
            and platform_live is True)
    ):
        if report.playback:
            await _playback(session, run, report.playback)
        speech = next_speech(session, run, now=now)
        return {**base, **(speech or {"action": "ready"})}
    return {**base, "action": "hold"}
