"""Owner-only dry run; there is deliberately no confirm/send endpoint or tool registration."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from ling.api.deps import DbSession, SettingsDep
from ling.api.errors import not_found
from ling.api.guards import OwnerWrite
from ling.capabilities.channels import connector_for_instance
from ling.contracts.v1 import Modality
from ling.domains.media.forward_preview import (
    ForwardPreviewRefused,
    resolve_forward_windows,
    validate_owner_image,
)
from ling.kernel.inbound_intake import _connector_event_scope

router = APIRouter(tags=["media"])


class ForwardPreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_window_id: Annotated[str, Field(pattern=r"^win_[a-f0-9]{24}$")]
    source_message_id: Annotated[str, Field(pattern=r"^msg_[a-f0-9]{24}$")]
    source_image_id: Annotated[str, Field(pattern=r"^media_[a-f0-9]{24}$")]
    target_window_id: Annotated[str, Field(pattern=r"^win_[a-f0-9]{24}$")]


class ForwardPreviewOutput(ForwardPreviewInput):
    target_group: str
    target_label: str | None
    state: Literal["preview_only"] = "preview_only"
    can_send: Literal[False] = False


@router.post("/media/onebot-image-forward/preview", response_model=ForwardPreviewOutput)
async def preview_onebot_image_forward(
    body: ForwardPreviewInput,
    auth: OwnerWrite,
    session: DbSession,
    settings: SettingsDep,
    request: Request,
    response: Response,
) -> ForwardPreviewOutput:
    if not settings.onebot_image_forward_preview:
        raise not_found("图片转发预览未开启")
    try:
        windows = await resolve_forward_windows(
            session,
            actor_id=settings.actor_id,
            subject_id=auth.user.subject_id,
            source_id=body.source_window_id,
            target_id=body.target_window_id,
        )
        key = windows.source.trusted_instance_key
        if key is None:
            raise ForwardPreviewRefused
        connector = connector_for_instance(request.app, *key)
        configured = getattr(connector, "configured_account_id", None)
        if (
            connector is None
            or connector.connector_id != "onebot"
            or connector.instance_id != windows.namespace
            or not isinstance(configured, str)
        ):
            raise ForwardPreviewRefused
        capability = connector.capabilities()
        if not (
            capability.enabled
            and capability.supports_group
            and capability.supports_proactive
            and capability.media_supported(Modality.image)
        ):
            raise ForwardPreviewRefused
        await validate_owner_image(
            session,
            windows,
            evidence_id=body.source_image_id,
            message_id=body.source_message_id,
            self_id=configured,
            recall_scopes=sorted(
                {
                    _connector_event_scope(windows.namespace, origin, recall=True)
                    for origin in (key, None)
                }
            ),
        )
    except ForwardPreviewRefused:
        raise not_found("图片或目标会话不满足预览条件") from None
    # No platform calls, copied data, confirmation token, or pending delivery are produced.
    response.headers["Cache-Control"] = "no-store"
    return ForwardPreviewOutput(
        **body.model_dump(),
        target_group=windows.group,
        target_label=windows.target.display_name_override,
    )
