"""标准 MCP（Model Context Protocol）服务端点探测与管理 API。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from ling.api.deps import CurrentAuth, SettingsDep
from ling.api.errors import LingError
from ling.capabilities.mcp_client import (
    MCP_SERVERS_FILENAME,
    McpClientError,
    McpHttpClient,
    McpServerStore,
    McpToolGrant,
)
from ling.contracts.v1 import ErrorCode

router = APIRouter(tags=["mcp"])


class McpProbeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    endpoint: str = Field(min_length=1, max_length=500)
    auth_header_name: str | None = Field(default=None, max_length=128)
    auth_token: str | None = Field(default=None, max_length=2048)


class McpToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    description: str = Field(default="", max_length=2000)
    input_schema: dict[str, Any] | None = None
    enabled: bool = False
    requires_confirmation: bool = False


class McpRegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    endpoint: str = Field(min_length=1, max_length=500)
    auth_header_name: str | None = Field(default=None, max_length=128)
    auth_token: str | None = Field(default=None, max_length=2048)
    tools: list[McpToolInput] = Field(default_factory=list)


class McpToolPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=2000)
    enabled: bool | None = None
    requires_confirmation: bool | None = None


class McpUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=128)
    enabled: bool | None = None
    tools: list[McpToolPatch] | None = None


def _require_owner(auth: CurrentAuth) -> None:
    if auth.user.role != "owner":
        raise LingError(ErrorCode.forbidden, "MCP 管理操作仅限 owner 执行", status_code=403)


def _get_store(settings: SettingsDep) -> McpServerStore:
    return McpServerStore(settings.data_dir / MCP_SERVERS_FILENAME)


def _get_client(request: Request) -> McpHttpClient:
    try:
        client = request.app.state.mcp_client
    except AttributeError:
        return McpHttpClient()
    return client if isinstance(client, McpHttpClient) else McpHttpClient()


def _build_probe_headers(
    auth_header_name: str | None,
    auth_token: str | None,
) -> dict[str, str] | None:
    token = auth_token.strip() if auth_token else ""
    if not token:
        return None
    header_name = (auth_header_name or "Authorization").strip() or "Authorization"
    return {header_name: token}


@router.post("/mcp/probe")
async def probe_mcp_server(
    body: McpProbeRequest,
    auth: CurrentAuth,
    request: Request,
) -> dict[str, Any]:
    _require_owner(auth)
    client = _get_client(request)
    headers = _build_probe_headers(body.auth_header_name, body.auth_token)
    try:
        result = await client.probe(body.endpoint, headers=headers)
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from exc
    except McpClientError as exc:
        raise LingError(
            ErrorCode.provider_error, str(exc), status_code=502, retriable=True
        ) from exc
    return {
        "server_name": result.server_name,
        "server_version": result.server_version,
        "tools": [tool.model_dump() for tool in result.tools],
    }


@router.get("/mcp/servers")
async def list_mcp_servers(
    auth: CurrentAuth,
    settings: SettingsDep,
) -> dict[str, Any]:
    _ = auth
    store = _get_store(settings)
    return {"servers": [server.model_dump() for server in store.list_servers()]}


@router.post("/mcp/servers")
async def register_mcp_server(
    body: McpRegisterRequest,
    request: Request,
    auth: CurrentAuth,
    settings: SettingsDep,
) -> dict[str, Any]:
    _require_owner(auth)
    store = _get_store(settings)
    schemas = {}
    # Older consoles omit the probed schema. Resolve it once at registration, not on every chat.
    if any(tool.enabled and tool.input_schema is None for tool in body.tools):
        try:
            listing = await _get_client(request).probe(
                body.endpoint, headers=_build_probe_headers(body.auth_header_name, body.auth_token),
            )
        except (ValueError, McpClientError) as exc:
            raise LingError(ErrorCode.invalid_request, "无法核对工具参数，请重新探测", status_code=422) from exc
        schemas = {tool.name: tool.input_schema for tool in listing.tools}
        if any(tool.enabled and tool.input_schema is None and tool.name not in schemas for tool in body.tools):
            raise LingError(ErrorCode.invalid_request, "工具目录已变化，请重新探测", status_code=422)
    grants = [
        McpToolGrant(
            name=tool.name,
            description=tool.description,
            input_schema=tool.input_schema if tool.input_schema is not None else schemas.get(tool.name),
            enabled=tool.enabled,
            requires_confirmation=tool.requires_confirmation,
        )
        for tool in body.tools
    ]
    try:
        record = store.register_server(
            name=body.name,
            endpoint=body.endpoint,
            auth_header_name=body.auth_header_name,
            auth_token=body.auth_token,
            tools=grants,
        )
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from exc
    return record.model_dump()


@router.patch("/mcp/servers/{server_id}")
async def update_mcp_server(
    server_id: str,
    body: McpUpdateRequest,
    auth: CurrentAuth,
    settings: SettingsDep,
) -> dict[str, Any]:
    _require_owner(auth)
    store = _get_store(settings)
    tool_patches = (
        [patch.model_dump(exclude_none=True) for patch in body.tools]
        if body.tools is not None
        else None
    )
    try:
        record = store.update_server(
            server_id,
            name=body.name,
            enabled=body.enabled,
            tools=tool_patches,
        )
    except KeyError as exc:
        raise LingError(ErrorCode.not_found, f"MCP 服务不存在: {server_id}", status_code=404) from exc
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from exc
    return record.model_dump()


@router.delete("/mcp/servers/{server_id}")
async def delete_mcp_server(
    server_id: str,
    auth: CurrentAuth,
    settings: SettingsDep,
) -> dict[str, Any]:
    _require_owner(auth)
    store = _get_store(settings)
    deleted = store.delete_server(server_id)
    if not deleted:
        raise LingError(ErrorCode.not_found, f"MCP 服务不存在: {server_id}", status_code=404)
    return {"id": server_id, "deleted": True}
