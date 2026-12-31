"""Bounded operator view of inbound processing. No message or tool arguments."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import Field, StrictBool, StrictInt, model_validator

from ling.contracts.v1 import EmojiLikeReceipt, IdStr, StrictModel

InboundStatus = Literal[
    "waiting", "processing", "model_silence", "rule_skip", "processing_failed",
    "provider_failed", "generation_failed", "send_failed", "delivery_unknown",
    "delivered", "unknown",
]
MAX_PARTS = 10_000


class InboundSetting(StrictModel):
    key: str
    source: str
    value: StrictBool | StrictInt


class InboundPhase(StrictModel):
    """整个回复的状态与渠道确认的段数各自取证。缺计数时不能推算比例或已读。"""

    at: str
    status: InboundStatus
    reason: str
    reason_label: str
    turn_id: IdStr | None = None
    parts_sent: Annotated[StrictInt, Field(ge=0, le=MAX_PARTS)] | None = None
    parts_total: Annotated[StrictInt, Field(gt=0, le=MAX_PARTS)] | None = None
    next_check_at: str | None = None
    settings: list[InboundSetting] | None = None
    hard_rule: StrictBool | None = None
    platform_has_at: StrictBool | None = None
    platform_at_self: StrictBool | None = None
    mentions_actor: StrictBool | None = None
    directed: StrictBool | None = None

    @model_validator(mode="after")
    def check_parts(self) -> Self:
        if self.parts_sent is not None and self.parts_total is not None and self.parts_sent > self.parts_total:
            raise ValueError("确认段数超过总段数")
        if self.status == "delivered" and self.parts_sent != self.parts_total:
            raise ValueError("分段记录不能证明完整投递")
        return self


class InboundToolRun(StrictModel):
    tool_id: str
    outcome: str
    source: str | None = None
    search_state: str | None = None
    send: str | None = None
    recall: str | None = None


class InboundTools(StrictModel):
    gate: str | None
    offered: list[str]
    executed: list[InboundToolRun]
    rejected: StrictBool
    truncated: StrictBool


class InboundEntry(StrictModel):
    id: IdStr
    channel: str
    is_group: StrictBool | None
    previous_id: IdStr | None = None
    next_id: IdStr | None = None
    current: InboundPhase
    history: list[InboundPhase]
    tools: InboundTools | None = None
    emoji_likes: list[EmojiLikeReceipt] | None = None


class InboundIntake(StrictModel):
    requested: bool
    managed: bool
    revision: int
    enabled: bool
    state: str
    api_applied: bool
    worker_applied: bool
    issue: str | None
    can_change: bool
    wants_live: bool | None
    live: bool | None
    received_message_id: str | None
    verified: bool
    group_reply_enabled: bool
    received_at: str | None
    paused_count: int
    paused_at: str | None


class InboundResponse(StrictModel):
    items: list[InboundEntry]
    capacity: int
    history_limit: int
    # Present only on the owner's instance-filtered view, including explicit nulls.
    onebot: str | None = None
    intake: InboundIntake | None = None
    last_group_frame_at: str | None = None
    last_private_frame_at: str | None = None
    last_reason: str | None = None
    last_rejection_at: str | None = None
