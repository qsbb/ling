"""模型分工的可持久化部分。入口是接入端提供的用途和连接，不包含会话或用户。"""

from __future__ import annotations

from functools import cache
from importlib.resources import files
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, model_validator

from ling.ports.model import TEXT_ROLE_SPECS

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]
Scene = Literal["message", "realtime", "live"]
TEXT_ROLES = frozenset(role.profile for role in TEXT_ROLE_SPECS)
DEFAULT_TEXT_ROLES = frozenset(role.profile for role in TEXT_ROLE_SPECS if role.allow_default)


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
    # 没有备用的旧修订仍按原来的两个字段回显。
    default_model: ModelRef | SpeechChoice | None = None
    scenes: dict[Scene, SpeechChoice] = Field(default_factory=dict)
    groups: tuple[SpeechGroup, ...] = ()
    paused: bool = False
    # 仅限交流后的额外反思请求。与独处时主动选择回看的机会分开。
    reflection_daily_limit: int = Field(default=0, strict=True, ge=0)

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


class SpeechRegistration(BaseModel):
    """随接入端发布的用途声明。只读取安装包，不从消息或连接配置加载代码。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    scope: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,15}$")
    scene: Scene
    label: Name
    instances: bool = False
    pending: Name | None = None
    required: tuple[str, ...] = ()
    switch: str | None = None
    default_evidence: tuple[str, ...] = ()
    feature_labels: dict[str, Name] = Field(default_factory=dict)

    def key(self, instance: str | None = None) -> str:
        prefix = f"{self.scene}:{self.scope}"
        return f"{prefix}:{instance or 'default'}" if self.instances else prefix


@cache
def speech_registrations() -> dict[tuple[Scene, str], SpeechRegistration]:
    result: dict[tuple[Scene, str], SpeechRegistration] = {}
    parser = TypeAdapter(list[SpeechRegistration])
    for package in sorted(files("connectors").iterdir(), key=lambda p: p.name):
        manifest = package.joinpath("speech.json")
        if not manifest.is_file():
            continue
        for entry in parser.validate_json(manifest.read_bytes()):
            key = (entry.scene, entry.scope)
            if key in result:
                raise ValueError(f"重复登记发言用途 {key}")
            result[key] = entry
    return result


def instance_scoped(channel: str) -> bool:
    entry = speech_registrations().get(("message", channel))
    return bool(entry and entry.instances)


def speech_key(scene: Scene, scope: str, instance: str | None = None) -> str:
    entry = speech_registrations().get((scene, scope))
    return entry.key(instance) if entry and not entry.pending else ""


def message_endpoint(channel: str, instance: str | None = None) -> str:
    return speech_key("message", channel, instance)


def live_endpoint(connector_id: str) -> str:
    return speech_key("live", "custom_http", connector_id)
