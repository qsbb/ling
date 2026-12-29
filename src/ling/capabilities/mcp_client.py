"""标准 MCP（Model Context Protocol）Streamable HTTP 客户端与服务存储。

提供：
1. ``McpHttpClient``：基于 ``httpx.AsyncClient`` 的 JSON-RPC 2.0 Streamable HTTP 客户端，
   支持 ``initialize`` / ``tools/list`` 探测与 ``tools/call`` 调用，兼容 JSON 与
   ``text/event-stream`` 单帧响应；
2. ``McpServerStore``：基于本地 JSON 文件的原子持久化仓库，密钥与公开视图严格隔离，
   新探测工具默认全部关闭（fail-closed）；
3. ``check_tool_execution_policy``：按工具启用态、敏感确认标记与渠道交互能力判定执行策略。
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from jsonschema import Draft202012Validator, SchemaError
from pydantic import BaseModel, ConfigDict, Field

MCP_PROTOCOL_VERSION = "2025-03-26"
MCP_SERVERS_FILENAME = "mcp_servers.json"
_MAX_ENDPOINT_LENGTH = 500
_MAX_CATALOGUE_PAGES = 32  # Bound even a peer that keeps issuing fresh cursors.
_CALL_REQUEST_ID = 3  # Preserve the single-page sequence 1 (init), 2 (list), 3 (call).
_MAX_RESPONSE_BYTES = 1024 * 1024  # 1 MiB
_NON_INTERACTIVE_CHANNELS = frozenset({"onebot", "qqbot", "wechat", "bilibili"})


class McpClientError(RuntimeError):
    """MCP 通信、协议解析或远端 JSON-RPC 返回错误。"""


class McpNegotiationError(McpClientError):
    """The server did not negotiate a supported tool session."""


class McpCatalogueError(McpClientError):
    """No item from an unfinished or ambiguous listing may authorize execution."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"MCP 工具目录不完整，{reason}")


def matches_input_schema(expected: dict[str, Any] | None, actual: dict[str, Any]) -> bool:
    """Compare the original JSON declarations, before restricting outbound arguments.

    Missing previews are filled from the current listing. Legacy unbound grants
    still need the live argument check. An explicit empty object is a binding.
    """
    if expected is None:
        return True
    # Mapping equality conflates JSON booleans and numbers, including in nested lists.
    try:
        return json.dumps(expected, sort_keys=True, allow_nan=False) == json.dumps(
            actual, sort_keys=True, allow_nan=False,
        )
    except (ValueError, TypeError, RecursionError):
        return False


def validate_mcp_endpoint(url: str) -> str:
    """校验 MCP 服务端点 URL。

    仅允许 ``http://`` 或 ``https://``，必须包含合法 hostname，长度不超过 500 字符。
    非法输入抛出 ``ValueError``。
    """
    if not isinstance(url, str):
        raise ValueError("MCP 端点必须是字符串")
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("MCP 端点不能为空")
    if len(cleaned) > _MAX_ENDPOINT_LENGTH:
        raise ValueError(f"MCP 端点长度不能超过 {_MAX_ENDPOINT_LENGTH} 字符")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned) or "\\" in cleaned:
        raise ValueError("MCP 端点包含非法空白或控制字符")

    parts = urlsplit(cleaned)
    if parts.scheme not in {"http", "https"}:
        raise ValueError("MCP 端点仅支持 http:// 或 https:// 协议")
    if not parts.hostname or parts.hostname.strip(".") == "":
        raise ValueError("MCP 端点必须包含合法主机名")
    # 触发端口范围校验（非法端口会抛 ValueError），并拒绝 0 端口
    if parts.port == 0:
        raise ValueError("MCP 端点端口无效")
    return cleaned


