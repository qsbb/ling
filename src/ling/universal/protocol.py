"""Version 1 uses the same complete frames for HTTP and WebSocket peers."""

import json
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from connectors.inbound_access import parse_source_ips
from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ling.kernel.mcp_execution import digest, restricted_schema

Key = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{1,96}$")]
MAX_FRAME = 256 * 1024


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Registration(Strict):
    name: str = Field(min_length=1, max_length=80)
    transport: Literal["reverse_ws", "forward_ws", "http", "poll"]
    url: str = Field(default="", max_length=1024)
    device: Key
    token: str | None = Field(default=None, max_length=1024)
    ips: str = Field(default="", max_length=1024)
    enabled: bool = False
    version: int = 0

    @model_validator(mode="after")
    def check(self) -> Self:
        parse_source_ips(self.ips)
        if (
            not self.name.strip()
            or self.token
            and (not self.token.isascii() or not self.token.isprintable())
        ):
            raise ValueError("invalid name or token")
        if self.transport in {"forward_ws", "http"}:
            u = urlsplit(self.url)
            allowed = ("ws", "wss") if self.transport == "forward_ws" else ("http", "https")
            if (
                not u.hostname
                or u.username is not None
                or u.query
                or u.fragment
                or u.scheme not in allowed
                or u.port == 0
                or self.ips
            ):
                raise ValueError("invalid destination")
        elif self.url:
            raise ValueError("no destination for inbound")
        return self


class Handshake(Strict):
    type: Literal["hello"]
    version: Literal["1"]
    device: Key
    token: str = Field(default="", max_length=1024)


class Capability(Strict):
    id: Key
    kind: Literal["tool", "action", "speech", "display", "message", "input"]
    description: str = Field(default="", max_length=300)
    inputSchema: dict = Field(default_factory=dict)
    intentSchema: dict | None = None
    outputSchema: dict | None = None
    modes: list[Literal["exact", "intent"]] = Field(default=["exact"], min_length=1, max_length=2)
    supports: list[Literal["cancel", "status", "audio"]] = Field(default_factory=list, max_length=3)

    @model_validator(mode="after")
    def normalize(self) -> Self:
        if len(set(self.modes)) != len(self.modes) or ("intent" in self.modes) != (
            self.intentSchema is not None
        ):
            raise ValueError("invalid modes")
        if "audio" in self.supports and self.kind != "speech":
            raise ValueError("audio references require speech")
        if self.kind == "input" and self.supports:
            raise ValueError("inputs cannot handle control frames")
        if self.kind != "action" and self.intentSchema is not None:
            raise ValueError("only actions accept intent")
        if self.kind in {"message", "speech", "display", "input"}:
            schema = {
                "type": "object",
                "properties": {"text": {"type": "string", "minLength": 1, "maxLength": 8000}},
                "required": ["text"],
                "additionalProperties": False,
            }
            if self.inputSchema and self.inputSchema != schema:
                raise ValueError("text channels use the standard text schema")
            self.inputSchema = schema
        for name in ("inputSchema", "intentSchema", "outputSchema"):
            raw = getattr(self, name)
            if raw is None:
                continue
            schema = restricted_schema(raw)
            if not isinstance(schema["properties"], dict):
                raise ValueError("properties required")
            if self.kind == "action" and name != "outputSchema":
                # No open-ended text field on a motion-only device.
                for field in schema["properties"].values():
                    if not isinstance(field, dict) or not (
                        field.get("type") in ("integer", "number", "boolean") or field.get("enum")
                    ):
                        raise ValueError("action parameters must be enums, booleans or numbers")
            setattr(self, name, schema)
        return self


class Catalog(Strict):
    type: Literal["catalog.result"]
    revision: Key
    resource: Key
    capabilities: list[Capability] = Field(max_length=128)
    request_id: Key | None = None

    def snapshot(self) -> dict:
        items = {c.id: c.model_dump() for c in self.capabilities}
        if len(items) != len(self.capabilities):
            raise ValueError("duplicate capability")
        data = dict(resource=self.resource, revision=self.revision, items=items)
        if len(json.dumps(data, allow_nan=False).encode()) > MAX_FRAME:
            raise ValueError("catalog too large")
        return data


class Grant(Strict):
    source: Key
    capability: Key
    mode: Literal["exact", "intent", "mirror"] = "exact"
    policy: Literal["off", "confirm", "allow", "allow_activity"]
    version: int = 0
    revision: Key | None = None
    snapshot: Key | None = None


class Receipt(Strict):
    type: Literal["receipt", "result", "progress"]
    operation_id: Key
    generation: int
    sequence: int = Field(gt=0, lt=2**31)
    state: Literal["accepted", "started", "completed", "rejected", "failed", "cancelled", "unknown"]
    result: dict | None = None
    evidence: dict = Field(default_factory=dict)
    original_generation: int | None = None


class Input(Strict):
    type: Literal["input.final", "interrupt"]
    event_id: Key
    turn_id: Key | None = None
    capability: Key
    text: str = Field(default="", max_length=8000)


def validate(schema: dict, value: dict) -> None:
    if len(json.dumps(value, allow_nan=False).encode()) > 64000 or not Draft202012Validator(
        schema
    ).is_valid(value):
        raise ValueError("arguments do not match the capability")


def fingerprint(ep, cap: dict, source_key: str) -> str:
    return digest([ep.actor_id, ep.id, ep.device, ep.catalog["resource"], cap, source_key])
