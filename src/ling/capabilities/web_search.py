"""Turn-scoped search. The model chooses a permitted source and can change it after a miss."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

import httpx

from ling.capabilities.search_sources import search_bilibili, search_browser
from ling.capabilities.tools import ToolRegistry, ToolRisk, ToolSpec
from ling.capabilities.web_read import PublicWebReadError, read_public_page
from ling.ports.config import DialoguePolicy
from ling.ports.tool_ids import WEB_SEARCH_TOOL_ID as WEB_SEARCH_TOOL_ID

_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"
_MAX_QUERY = 240
_MAX_RESPONSE = 256 * 1024
_RESULTS = 3
_PAGE_EXCERPT_CHARS = 1800
_COMMAND = re.compile(r"^(?:/search(?:$|[\s:：])|搜索\s*[:：])", re.IGNORECASE)


# A direct delegation with a quoted payload is as unambiguous as /search.
# Do not convert everyday conversation or text before/after a quote into a query.
_QUOTED_REQUEST = re.compile(r"^(?:请)?(?:你)?帮我(?:上网)?(?:搜索|搜一下|搜一搜|查一下|查一查|搜)\s*")
_QUOTE_PAIRS = {"「": "」", "『": "』", "“": "”", '"': '"'}


def _delegated_payload(text: str) -> str | None:
    match = _QUOTED_REQUEST.match(text)
    if match is None:
        return None
    quoted = text[match.end():].strip().removesuffix("。").strip()
    close = _QUOTE_PAIRS.get(quoted[:1])
    if len(quoted) < 2 or close is None or not quoted.endswith(close):
        return None
    inner = quoted[1:-1]
    if any(char in inner for char in (quoted[0], close)):
        return None
    return inner


def has_explicit_search_command(user_text: str) -> bool:
    """Recognize explicit syntax even if the bounded query is invalid."""
    text = user_text.strip()
    return _COMMAND.match(text) is not None or _delegated_payload(text) is not None


def explicit_search_query(user_text: str) -> str | None:
    """Parse a command or the exact quoted text the user delegated."""
    text = user_text.strip()
    command = _COMMAND.match(text)
    return _query_text(text[command.end():] if command else _delegated_payload(text))


def _query_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not 0 < len(text) <= _MAX_QUERY or any(ord(char) < 32 for char in text):
        return None
    return text


def search_sources(policy: DialoguePolicy, key: str) -> tuple[str, ...]:
    if not policy.tools_enabled:
        return ()
    return tuple(name for name, enabled in (
        ("brave", bool(key)), ("browser", policy.browser_search_enabled),
        ("bilibili", policy.bilibili_search_enabled),
    ) if enabled)


def register_web_search(
    registry: ToolRegistry, *, key: str, sources: tuple[str, ...] = ("brave",),
    query: str | None = None, user_text: str = "",
    authorized: Callable[[str], Awaitable[bool]] | None = None,
    preview_first: bool = True,
) -> None:
    results: dict[str, dict] = {}
    attempted: set[str] = set()
    current = ""
    sent_query: str | None = None
    opened: dict[tuple[str, int], dict] = {}

    async def search(args: dict[str, object]) -> str:
        nonlocal current, sent_query
        opening = "open_result" in args
        source = args.get("source", current if opening else sources[0])
        if not isinstance(source, str) or source not in sources:
            raise ValueError("此来源未开放")
        if authorized is not None and not await authorized(source):
            raise ValueError("搜索授权已变更，请重新核对")
        if opening:
            number = args["open_result"]
            if type(number) is not int or "query" in args or source not in results:
                raise ValueError("只能按本轮已经返回的结果序号打开正文")
            data = results[source]
            rows = data["results"]
            if not 1 <= number <= len(rows):
                raise ValueError("没有这个搜索结果")
            if source == "bilibili":
                raise ValueError("B 站结果是视频简介，如有观看工具可按其权限查看视频")
            token = (source, number)
            reused = token in opened
            if not reused:
                opened[token] = await _open_page(rows[number - 1]["url"])
            return json.dumps({"source": source, "result_number": number,
                               "reused": reused, **opened[token]}, ensure_ascii=False)
        selected = query
        if selected is None:
            selected = _query_text(args.get("query"))
            if selected is None or selected not in user_text:
                raise ValueError("请从用户当前消息中原样摘取查询词")
        elif "query" in args:
            raise ValueError("本次搜索已指定查询词")
        if sent_query is not None and sent_query != selected:
            raise ValueError("切换来源时只能沿用本轮查询词")
        if source in results:
            current = source
            return json.dumps({**results[source], "reused": True}, ensure_ascii=False)
        if source in attempted:
            raise ValueError("本轮已尝试该来源，请根据实际结果决定是否换来源")
        sent_query = selected
        attempted.add(source)
        remaining = [name for name in sources if name not in attempted]
        try:
            if source == "brave":
                raw = await _search(key, selected) if preview_first else await _search(key, selected, preview_first=False)
                data = json.loads(raw)
            elif source == "browser":
                data = {"results": await search_browser(selected)}
            else:
                data = {"results": await search_bilibili(selected), "kind": "video_metadata"}
        except ValueError as exc:
            hint = "。可换用 " + "、".join(remaining) if remaining else ""
            raise ValueError(f"{source} 搜索失败，{exc}{hint}") from None
        current = source
        data["source"] = source
        data["other_sources"] = remaining
        if source == "brave" and preview_first and data["results"]:
            opened[(source, 1)] = {k: data[k] for k in ("page", "page_error") if k in data}
        results[source] = data
        return json.dumps(data, ensure_ascii=False)

    properties: dict[str, object] = {
        "source": {"type": "string", "enum": list(sources),
                   "description": f"选择一个已获准的来源。缺省为 {sources[0]}。"},
        "open_result": {"type": "integer", "minimum": 1, "maximum": _RESULTS,
                        "description": "按序号读网页正文，省略来源时使用上次结果。不要同时填 query。"},
    }
    if query is None:
        properties["query"] = {"type": "string", "minLength": 1, "maxLength": _MAX_QUERY}
    descriptions = {"browser": "browser 匿名网页检索，可按序号读正文",
                    "brave": "brave 网页搜索，尝试读首条正文",
                    "bilibili": "bilibili 搜 B 站视频，仅返回标题和简介，不能据此声称看过"}
    help_text = "查询词由用户指定，无需传入。" if query else "query 从对方本轮发言中原样摘取，不带无关隐私。"
    registry.register(
        ToolSpec(
            tool_id=WEB_SEARCH_TOOL_ID, version="1.1.0",
            description=("需要实时或公开资料时可选择" + "、".join(descriptions[s] for s in sources)
                         + "。" + help_text + "无结果、失败或需要核对时可换来源沿用原词。摘要不等于正文。"),
            risk=ToolRisk.read_only, requires_confirmation=False, reversible=True,
            timeout_seconds=14, model_callable=True, model_result_chars=7000,
            input_schema={"type": "object", "properties": properties, "additionalProperties": False},
        ),
        search,
    )


async def _search(key: str, query: str, *, preview_first: bool = True) -> str:
    try:
        async with (
            asyncio.timeout(7),
            httpx.AsyncClient(timeout=6, follow_redirects=False, trust_env=False) as client,
            client.stream(
                "GET", _ENDPOINT,
                params={"q": query, "count": _RESULTS},
                headers={
                    "X-Subscription-Token": key,
                    "Accept": "application/json",
                    "Accept-Encoding": "identity",
                },
            ) as response,
        ):
            if response.status_code in {401, 403}:
                raise ValueError("网页搜索服务未授权，请检查部署的 Brave Search API 密钥")
            if response.status_code == 429:
                raise ValueError("网页搜索额度或频率受限，请稍后重试")
            if response.status_code != 200:
                raise ValueError("网页搜索服务暂不可用")
            if response.headers.get("content-encoding", "identity").lower().strip() != "identity":
                raise ValueError("网页搜索服务返回了不支持的压缩响应")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > _MAX_RESPONSE:
                    raise ValueError("网页搜索响应超过大小限制")
                body.extend(chunk)
    except (TimeoutError, httpx.HTTPError):
        raise ValueError("未能连接网页搜索服务，请检查网络后重试") from None

    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        raise ValueError("网页搜索服务返回了无法读取的响应") from None
    if not isinstance(data, dict):
        raise ValueError("网页搜索服务返回了无法读取的响应")
    web = data.get("web", {})
    rows = web.get("results", []) if isinstance(web, dict) else []
    results = []
    for row in rows[:_RESULTS] if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        url = row.get("url")
        if not isinstance(url, str) or len(url) > 400 or any(c.isspace() for c in url):
            continue
        try:
            parsed = urlsplit(url)
            if (
                parsed.scheme not in {"https", "http"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
            ):
                continue
        except ValueError:
            continue
        results.append({
            "url": url,
            "title": str(row.get("title") or "")[:100],
            "snippet": str(row.get("description") or "")[:240],
        })
    payload: dict[str, object] = {"results": results}
    if results and preview_first:
        payload.update(await _open_page(results[0]["url"]))
    return json.dumps(payload, ensure_ascii=False)


async def _open_page(url: str) -> dict:
    try:
        page = await read_public_page(url)
    except PublicWebReadError as exc:
        return {"page_error": {"url": url, "reason": exc.reason, "detail": str(exc)}}
    return {"page": {
        "url": page.url, "title": page.title, "text": page.text[:_PAGE_EXCERPT_CHARS],
        "truncated": page.truncated or len(page.text) > _PAGE_EXCERPT_CHARS,
    }}