class McpToolSpec(BaseModel):
    """探测到的 MCP 工具描述。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    description: str = Field(default="", max_length=2000)
    input_schema: dict[str, Any] = Field(default_factory=dict)


class McpProbeResult(BaseModel):
    """MCP 端点探测结果。"""

    model_config = ConfigDict(extra="forbid")

    server_name: str
    server_version: str
    tools: list[McpToolSpec] = Field(default_factory=list)


class McpCallResult(BaseModel):
    """MCP ``tools/call`` 返回结果。"""

    model_config = ConfigDict(extra="forbid")

    is_error: bool = False
    text: str = ""
    truncated: bool = False


class McpToolGrant(BaseModel):
    """单个 MCP 工具的本地授权配置（fail-closed：默认禁用）。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    description: str = Field(default="", max_length=2000)
    input_schema: dict[str, Any] | None = None
    enabled: bool = False
    requires_confirmation: bool = False


class McpServerRecord(BaseModel):
    """MCP 服务的公开脱敏视图（绝不包含明文 Token）。"""

    model_config = ConfigDict(extra="forbid")

    id: str
    generation: int = 0
    name: str
    endpoint: str
    enabled: bool = True
    auth_header_name: str | None = None
    has_auth_token: bool = False
    tools: list[McpToolGrant] = Field(default_factory=list)
    last_probed_at: str | None = None
    last_error: str | None = None


class _StoredMcpServer(BaseModel):
    """落盘用内部记录，包含鉴权密钥；对外必须经 ``to_public()`` 脱敏。"""

    model_config = ConfigDict(extra="forbid")

    id: str
    generation: int = 0
    name: str
    endpoint: str
    enabled: bool = True
    auth_header_name: str | None = None
    auth_token: str | None = None
    tools: list[McpToolGrant] = Field(default_factory=list)
    last_probed_at: str | None = None
    last_error: str | None = None

    def to_public(self, *, only_tool: str | None = None) -> McpServerRecord:
        return McpServerRecord(
            id=self.id,
            generation=self.generation,
            name=self.name,
            endpoint=self.endpoint,
            enabled=self.enabled,
            auth_header_name=self.auth_header_name,
            has_auth_token=bool(self.auth_token),
            tools=[
                tool.model_copy(deep=True) for tool in self.tools
                if only_tool is None or tool.name == only_tool
            ],
            last_probed_at=self.last_probed_at,
            last_error=self.last_error,
        )

    def auth_headers(self) -> dict[str, str]:
        header = (self.auth_header_name or "Authorization").strip()
        return {header: self.auth_token} if header and self.auth_token else {}


class _StoredRegistry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["v1"] = "v1"
    servers: list[_StoredMcpServer] = Field(default_factory=list)


