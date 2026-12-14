"""模型分工的可持久化部分。入口是接入端提供的用途和连接，不包含会话或用户。"""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]
Scene = Literal["message", "realtime", "live"]
TEXT_ROLES = frozenset({"life.action", "life.plan", "dialogue.fast", "dialogue.group", "memory.extract"})


class ModelRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    provider_id: Name
    model_id: Name


class SpeechChoice(ModelRef):
    fallback_provider_id: Name | None = None
    fallback_model_id: Name | None = None

    @model_validator(mode="after")
    def distinct_backup(self) -> Self:
        if bool(self.fallback_provider_id) != bool(self.fallback_model_id):
            raise ValueError("备用模型需要同时指定连接和型号")
        if (self.provider_id, self.model_id) == (self.fallback_provider_id, self.fallback_model_id):
            raise ValueError("备用模型与首选相同")
        return self


class SpeechGroup(SpeechChoice):
    endpoints: tuple[Name, ...] = Field(min_length=1)


class ModelRouting(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    default_model: ModelRef | None = None
    scenes: dict[Scene, SpeechChoice] = Field(default_factory=dict)
    groups: tuple[SpeechGroup, ...] = ()
    paused: bool = False

    @model_validator(mode="after")
    def unique_members(self) -> Self:
        keys = [key for group in self.groups for key in group.endpoints]
        if len(keys) != len(set(keys)):
            raise ValueError("每个入口只能加入一个自选分组")
        return self

    def choice(self, endpoint: str) -> tuple[str, SpeechChoice | None]:
        for group in self.groups:
            if endpoint in group.endpoints:
                return "group", group
        for scene, choice in self.scenes.items():
            if endpoint.startswith(scene + ":"):
                return "scene", choice
        return "speech", None


def message_endpoint(channel: str, instance: str | None = None) -> str:
    if channel in {"onebot", "qqbot"}:
        return f"message:{channel}:{instance or 'default'}"
    if channel in {"web", "wechat"}:
        return "message:" + channel
    return ""


def live_endpoint(connector_id: str) -> str:
    return f"live:custom_http:{connector_id}"
