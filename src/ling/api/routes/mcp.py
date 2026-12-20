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
    McpNegotiationError,
    McpProbeResult,
    McpServerStore,
    McpToolGrant,
    matches_input_schema,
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


async def _probe(
    request: Request, endpoint: str, headers: dict[str, str] | None,
) -> McpProbeResult:
    try:
        return await _get_client(request).probe(endpoint, headers=headers)
    except ValueError as exc:
        raise LingError(ErrorCode.invalid_request, str(exc), status_code=422) from exc
    except McpClientError as exc:
        raise LingError(
            ErrorCode.provider_error, str(exc), status_code=502,
            retriable=not isinstance(exc, McpNegotiationError),
        ) from exc


def _check_schemas(
    listing: McpProbeResult, expected: dict[str, dict[str, Any] | None],
) -> dict[str, dict[str, Any]]:
    # A missing tool is evidence of a change only after a complete listing.
    schemas = {tool.name: tool.input_schema for tool in listing.tools}
    for name, schema in expected.items():
        if name not in schemas or not matches_input_schema(schema, schemas[name]):
            raise LingError(ErrorCode.invalid_request, "工具目录已变化，请重新探测", status_code=422)
    return schemas


@router.post("/mcp/probe")
async def probe_mcp_server(
    body: McpProbeRequest,
    auth: CurrentAuth,
    request: Request,
) -> dict[str, Any]:
    _require_owner(auth)
    result = await _probe(request, body.endpoint, _build_probe_headers(body.auth_header_name, body.auth_token))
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
    expected = {tool.name: tool.input_schema for tool in body.tools}
    if len(expected) != len(body.tools):
        raise LingError(ErrorCode.invalid_request, "工具授权名称重复", status_code=422)
    # New consoles supply a preview schema. Older ones ask the host to fill it
    # in. Neither can vouch for the negotiated version or a complete catalogue.
    listing = await _probe(request, body.endpoint, _build_probe_headers(body.auth_header_name, body.auth_token))
    schemas = _check_schemas(listing, expected)
    grants = [
        McpToolGrant(
            name=tool.name,
            description=tool.description,
            input_schema=schemas[tool.name],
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
    request: Request,
    auth: CurrentAuth,
    settings: SettingsDep,
) -> dict[str, Any]:
    _require_owner(auth)
    store = _get_store(settings)
    # Pausing a server or toggling the local switch for existing grants does
    # not assert remote readiness. A new grant must bind the current schema.
    tool_patches = None
    if body.tools:
        server = store.get_server(server_id)
        if server is None:
            raise LingError(ErrorCode.not_found, "MCP 服务不存在", status_code=404)
        if len({patch.name for patch in body.tools}) != len(body.tools):
            raise LingError(ErrorCode.invalid_request, "工具授权名称重复", status_code=422)
        saved = {tool.name: tool for tool in server.tools}
        expected: dict[str, dict[str, Any] | None] = {}
        for patch in body.tools:
            grant = saved.get(patch.name)
            if grant is None:
                expected[patch.name] = None
            elif (patch.enabled is True and not grant.enabled) or (
                grant.requires_confirmation and patch.requires_confirmation is False
                and (grant.enabled if patch.enabled is None else patch.enabled)
            ):
                expected[patch.name] = grant.input_schema
        tool_patches = [patch.model_dump(exclude_none=True) for patch in body.tools]
        if expected:
            listing = await _probe(request, server.endpoint, store.get_auth_headers(server_id))
            schemas = _check_schemas(listing, expected)
            if store.get_server(server_id) != server:
                raise LingError(ErrorCode.conflict, "MCP 授权已变化，请刷新后再试", status_code=409)
            for item in tool_patches:
                if item["name"] in expected:
                    item["input_schema"] = schemas[item["name"]]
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