class ToolPolicyDecision(BaseModel):
    """工具执行策略判定结果。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed: bool
    decision: Literal["allow", "denied", "needs_confirmation", "requires_web_confirmation"]
    message: str | None = None


def check_tool_execution_policy(
    tool: McpToolGrant,
    *,
    channel: str,
    confirmed: bool,
) -> ToolPolicyDecision:
    """判定 MCP 工具在当前渠道和确认状态下是否允许执行。

    - 未启用 → 拒绝（``denied``）；
    - ``requires_confirmation=True`` 且 ``not confirmed``：
      - ``channel == "web"`` → ``needs_confirmation``（网页弹确认卡）；
      - 非交互渠道（``onebot`` / ``qqbot`` / ``wechat`` / ``bilibili`` 及其他非 web 渠道）
        → ``requires_web_confirmation``，附带人话提示；
    - 其余情况 → 允许（``allow``）。
    """
    if not tool.enabled:
        return ToolPolicyDecision(
            allowed=False,
            decision="denied",
            message="该工具尚未启用",
        )
    if tool.requires_confirmation and not confirmed:
        normalized = (channel or "").strip().lower()
        if normalized == "web":
            return ToolPolicyDecision(
                allowed=False,
                decision="needs_confirmation",
                message="该工具需要确认后执行",
            )
        if normalized in _NON_INTERACTIVE_CHANNELS or normalized != "web":
            return ToolPolicyDecision(
                allowed=False,
                decision="requires_web_confirmation",
                message="该工具属于敏感操作，请在 Web 控制台确认后执行",
            )
    return ToolPolicyDecision(allowed=True, decision="allow", message=None)


def _extract_sse_json(body_text: str) -> dict[str, Any]:
    """从 ``text/event-stream`` 响应中提取 JSON-RPC 帧（支持单帧与多行 data）。"""
    events: list[str] = []
    current_data: list[str] = []
    for raw_line in body_text.splitlines():
        line = raw_line.strip("\r")
        if line == "":
            if current_data:
                events.append("\n".join(current_data))
                current_data = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            current_data.append(line[5:].lstrip(" "))
    if current_data:
        events.append("\n".join(current_data))

    parsed_objects: list[dict[str, Any]] = []
    for data_str in events:
        if not data_str.strip():
            continue
        try:
            obj = json.loads(data_str)
        except (ValueError, RecursionError):
            continue
        if isinstance(obj, dict):
            parsed_objects.append(obj)

    for obj in parsed_objects:
        if "result" in obj or "error" in obj:
            return obj
    if parsed_objects:
        return parsed_objects[0]
    raise McpClientError("MCP SSE 响应中未找到有效 JSON-RPC 数据帧")


def _extract_call_text(content: Any) -> str:
    """将 MCP ``tools/call`` 的 ``content`` 字段汇总为可读文本。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
                elif "data" in item:
                    parts.append(str(item["data"]))
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    if isinstance(content, dict):
        if isinstance(content.get("text"), str):
            return content["text"]
        return json.dumps(content, ensure_ascii=False)
    return str(content)


