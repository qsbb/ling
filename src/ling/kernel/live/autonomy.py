from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from ling.config import Settings
from ling.domains.identity.service import IdentityService
from ling.domains.persona.current import resolve_active_persona_id
from ling.infra.db import session_scope
from ling.infra.models import ConnectorInstance, OutboxEvent, utcnow
from ling.infra.security import SecretBox, new_id
from ling.kernel import action_choice
from ling.kernel.live.events import CUSTOM_SCOPE, plan_from_config
from ling.kernel.live.room import (
    LiveConflict,
    LiveForbidden,
    active_session,
    open_session,
    public_persona,
)
from ling.kernel.private_practice import emergency_stopped
from ling.models.router import ModelRouter
from ling.ports.model import ChatMessageIn, ModelChunkKind
from ling.settings.service import ConfigService

logger = logging.getLogger(__name__)

# Ignore repeated heartbeats for a live offer. Expired decisions cannot start a broadcast.
OFFER_TTL = timedelta(seconds=30)


def authorization(connector: ConnectorInstance) -> dict | None:
    config = connector.custom_config or {}
    plan = plan_from_config(config)
    window = plan.autonomous_window
    if not (
        connector.enabled and config.get("obs_control") and config.get("stage_token_hash")
        and plan.role == "host" and window and window.starts_at <= utcnow() < window.ends_at
        and ("live_plan" not in config or config.get("plan_pending"))
    ):
        return None
    return window.model_dump(mode="json")


def prepare_autonomy(
    session: AsyncSession, connector: ConnectorInstance, *, device_id: str, scene: str | None,
    broadcast_ready: bool,
) -> str:
    window = authorization(connector)
    config = connector.custom_config or {}
    stage = {"device_id": device_id, "scene": scene}
    if window is None or ("live_plan" in config and config.get("autonomous_binding") != stage):
        return "hold"
    now = utcnow()
    attempts = 0
    state = config.get("autonomous_state")
    if state is not None:
        # No operation has been queued in these states. A stale deciding event can be
        # replaced because its token is checked again under the connector lock.
        if state not in {"wait", "unavailable", "deciding"} or config.get("autonomous_stage") != stage:
            return "hold"
        attempts = config.get("autonomous_attempts", 1)
        previous = config.get("autonomous_offer")
        if not previous or now - datetime.fromisoformat(previous) < OFFER_TTL:
            return "hold"
    if not broadcast_ready:
        return "prepare"
    offered_at = now.isoformat()
    connector.custom_config = {
        **config, "autonomous_state": "deciding", "autonomous_offer": offered_at,
        "autonomous_stage": stage, "autonomous_attempts": attempts + 1,
    }
    session.add(OutboxEvent(
        id=new_id("evt"), topic="livestream.decide",
        payload={"instance_id": connector.instance_id, "device_id": device_id, "offer": offered_at},
    ))
    return "hold"


def _offered(connector: ConnectorInstance, offer: str) -> bool:
    config = connector.custom_config or {}
    return bool(
        authorization(connector)
        and config.get("autonomous_state") == "deciding"
        and config.get("autonomous_offer") == offer
    )


def _stage_ready(connector: ConnectorInstance, device_id: str, offer: str) -> bool:
    config = connector.custom_config or {}
    expected = config.get("autonomous_stage")
    seen = config.get("stage_observation") or {}
    return bool(
        expected and expected["device_id"] == device_id
        and ("live_plan" not in config or config.get("autonomous_binding") == expected)
        and expected == {"device_id": seen.get("device_id"), "scene": seen.get("scene")}
        and not seen.get("obs_active") and not seen.get("obs_reconnecting")
        and utcnow() - datetime.fromisoformat(offer) < OFFER_TTL
    )


