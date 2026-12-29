"""OneBot V11 入站路由。

OneBot 实现（NapCat / Lagrange / go-cqhttp）在配置里把
「事件上报地址（HTTP POST）」指到 ``POST /v1/onebot/events``，
本路由负责：验签 → 去重 → 归一化 → **跑完整一轮对话并回复**。

为什么这个路由是必要的：之前 QQ 连接器只做到"收下事件"，没有接进
轮次流水线，所以连接器能收消息但用户在 QQ 里聊不了。
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from ling.api.deps import CurrentAuth, DbSession
from ling.api.errors import LingError
from ling.api.guards import OwnerAuth, OwnerWrite
from ling.api.routes.archive_reproof import router as archive_router
from ling.api.routes.onebot_claims import router as claims_router
from ling.api.routes.onebot_identity import router as identity_router
from ling.api.routes.onebot_intake import intake_status, participation_status, reverse_status
from ling.api.routes.onebot_intake import router as intake_router
from ling.api.routes.onebot_transfer import router as transfer_router
from ling.api.routes.onebot_transport import router as transport_router
from ling.contracts.v1 import ErrorCode
from ling.infra.models import (
    Message,
    OneBotRecoveryInput,
    OneBotRecoveryReceiver,
    OneBotRecoveryRoute,
)
from ling.kernel.onebot_intake import enabled_instances

logger = logging.getLogger("ling.api.onebot")

router = APIRouter(prefix="/v1/onebot", tags=["onebot"])
router.include_router(intake_router)
router.include_router(transport_router)
router.include_router(transfer_router)
router.include_router(claims_router)
router.include_router(identity_router)
router.include_router(archive_router)


def _connector(request: Request, instance_id: str = "default"):  # noqa: ANN202
    from ling.capabilities.channels import connector_for_instance

    connector = connector_for_instance(request.app, "onebot", instance_id)
    if connector is None:
        raise LingError(ErrorCode.not_found, "这个连接器实例当前不可用", status_code=404)
    return connector


@router.post("/instances/{instance_id}/events")
@router.post("/events")
async def onebot_events(request: Request, instance_id: str = "default") -> JSONResponse:
    """接收 OneBot 事件上报。

    返回 200 即表示"已受理"。OneBot 规范允许在响应体里放「快速操作」
    （如 ``{"reply": "..."}``）直接让平台回复；这里不用那条路径，
    因为回复要走投递层留 Operation 与回执，否则"发了没有"无法对账。

    注意：业务失败也返回 200（规范里只有鉴权/格式错误才用非 200），
    否则 OneBot 会反复重投同一条事件。
    """
    connector = _connector(request, instance_id)
    if getattr(connector, "single_ws", False):
        raise LingError(ErrorCode.not_found, "此实例未启用 HTTP 上报", status_code=404)
    body = await request.body()
    headers = {k: v for k, v in request.headers.items()}

    if not await connector.verify_inbound(
        headers, body, peer=request.client.host if request.client else None,
    ):
        logger.warning("OneBot HTTP 上报被拒绝：请检查来源 IP 或签名配置")
        raise LingError(ErrorCode.forbidden, "OneBot 上报的来源 IP 或签名未通过校验", status_code=403)

    import json

    try:
        payload = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise LingError(
            ErrorCode.invalid_request, "上报正文不是合法 JSON", status_code=400
        ) from exc
    if not isinstance(payload, dict):
        raise LingError(ErrorCode.invalid_request, "上报正文必须是对象", status_code=400)

    post_type = payload.get("post_type")
    if getattr(connector, "single_http", False) and post_type in ("message", "notice", "request"):
        reported = str(payload.get("self_id") or "").strip()
        header = request.headers.get("x-self-id", "").strip()
        expected = connector.configured_account_id or connector.observed_http_receiver
        if ((reported and header and reported != header)
                or (expected and (reported or header) != expected)
                or (not expected and (not reported.isascii() or not reported.isdecimal() or reported.startswith("0")))):
            return JSONResponse({"accepted": False, "reason": "上报与当前接收账号不一致"})
        if not expected:
            from ling.infra.db import session_scope
            from ling.infra.platform_window import conflicting_onebot_receiver

            async with session_scope() as db:
                conflict = await conflicting_onebot_receiver(
                    db, actor=request.app.state.settings.actor_id, instance=instance_id,
                    namespace=connector.instance_id, account=reported,
                )
            # Another first report can have completed during the history lookup.
            if conflict or connector.observed_http_receiver not in (None, reported):
                return JSONResponse({"accepted": False, "reason": "上报与历史接收账号不一致"})
            if post_type == "message":
                connector.observed_http_receiver = reported

    # 统计通过入口校验的 OneBot 事件，心跳与消息都计入。
    if isinstance(post_type, str) and post_type.strip():
        connector.http_received += 1

    # 收到 payload 之后的一切都在 kernel/inbound_intake —— HTTP、WebSocket 与
    # QQ 官方机器人 Webhook 三条入站必须共用同一套（白名单、去重、身份、
    # 决策、投递），分成几份实现迟早有一条忘了某个检查，而且是静默的。
    from ling.kernel.inbound_intake import process_inbound_payload

    result = await process_inbound_payload(
        request.app, connector, payload, trusted_instance_key=("onebot", instance_id),
        recovery_transport_verified=bool(getattr(connector, "recovery_http_signed", False)),
    )
    # Existing legacy webhook behavior is untouched. For the opted-in branch, do
    # not pretend storage failure was acknowledged; NapCat replay is not assumed.
    status = 503 if result.get("status") == "not_saved" and result.get("recovery") else 200
    return JSONResponse(result, status_code=status)


class RecoveryEpochBody(BaseModel):
    expected_epoch: int = Field(ge=0)


class BindRecoveryBody(RecoveryEpochBody):
    rotate_generation: bool = False


@router.put("/instances/{instance_id}/recovery/binding")
async def bind_recovery(instance_id: str, body: BindRecoveryBody, request: Request,
                        auth: OwnerWrite) -> dict:
    from ling.kernel.onebot_recovery import bind_receiver

    epoch, result = await bind_receiver(
        request.app, _connector(request, instance_id), instance_id,
        owner_subject_id=auth.user.subject_id, expected_epoch=body.expected_epoch,
        rotate_generation=body.rotate_generation,
    )
    if epoch is None:
        raise LingError(ErrorCode.conflict, "接收来源未绑定或已经变化", status_code=409, detail=result)
    return {"mode": result, "epoch": epoch, "replies_enabled": False}


@router.post("/instances/{instance_id}/recovery/replay")
async def replay_recovery(instance_id: str, body: RecoveryEpochBody, request: Request,
                          auth: OwnerWrite, session: DbSession) -> dict:
    """Reproject saved records only. This endpoint never accepts transcript bodies."""
    from ling.kernel.onebot_recovery import drain

    key = (request.app.state.settings.actor_id, instance_id)
    binding = await session.get(OneBotRecoveryReceiver, key)
    if binding is None or binding.owner_subject_id != auth.user.subject_id:
        raise LingError(ErrorCode.not_found, "找不到接收来源", status_code=404)
    if binding.epoch != body.expected_epoch:
        raise LingError(ErrorCode.conflict, "接收来源已经变化", status_code=409)
    handled = await drain(request.app, instance_only=instance_id, only_epoch=binding.epoch)
    return {"mode": "receive_only", "handled": handled, "replies_enabled": False}


@router.get("/instances/{instance_id}/recovery")
async def recovery_status(instance_id: str, request: Request, auth: OwnerAuth,
                          session: DbSession, limit: int = Query(50, ge=1, le=100)) -> dict:
    actor_id = request.app.state.settings.actor_id
    binding = await session.get(OneBotRecoveryReceiver, (actor_id, instance_id))
    if binding is not None and binding.owner_subject_id != auth.user.subject_id:
        raise LingError(ErrorCode.not_found, "找不到接收来源", status_code=404)
    query = (select(OneBotRecoveryInput, OneBotRecoveryRoute, Message.window_id)
             .select_from(OneBotRecoveryInput)
             .join(OneBotRecoveryRoute, OneBotRecoveryRoute.id == OneBotRecoveryInput.route_id)
             .outerjoin(Message, Message.id == OneBotRecoveryInput.message_id)
             .where(OneBotRecoveryRoute.actor_id == actor_id, OneBotRecoveryRoute.instance_id == instance_id)
             .order_by(OneBotRecoveryInput.ordinal.desc()).limit(limit))
    rows = (await session.execute(query)).all() if binding is not None else []
    from ling.kernel.onebot_recovery import group_mode

    reverse_ws = reverse_status(request.app, instance_id, binding)
    intake = await intake_status(request.app, session, binding, reverse_ws) if binding else None
    enabled = intake["enabled"] if intake else instance_id in enabled_instances(request.app)
    live = bool(enabled and binding and (binding.intake_enabled is None or binding.intake_live))
    mode = group_mode(enabled=enabled, bound=binding is not None)
    participation = await participation_status(
        request.app, session, instance_id, intake, needs_binding=bool(not binding and enabled), ws=reverse_ws,
    )
    return {
        "participation": participation,
        "enabled": enabled, "mode": mode,
        # Ordinary admission does not itself promise a reply; access, attention,
        # model choice and channel delivery still apply. Never show a false green.
        "replies_enabled": None if mode == "ordinary" or live else False,
        "normal_live_group_ingress": live,
        "intake": intake,
        "epoch": binding.epoch if binding else 0,
        "events": [{
            "event_id": event.id, "epoch": route.epoch, "state": event.status, "reason": event.reason,
            "at_self": event.mentions_actor, "received_at": event.received_at.isoformat(),
            "message_id": event.message_id, "window_id": window_id,
            "stable_id": event.platform_id is not None, "source": event.source_labels,
        } for event, route, window_id in rows],
        "reverse_ws": reverse_ws,
    }


@router.get("/instances/{instance_id}/health")
@router.get("/health")
async def onebot_health(request: Request, auth: CurrentAuth, instance_id: str = "default") -> dict:
    """探测 OneBot 实现是否可用（get_login_info）。

    **必须鉴权**：这条会**外呼** NapCat，返回里还带 ``self_id``（机器人 QQ 号）。
    历史上它没有鉴权也没缓存，等于对外提供"读机器人 QQ 号 + 无限打 NapCat"
    两个能力，而且首次安装未改密时（``must_change_password`` 闸在
    ``current_auth`` 里）照样暴露。缓存见 ``OneBotV11Connector.health``。

    ``denied_total`` 是**本进程**启动以来被白名单拒掉的入站条数，与
    ``log_access_denials`` 开关无关——关掉逐条日志之后，"最近有没有人在扫
    我的机器人"仍然要答得上来（见 `ling.kernel.inbound_intake`）。
    多副本部署时各进程各算各的，这里读到的是被命中的那个进程。
    """
    from ling.kernel.inbound_intake import denied_total

    connector = _connector(request, instance_id)
    ok, detail = await connector.health()
    return {
        "ok": ok,
        "detail": detail,
        "instance": connector.instance_id,
        "denied_total": denied_total(),
    }