class McpHttpClient:
    """标准 MCP Streamable HTTP（JSON-RPC 2.0）客户端。"""

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    @staticmethod
    def _build_headers(
        headers: Mapping[str, str] | None = None,
        *,
        session_id: str | None = None,
    ) -> dict[str, str]:
        merged: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if headers:
            for key, value in headers.items():
                k = str(key).strip()
                if k and value is not None:
                    merged[k] = str(value)
        if session_id:
            merged["Mcp-Session-Id"] = session_id
        return merged

    @staticmethod
    def _parse_rpc_response(response: httpx.Response, request_id: int) -> dict[str, Any]:
        if not response.is_success:
            raise McpClientError(f"MCP 服务返回 HTTP {response.status_code}")
        raw = response.content
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise McpClientError("MCP 响应体超出大小限制")

        content_type = response.headers.get("content-type", "").lower()
        if "text/event-stream" in content_type:
            payload = _extract_sse_json(response.text)
        else:
            try:
                payload = response.json()
            except (ValueError, RecursionError) as exc:
                raise McpClientError("MCP 响应不是有效 JSON") from exc

        if not isinstance(payload, dict):
            raise McpClientError("MCP 响应顶层必须是 JSON 对象")
        if payload.get("jsonrpc") != "2.0" or type(payload.get("id")) is not int or payload["id"] != request_id:
            raise McpClientError("MCP 回执与请求不匹配")
        if payload.get("error") is not None:
            # Remote error messages may echo credentials, arguments or cursors.
            raise McpClientError("MCP JSON-RPC 请求失败")
        result = payload.get("result")
        if not isinstance(result, dict):
            raise McpClientError("MCP 响应缺少有效的 result 对象")
        return result

    async def _post_rpc(
        self,
        client: httpx.AsyncClient,
        endpoint: str,
        payload: dict[str, Any],
        *,
        headers: Mapping[str, str] | None = None,
        session_id: str | None = None,
    ) -> tuple[dict[str, Any], str | None]:
        req_headers = self._build_headers(headers, session_id=session_id)
        try:
            response = await client.post(endpoint, json=payload, headers=req_headers)
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
            raise McpClientError("无法连接 MCP 服务") from exc
        result = self._parse_rpc_response(response, payload["id"])
        next_session = response.headers.get("mcp-session-id", session_id)
        return result, next_session

    async def probe(
        self,
        endpoint: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float = 10.0,
    ) -> McpProbeResult:
        result, _ = await self.open_session(endpoint, headers=headers, timeout=timeout)
        return result

    async def open_session(
        self, endpoint: str, *, headers: Mapping[str, str] | None = None, timeout: float = 10.0,
    ) -> tuple[McpProbeResult, str | None]:
        """只在探测或实际调用时建立会话，保留服务返回的会话标识。"""
        validated = validate_mcp_endpoint(endpoint)
        init_payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "ling", "version": "0.1.1"},
            },
        }
        try:
            async with asyncio.timeout(timeout), httpx.AsyncClient(
                timeout=timeout, transport=self._transport, follow_redirects=False, trust_env=False,
            ) as client:
                init, session_id = await self._post_rpc(client, validated, init_payload, headers=headers)
                if init.get("protocolVersion") != MCP_PROTOCOL_VERSION:
                    raise McpNegotiationError("MCP 协议版本缺失或不受支持")
                # Some older peers omit capabilities entirely. An explicit
                # capabilities object without tools does not offer tools/list.
                if "capabilities" in init:
                    capabilities = init["capabilities"]
                    if not isinstance(capabilities, dict) or not isinstance(capabilities.get("tools"), dict):
                        raise McpNegotiationError("MCP 服务未声明工具能力")
                try:
                    ready = await client.post(
                        validated, headers=self._build_headers(headers, session_id=session_id),
                        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    )
                except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
                    raise McpClientError("MCP 初始化通知失败") from exc
                if not ready.is_success or ready.headers.get("mcp-session-id", session_id) != session_id:
                    raise McpClientError("MCP 服务未接受当前会话初始化")
                tools = await self._list_tools(client, validated, headers, session_id)
        except TimeoutError as exc:
            raise McpCatalogueError("已超过探测时间上限") from exc

        info = init.get("serverInfo")
        info = info if isinstance(info, dict) else {}
        return McpProbeResult(
            server_name=str(info.get("name") or "unknown"),
            server_version=str(info.get("version") or ""),
            tools=tools,
        ), session_id

    async def _list_tools(
        self, client: httpx.AsyncClient, endpoint: str,
        headers: Mapping[str, str] | None, session_id: str | None,
    ) -> list[McpToolSpec]:
        tools: dict[str, McpToolSpec] = {}
        seen: set[str] = set()
        params: dict[str, str] = {}
        for page in range(_MAX_CATALOGUE_PAGES):
            try:
                listing, current_session = await self._post_rpc(
                    client, endpoint,
                    {
                        "jsonrpc": "2.0", "id": 2 if page == 0 else _CALL_REQUEST_ID + page,
                        "method": "tools/list", "params": params,
                    },
                    headers=headers, session_id=session_id,
                )
            except McpClientError as exc:
                raise McpCatalogueError("读取分页失败") from (exc.__cause__ or exc)
            if current_session != session_id:
                raise McpCatalogueError("分页会话发生变化")
            items = listing.get("tools")
            if not isinstance(items, list):
                raise McpCatalogueError("缺少有效的工具列表")
            for item in items:
                tool = self._parse_tool(item)
                if tool.name in tools:
                    raise McpCatalogueError("存在同名工具")
                tools[tool.name] = tool
            if "nextCursor" not in listing:
                return list(tools.values())
            cursor = listing["nextCursor"]
            if not isinstance(cursor, str) or cursor in seen:
                raise McpCatalogueError("分页游标无效或重复")
            seen.add(cursor)
            params = {"cursor": cursor}
        raise McpCatalogueError("已超过分页上限")

    @staticmethod
    def _parse_tool(item: Any) -> McpToolSpec:
        if not isinstance(item, dict):
            raise McpCatalogueError("工具声明无效")
        name = item.get("name")
        schema = item.get("inputSchema", item.get("input_schema"))
        if (
            not isinstance(name, str) or not name or name != name.strip()
            or not isinstance(schema, dict)
            or schema.get("type", "object") != "object"
            or not isinstance(schema.get("properties", {}), dict)
        ):
            raise McpCatalogueError("工具名或参数结构无效")
        try:
            # Validate every raw declaration, including unselected tools. Meta-schema
            # validation does not resolve references supplied by the server.
            Draft202012Validator.check_schema(schema)
            return McpToolSpec(name=name, description=item.get("description", ""), input_schema=schema)
        except (SchemaError, ValueError, RecursionError) as exc:
            raise McpCatalogueError("工具声明无效") from exc

    async def call_tool(
        self,
        endpoint: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float = 20.0,
    ) -> McpCallResult:
        """发送 ``tools/call`` 调用远端 MCP 工具。"""
        validated = validate_mcp_endpoint(endpoint)
        if not isinstance(tool_name, str) or not tool_name.strip():
            raise ValueError("tool_name 不能为空")
        payload = {
            "jsonrpc": "2.0",
            "id": _CALL_REQUEST_ID,
            "method": "tools/call",
            "params": {
                "name": tool_name.strip(),
                "arguments": dict(arguments) if arguments else {},
            },
        }
        async with httpx.AsyncClient(
            timeout=timeout,
            transport=self._transport,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            result, _ = await self._post_rpc(client, validated, payload, headers=headers)

        if not isinstance(result.get("isError", False), bool) or not isinstance(result.get("content"), list):
            raise McpClientError("无法核实 MCP 执行回执")
        is_error = result.get("isError", False)
        text = _extract_call_text(result.get("content"))
        return McpCallResult(is_error=is_error, text=text, truncated=result.get("truncated") is True)


class McpServerStore:
    """MCP 服务持久化仓库（原子写 JSON，密钥与公开视图隔离）。"""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> _StoredRegistry:
        if not self._path.exists():
            return _StoredRegistry()
        raw = self._path.read_text(encoding="utf-8")
        if not raw.strip():
            return _StoredRegistry()
        return _StoredRegistry.model_validate_json(raw)

    def _save(self, registry: _StoredRegistry) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = registry.model_dump_json(indent=2)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self._path.name}.",
            suffix=".tmp",
            dir=str(self._path.parent),
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self._path)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

    @staticmethod
    def _normalize_grant(item: McpToolGrant | McpToolSpec | Mapping[str, Any]) -> McpToolGrant:
        if isinstance(item, McpToolGrant):
            return item.model_copy(deep=True)
        if isinstance(item, McpToolSpec):
            # fail-closed: 新探测工具默认全部关闭
            return McpToolGrant(
                name=item.name,
                description=item.description,
                input_schema=item.input_schema,
                enabled=False,
                requires_confirmation=False,
            )
        return McpToolGrant.model_validate(dict(item))

    def list_servers(self) -> list[McpServerRecord]:
        return [item.to_public() for item in self._load().servers]

    def get_server(self, server_id: str) -> McpServerRecord | None:
        for item in self._load().servers:
            if item.id == server_id:
                return item.to_public()
        return None

    def get_auth_headers(self, server_id: str) -> dict[str, str]:
        """仅限内部调用工具时读取鉴权请求头，不对外暴露明文 Token。"""
        for item in self._load().servers:
            if item.id == server_id:
                return item.auth_headers()
        return {}

    def for_execution(
        self, server_id: str, tool_name: str
    ) -> tuple[McpServerRecord, dict[str, str]] | None:
        """Internal only. Read the named grants and request headers from the same file version."""
        matches = [s for s in self._load().servers if s.id == server_id]
        if len(matches) != 1:
            return None
        server = matches[0]
        # Preserve duplicate grants so that the caller can reject an ambiguous name.
        return server.to_public(only_tool=tool_name), server.auth_headers()

    def register_server(
        self,
        *,
        name: str,
        endpoint: str,
        auth_header_name: str | None = None,
        auth_token: str | None = None,
        tools: Sequence[McpToolGrant | McpToolSpec | Mapping[str, Any]] = (),
        enabled: bool = True,
        last_probed_at: str | None = None,
        last_error: str | None = None,
    ) -> McpServerRecord:
        validated_endpoint = validate_mcp_endpoint(endpoint)
        cleaned_name = name.strip()
        if not cleaned_name:
            raise ValueError("MCP 服务名称不能为空")

        cleaned_header = auth_header_name.strip() if auth_header_name else None
        cleaned_token = auth_token.strip() if auth_token else None
        if cleaned_token and not cleaned_header:
            cleaned_header = "Authorization"

        normalized_tools = [self._normalize_grant(t) for t in tools]
        now_iso = last_probed_at or datetime.now(UTC).isoformat()

        registry = self._load()
        stored = _StoredMcpServer(
            id=f"mcp_{secrets.token_hex(6)}",
            name=cleaned_name,
            endpoint=validated_endpoint,
            enabled=enabled,
            auth_header_name=cleaned_header,
            auth_token=cleaned_token,
            tools=normalized_tools,
            last_probed_at=now_iso,
            last_error=last_error,
        )
        registry.servers.append(stored)
        self._save(registry)
        return stored.to_public()

    def update_server(
        self,
        server_id: str,
        *,
        name: str | None = None,
        enabled: bool | None = None,
        tools: Sequence[McpToolGrant | Mapping[str, Any]] | None = None,
        last_probed_at: str | None = None,
        last_error: str | None = None,
    ) -> McpServerRecord:
        registry = self._load()
        target: _StoredMcpServer | None = None
        for item in registry.servers:
            if item.id == server_id:
                target = item
                break
        if target is None:
            raise KeyError(server_id)

        if name is not None:
            cleaned_name = name.strip()
            if not cleaned_name:
                raise ValueError("MCP 服务名称不能为空")
            target.name = cleaned_name
        if enabled is not None:
            target.enabled = enabled
        if last_probed_at is not None:
            target.last_probed_at = last_probed_at
        if last_error is not None:
            target.last_error = last_error

        if tools is not None:
            existing_by_name = {tool.name: tool for tool in target.tools}
            for patch in tools:
                if isinstance(patch, McpToolGrant):
                    patch_dict: dict[str, Any] = patch.model_dump()
                else:
                    patch_dict = dict(patch)
                tool_name = str(patch_dict.get("name", "")).strip()
                if not tool_name:
                    raise ValueError("工具名称不能为空")
                current = existing_by_name.get(tool_name)
                if current is not None:
                    if current.input_schema is None and patch_dict.get("input_schema") is not None:
                        current.input_schema = patch_dict["input_schema"]
                    if patch_dict.get("description") is not None:
                        current.description = str(patch_dict["description"])
                    if patch_dict.get("enabled") is not None:
                        current.enabled = bool(patch_dict["enabled"])
                    if patch_dict.get("requires_confirmation") is not None:
                        current.requires_confirmation = bool(patch_dict["requires_confirmation"])
                else:
                    new_grant = McpToolGrant(
                        name=tool_name,
                        description=str(patch_dict.get("description") or ""),
                        input_schema=patch_dict.get("input_schema"),
                        enabled=bool(patch_dict.get("enabled", False)),
                        requires_confirmation=bool(patch_dict.get("requires_confirmation", False)),
                    )
                    target.tools.append(new_grant)
                    existing_by_name[tool_name] = new_grant

        target.generation += 1
        self._save(registry)
        return target.to_public()

    def delete_server(self, server_id: str) -> bool:
        registry = self._load()
        remaining = [item for item in registry.servers if item.id != server_id]
        if len(remaining) == len(registry.servers):
            return False
        registry.servers = remaining
        self._save(registry)
        return True