async def _choose(router: ModelRouter, effective, topic: str, public: dict[str, str] | None = None) -> str:
    native = action_choice.use_native(router, effective, "life.action")
    choices = action_choice.definitions(["start_live"]) if native else ()
    prompt = (
        "你是直播主持人。现在是所有者预先授权的开播时段。结合公开主题和自己的意愿决定是否开场。"
        "稍后再看回复「等待」，本场不播回复「放弃」。"
        + ("若要开场，只提交一次开播工具。" if native else "若要开场回复「开播」。")
    )
    context = json.dumps({"公开主题": topic, **(public or {})}, ensure_ascii=False)
    call = None
    call_id = None
    done = False
    finish = None
    text = ""
    async for chunk, outcome in router.stream(
        effective, **action_choice.options(choices), profile="life.action", allow_fallback=False,
        messages=[ChatMessageIn(role="system", content=prompt), ChatMessageIn(role="user", content=context)],
    ):
        if done or outcome.error is not None or getattr(outcome, "fallback_used", False):
            return "unavailable"
        if chunk.is_tool_event() or chunk.provider_call_id is not None or chunk.kind == ModelChunkKind.tool_call:
            event = chunk.tool_call
            key = chunk.provider_call_id or (event.provider_call_id if event else "")
            if (not native or not key.strip() or call or (call_id and call_id != key)
                    or (event and event.provider_call_id != key)):
                return "unavailable"
            call_id = key
            if chunk.tool_call_complete:
                if not event or not action_choice.resolve(event, choices):
                    return "unavailable"
                call = event
        text += chunk.delta or ""
        if chunk.done:
            done, finish = True, chunk.finish_reason
        elif chunk.finish_reason is not None:
            return "unavailable"
    if not done:
        return "unavailable"
    if call_id or finish == "tool_calls":
        return "start" if call and finish == "tool_calls" else "unavailable"
    if finish not in {None, "stop", "end_turn"}:
        return "unavailable"
    answer = text.strip(" \n\t。")
    if not native and answer == "开播":
        return "start"
    return {"等待": "wait", "放弃": "declined"}.get(answer, "unavailable")


async def consider_start(
    settings: Settings, router: ModelRouter | None, *, instance_id: str, device_id: str, offer: str,
) -> None:
    decision = "unavailable"
    key = (CUSTOM_SCOPE, instance_id)
    try:
        async with asyncio.timeout(12):
            async with session_scope() as session:
                connector = await session.get(ConnectorInstance, key)
                if connector is None or not _offered(connector, offer):
                    return
                ready = (
                    _stage_ready(connector, device_id, offer)
                    and not emergency_stopped(settings)
                    and await active_session(session, settings.actor_id) is None
                )
                if ready and router is not None:
                    effective = await ConfigService(
                        session, SecretBox(settings), test_mode_default=settings.test_mode,
                        persona_id=settings.persona_id,
                    ).effective()
                    public = await public_persona(session, effective.persona_id)
                    topic = plan_from_config(connector.custom_config or {}).public_topic
            if ready and router is not None:
                decision = await _choose(router, effective, topic, public)
    except Exception as exc:
        logger.warning("自主开播决策失败，类型=%s", type(exc).__name__)

    async with session_scope() as session:
        connector = await session.get(ConnectorInstance, key, with_for_update=True)
        if connector is None or not _offered(connector, offer):
            return
        if decision == "start":
            decision = "unavailable"
            owner = await IdentityService(session).owner_subject_id()
            window = authorization(connector)
            if (owner and window and _stage_ready(connector, device_id, offer)
                    and await resolve_active_persona_id(session) == effective.persona_id
                    and not emergency_stopped(settings) and await active_session(session, settings.actor_id) is None):
                try:
                    run = await open_session(
                        session, connector, actor_id=settings.actor_id, persona_id=effective.persona_id,
                        subject_id=owner, mode="broadcast", device_id=device_id,
                        ends_at=datetime.fromisoformat(window["ends_at"]),
                    )
                except (LiveConflict, LiveForbidden):
                    pass
                else:
                    run.runtime = {**run.runtime, "autonomous": True}
                    decision = "started"
        connector.custom_config = {**(connector.custom_config or {}), "autonomous_state": decision}
