"""Local, request-scoped navigation over an already authorized set of definitions.

The index never contains a handler. A match is only a candidate for the next request.
Cursors detect stale pages, and confer no authority on their holder.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from cryptography.exceptions import InvalidTag

from ling.models.request_limits import (
    ContextWindowExceeded,
    definition_tokens,
    limit_request,
    tool_headroom,
    tool_tokens,
)
from ling.ports.config import EffectiveConfig
from ling.ports.model import ChatMessageIn, ModelRequest, ModelTarget, ToolDefinition

if TYPE_CHECKING:
    from ling.infra.security import SecretBox

DISCOVER = "discover_tools"
# Soft cost of a working set, comparable to one default 2,000-character CJK tool result.
# A single complete signature can exceed this. Never truncate a schema or cap the registry.
PAGE_TOKENS = 2_000
QUERY_SCHEMA = {
    "type": "object",
    "properties": {
        "query": {
            "type": "string",
            "maxLength": 512,
            "description": "用途、类别、对象字段或精确工具名。留空浏览全部。",
        },
        "cursor": {
            "type": "string",
            "maxLength": 64,
            "description": "继续浏览时填上页的 next_cursor，可省略原查询。",
        },
    },
    "additionalProperties": False,
}

# Vocabulary for retrieving capabilities, never a classifier for what the role wants to do.
_ALIASES = {
    "qq_get_qun_album_list": "群照片 群合照 照片墙 群友存的照片 群里放照片的地方 影集 相册列表 相册目录",
    "qq_get_group_album_media_list": "翻照片 相册内容 看合照 相片 相册照片 选中相册 照片列表",
    "qq_set_group_card": "群昵称 自己在群里的名字 本群显示名 群名片",
    # The bigram 群标 in 群标记 describes a personal label. Reserve it for
    # the account-only remark, even when only the public rename is granted.
    "qq_set_group_name": "修改群名 群聊名称 讨论组改名 群聊标题 群重命名",
    "qq_set_group_remark": "群备注 群别名 私人群备注 本地群名 群标记",
    "qq_set_friend_remark": "自己看到的称呼 给好友起外号 备注名 朋友别名 私人备注",
    "qq_set_qq_profile": "个人资料 本人昵称 账号名字",
    "qq_set_self_longnick": "个签 个人签名 名片上的签名 签名栏 座右铭",
    "qq_set_qq_avatar": "账号头像 个人头像 个人图标 头像小图 更换头像",
    "qq_add_custom_face": "存表情 表情包 斗图 聊天贴纸",
    "qq_set_msg_emoji_like": "表情回应 消息表情 贴表情 表情反应 消息贴脸 笑脸",
    "qq_get_profile_like": "谁赞了我 收到的赞 访客 名片点赞记录 主页获赞",
    "qq_send_like": "给好友点赞 给资料卡点赞 赞名片 主页点赞 送赞 点个赞",
    "qq_get_qzone_feeds": "好友近况 朋友发的说说 空间动态",
    "qq_get_group_root_files": "群共享文件 群里上传的文档 群文件顶层",
    "qq_get_group_files_by_folder": "子目录 子文件夹 文件夹内容",
    "qq_get_group_file_url": "文件链接 下载地址",
    "qq_get_group_honor_info": "群荣誉 龙王 群头衔记录",
    "qq_get_group_signed_list": "群签到名单 群打卡记录 群签到情况",
    "qq_get_group_member_list": "群员名单 群成员列表 成员清单 群里有谁",
    "qq_get_group_list": "所在的群 群聊列表",
    "qq_get_friend_list": "通讯录 好友列表",
    "qq_get_friends_with_category": "好友分组 朋友分类 分组名单",
}
# Edges from the native reader contracts. They only affect suggestions, never dispatch.
# A precise lookup and unfiltered browsing must still reach every consumer directly.
_SOURCES = {
    "group_ref": "qq_get_group_list",
    "album_ref": "qq_get_qun_album_list",
    "batch_ref": "qq_get_group_album_media_list",
    "lloc_ref": "qq_get_group_album_media_list",
    "media_ref": "qq_get_group_album_media_list",
    "folder_ref": "qq_get_group_root_files",
    "file_ref": "qq_get_group_root_files",
    "face_ref": "qq_fetch_custom_face_detail",
}
_WORDS = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]+")
_REF = re.compile(r"qr_[0-9a-f]{40}")
_NUMBERS = re.compile(r"\d+")


@lru_cache(maxsize=1)
def _qq_groups() -> dict[str, str]:
    # Only the host's static vocabulary is cached. Never use a remote label as part of
    # the host's discovery instructions, or cache a user's authorized subset.
    from ling.capabilities.qq_catalog import onebot_rows

    return {
        row["tool_id"]: row["label"].split(".", 1)[0]
        for row in onebot_rows()
        if "." in row["label"] and row["model_callable"]
    }


def _group(tool: ToolDefinition) -> str:
    if tool.name.startswith(("qq_", "qqbot_")):
        return _qq_groups().get(tool.name, "QQ")
    for prefix, name in (("uc_", "设备"), ("mcp_", "MCP"), ("plugin_", "插件")):
        if tool.name.startswith(prefix):
            return name
    return "其他"


def _browse_order(
    tools: dict[str, ToolDefinition], groups: dict[str, str]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Interleave purposes before going deeper into near-identical numbered instances."""
    depth: Counter[tuple[str, str]] = Counter()
    rows = []
    for name in sorted(tools):
        group = groups[name]
        family = ""
        if group in {"插件", "MCP", "设备", "其他"}:
            # Remote prose is used only to break ties locally. Never copy it into the
            # trusted directory header. Object number variants remain individually reachable.
            family = _NUMBERS.sub("#", tools[name].description.casefold())
        key = (group, family)
        rows.append((depth[key], group, name))
        depth[key] += 1
    ordered = tuple(name for _, _, name in sorted(rows))
    return ordered, ordered[: len(depth)]


def _terms(text: str) -> set[str]:
    terms: set[str] = set()
    for word in _WORDS.findall(unicodedata.normalize("NFKC", text).casefold()):
        if word.isascii() or len(word) == 1:
            terms.add(word)
        else:
            terms.update(word[i : i + 2] for i in range(len(word) - 1))
    return terms


def object_fields(value: Any) -> set[str]:
    """Read field names from structured observations only. Do not index their prose or values."""
    result: set[str] = set()
    pending = [value]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(node)
        elif isinstance(node, dict):
            for key, item in node.items():
                if isinstance(item, (dict, list)):
                    pending.append(item)
                elif key.endswith("_ref") and isinstance(item, str) and _REF.fullmatch(item):
                    stem = re.sub(r"(?<!^)([A-Z])", r"_\1", key[:-4]).lower().removesuffix("_id")
                    result.add(stem + "_ref")
    return result


def _accepts_reference(reader: str, consumer: str, key: str) -> bool:
    # A field spelling is not an object type. QQ group files, media cache
    # entries and flash transfers all use file_ref for different locators.
    if not consumer.startswith("qq_"):
        return False
    if key in {"cursor_ref", "attach_info_ref"}:
        return reader == consumer
    if key in {"file_ref", "folder_ref"}:
        groups = _qq_groups()
        return groups.get(reader, reader) == groups.get(consumer, consumer)
    return True


@dataclass
class ListingView:
    """Short, typed choices for a single, rechecked native observation.

    The caller keeps the original immutable listing through this one decision.
    No ordinal is valid in a subsequent request or at the connector boundary.
    """

    reader: str
    data: dict[str, Any]
    refs: dict[str, dict[str, str]]

    @classmethod
    def from_page(cls, reader: str, page: dict[str, Any]) -> ListingView:
        refs: dict[str, dict[str, str]] = {}

        def choices(row: dict[str, str], ordinal: str) -> dict[str, str]:
            item = {}
            for key, value in row.items():
                if key.endswith("_ref") and _REF.fullmatch(value):
                    choice = f"{key.removesuffix('_ref')}_{ordinal}"
                    refs.setdefault(key, {})[choice] = value
                    item[key] = choice
                elif key == "name":
                    item[key] = value
            return item

        data = {
            "items": [choices(row, str(i)) for i, row in enumerate(page["items"], 1)],
            "partial": page.get("partial", False),
        }
        for key in ("parent", "continuation"):
            if key in page:
                data[key] = choices(page[key], key)
        if "next_start" in page:
            data["next_start"] = page["next_start"]
        return cls(reader, data, refs)

    def narrow(self, tool: ToolDefinition) -> ToolDefinition:
        if not tool.name.startswith("qq_"):
            return tool
        fields = dict(tool.parameters.get("properties", {}))
        for key in ("attach_info_ref", "cursor_ref"):
            # Only this reader can consume its own continuation. The first request
            # has no cursor, and the reaction reader's cursor is unrelated.
            if key not in fields or (self.reader == tool.name and key in self.refs):
                continue
            if tool.name in {
                "qq_get_qun_album_list",
                "qq_get_group_album_media_list",
            } and key not in tool.parameters.get("required", ()):
                del fields[key]
        for key in self.refs.keys() & fields.keys():
            if not _accepts_reference(self.reader, tool.name, key):
                continue
            if fields[key].get("type") == "string":
                fields[key] = {"type": "string", "enum": list(self.refs[key])}
        if fields == tool.parameters.get("properties", {}):
            return tool
        return replace(tool, parameters={**tool.parameters, "properties": fields})

    def resolve(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        return {
            k: self.refs.get(k, {}).get(v, v)
            if isinstance(v, str) and _accepts_reference(self.reader, name, k)
            else v
            for k, v in args.items()
        }

    def visible_data(self, offered: Sequence[ToolDefinition]) -> dict[str, Any]:
        """Keep the parent label. Show a parent handle only when this step can use it."""
        if not (parent := self.data.get("parent")):
            return self.data
        choices = {
            key: value
            for key, value in parent.items()
            if key == "name"
            or any(
                _accepts_reference(self.reader, tool.name, key)
                and value in tool.parameters.get("properties", {}).get(key, {}).get("enum", ())
                for tool in offered
            )
        }
        return {**self.data, "parent": choices}

    def next_fields(self) -> set[tuple[str, str]]:
        # Parent identity describes what was just read. Only a continuation makes
        # it a fresh prompt to read the same album/folder again.
        if self.data.get("continuation") or "next_start" in self.data:
            return {(self.reader, key) for key in self.refs}
        return {
            (self.reader, key) for item in self.data["items"] for key in item if key in self.refs
        }


def available_tokens(
    config: EffectiveConfig,
    profile: str,
    messages: Sequence[ChatMessageIn],
    pinned: Sequence[ToolDefinition],
    target: ModelTarget | None = None,
    *,
    parallel: bool | None = None,
) -> int:
    binding = target or config.resolve_profile(profile)
    provider = config.providers.get(binding.provider_id or "")
    if provider and binding.model_id:
        remaining = tool_headroom(provider, binding.model_id, messages)
        if remaining is not None:
            return min(PAGE_TOKENS, max(0, remaining - tool_tokens(pinned, parallel=parallel)))
    return PAGE_TOKENS


def fit_optional(
    config: EffectiveConfig,
    profile: str,
    messages: Sequence[ChatMessageIn],
    pinned: Sequence[ToolDefinition],
    view: tuple[ToolDefinition, ...],
    target: ModelTarget | None = None,
    *,
    parallel: bool | None = None,
) -> tuple[ToolDefinition, ...]:
    """Keep whole signatures. One large optional tool must not disable the conversation."""
    if not view:
        return view
    binding = target or config.resolve_profile(profile)
    provider = config.providers.get(binding.provider_id or "")
    if not provider or not binding.model_id:
        return view
    remaining = tool_headroom(provider, binding.model_id, messages)
    if remaining is None or tool_tokens((*pinned, *view), parallel=parallel) <= remaining:
        return view
    # Only exceptional pressure needs the full send-boundary check. Try the
    # selected action by itself before falling back to navigation or local choices.
    choices = tuple(t for t in view if t.name != DISCOVER)
    lookup = tuple(t for t in view if t.name == DISCOVER)
    for subset in (view, choices, lookup) if choices and lookup else (view,):
        request = ModelRequest(
            binding.model_id,
            list(messages),
            tools=(*pinned, *subset),
            tool_choice="auto",
            parallel_tool_calls=parallel,
        )
        try:
            limit_request(request, provider)
        except ContextWindowExceeded:
            continue
        return subset
    return ()


@dataclass(frozen=True)
class Page:
    matches: tuple[str, ...] = ()
    next_cursor: str = ""
    status: str = "ok"

    def result(self) -> dict[str, Any]:
        hint = {
            "no_match": "没有匹配这些词的工具。当前列出的其他用途仅供浏览。可换词查找或不传参数浏览完整目录。",
            "stale_cursor": "上次的目录位置已失效，可按当前用途重新查找。",
        }.get(self.status)
        return {
            "status": self.status,
            "matches": list(self.matches),
            **({"hint": hint} if hint else {}),
            **({"next_cursor": self.next_cursor} if self.next_cursor else {}),
            "executed": False,
        }


class Directory:
    """Index only the optional portion of one authorized menu. Keep no global search state."""

    def __init__(
        self,
        tools: Sequence[ToolDefinition],
        *,
        scope: str,
        budget: int = PAGE_TOKENS,
        max_entries: int | None = None,
        objects: Iterable[tuple[str, str]] = (),
    ):
        self.tools = {t.name: t for t in tools}
        if DISCOVER in self.tools or len(self.tools) != len(tools):
            raise ValueError("工具目录重名")
        self.budget = budget
        self.max_entries = max_entries
        groups = {t.name: _group(t) for t in tools}
        self.order, self.examples = _browse_order(self.tools, groups)
        self.position = {name: i for i, name in enumerate(self.order)}
        purposes = "、".join(sorted(set(groups.values())))
        self.lookup = ToolDefinition(
            DISCOVER,
            f"在当前 {len(tools)} 项中找工具，可探索{purposes}。只查本地工具说明，不能查对象或内容。"
            "已列出的工具可直接调用。查找结果在下一步按预算列出。名称不明可留空浏览不同用途。",
            QUERY_SCHEMA,
        )
        self.capacity = max(0, budget - tool_tokens((self.lookup,)))
        self.cost: dict[str, int] = {}
        self.terms: dict[str, set[str]] = {}
        self.inputs: dict[str, set[str]] = {}
        self.required: dict[str, set[str]] = {}
        # Search and the first projection share one snapshot of usable field
        # types. A receipt arriving during a batch can only affect the next step.
        self.objects = frozenset(objects)
        self.links: dict[str, set[str]] = {}
        frequencies: Counter[str] = Counter()
        digest = hashlib.sha256(scope.encode())
        for name in self.order:
            tool = self.tools[name]
            digest.update(
                json.dumps(
                    [
                        name,
                        groups[name],
                        _ALIASES.get(name),
                        tool.description,
                        tool.parameters,
                        tool.strict,
                    ],
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            )
            self.cost[name] = definition_tokens(tool)
            fields = tool.parameters.get("properties")
            self.inputs[name] = set(fields) if isinstance(fields, dict) else set()
            if self.objects and name.startswith("qq_"):
                compatible = {
                    key
                    for reader, key in self.objects
                    if key in self.inputs[name] and _accepts_reference(reader, name, key)
                }
                if compatible:
                    self.links[name] = compatible
                    digest.update(json.dumps(sorted(compatible)).encode())
            required = tool.parameters.get("required")
            self.required[name] = (
                {item for item in required if isinstance(item, str)}
                if isinstance(required, list)
                else set()
            )
            self.terms[name] = _terms(
                " ".join(
                    (
                        name,
                        groups[name],
                        tool.description.partition("。")[0]
                        if name.startswith("qq_")
                        else tool.description,
                        _ALIASES.get(name, ""),
                        *sorted(self.inputs[name]),
                    )
                )
            )
            frequencies.update(self.terms[name])
        self.revision = digest.hexdigest()
        self.weights = {
            word: math.log1p((len(tools) - count + 0.5) / (count + 0.5))
            for word, count in frequencies.items()
        }

    def _rank(self, query: str, *, suggest: bool = False) -> list[str]:
        if not query:
            return list(self.order)
        if query in self.tools:
            return [query]
        terms = _terms(query)
        scores: dict[str, float] = {}
        for name, words in self.terms.items():
            if matches := terms & words:
                scores[name] = math.fsum(self.weights[t] for t in matches)
            if query in self.tools[name].description or query in name:
                scores[name] = scores.get(name, 0) + math.log1p(len(self.tools))
        if suggest and scores:
            # Do not fill spare space with weaker incidental matches (e.g. 打开,
            # 列表). Preserve ties and explicit names. Search still spans every hit.
            coverage = {name: len(terms & self.terms[name]) for name in scores}
            best = max(coverage.values())
            scores = {
                n: score
                for n, score in scores.items()
                if coverage[n] == best or n in query or query in self.inputs[n]
            }
        return sorted(scores, key=lambda name: (-scores[name], self.position[name]))

    def _source(self, name: str, refs: set[str]) -> str:
        if not name.startswith("qq_"):
            return name
        required = self.required[name]
        for field, producer in _SOURCES.items():
            if field in {"file_ref", "folder_ref"} and _group(self.tools[name]) != "群文件":
                continue
            if (
                field in required
                and field not in refs
                and producer in self.tools
                and producer != name
            ):
                return producer
        return name

    def _cursor(self, query: str, offset: int) -> str:
        tag = hashlib.sha256(f"{self.revision}:{offset}:{query}".encode()).hexdigest()[:24]
        return f"{offset}.{tag}"

    def restore(self, saved: Any) -> Page | None:
        """Saved selections are hints, revalidated against this scope and these exact signatures."""
        if not saved:
            return None
        if isinstance(saved, dict) and saved.get("revision") == self.revision:
            matches = saved.get("matches")
            cursor = saved.get("next_cursor", "")
            status = saved.get("status")
            if (
                isinstance(matches, list)
                and all(isinstance(k, str) and k in self.tools for k in matches)
                and isinstance(cursor, str)
                and (not cursor or re.fullmatch(r"[0-9]{1,12}\.[0-9a-f]{24}", cursor))
                and status in ("ok", "no_match", "stale_cursor")
            ):
                return Page(tuple(matches), cursor, status)
        return Page(status="stale_cursor")

    def checkpoint(self, args: dict[str, Any], previous: Any, box: SecretBox) -> dict[str, Any]:
        """Allow a cold activity or work step to follow a cursor without seeing the previous query."""
        cursor = args.get("cursor", "")
        query = args.get("query", "").strip()
        last = self.restore(previous)
        if (
            cursor
            and not query
            and last
            and last.next_cursor == cursor
            and previous.get("sealed_query")
        ):
            try:
                query = box.decrypt(previous["sealed_query"])
            except (InvalidTag, ValueError, TypeError):
                return {"revision": self.revision, **Page(status="stale_cursor").result()}
        page = self.search(query, cursor)
        if (
            page == last
            and isinstance(previous, dict)
            and previous.get("revision") == self.revision
        ):
            return previous
        saved = {"revision": self.revision, **page.result()}
        if page.next_cursor and query:
            saved["sealed_query"] = box.encrypt(query)
        return saved

    def search(self, query: str = "", cursor: str = "") -> Page:
        query = query.strip()
        start = 0
        if cursor:
            prefix = cursor.partition(".")[0]
            if not (
                prefix.isascii()
                and prefix.isdigit()
                and len(prefix) <= 12
                and cursor == self._cursor(query, int(prefix))
            ):
                return Page(status="stale_cursor")
            start = int(prefix)
        names = self._rank(query)
        if start >= len(names):
            return Page(status="stale_cursor" if cursor else "no_match")
        stop_at = len(names)
        if query and query not in self.tools:
            # Keep both directions reachable. For a mixed match, show how to get
            # the object first, or what can use it if the reader already returned it.
            matched = set(self._rank(query, suggest=True))
            later = set()
            for name in matched:
                source = self._source(name, set())
                if source != name and source in matched:
                    ready = self._source(name, self.links.get(name, set())) == name
                    later.add(source if ready else name)
            leading = matched - later
            if leading:
                names = [n for n in names if n in leading] + [n for n in names if n not in leading]
                if not start:
                    stop_at = len(leading)
        chosen: list[str] = []
        tokens = chars = 0
        for name in names[start:stop_at]:
            if self.max_entries is not None and len(chosen) >= self.max_entries:
                break
            # Leave space for the response envelope and cursor. A page is always whole.
            tokens += self.cost[name]
            chars += len(name) + 3
            if chosen and (tokens > self.capacity or chars > PAGE_TOKENS - 160):
                break
            chosen.append(name)
        stop = start + len(chosen)
        return Page(tuple(chosen), self._cursor(query, stop) if stop < len(names) else "")

    def _reading_hints(self, goal: str, readers: frozenset[str]) -> tuple[str, ...]:
        """A shared character can suggest a reading, not establish a search hit.

        茶馆 and 茶铺 share no bigram. Only use a character distinguishing
        one currently visible read-only purpose. Never index the result text.
        """
        query = {ch for ch in goal if "\u3400" <= ch <= "\u9fff"}
        if not query or not readers:
            return ()
        owner: dict[str, str | None] = {}
        for name in self.order:
            if name in readers:
                for ch in query.intersection(self.tools[name].description.partition("。")[0]):
                    owner[ch] = None if ch in owner else name
        counts = Counter(n for n in owner.values() if n is not None)
        return tuple(sorted(counts, key=lambda n: (-counts[n], self.position[n])))

    def project(
        self,
        goal: str,
        *,
        selected: Iterable[str] = (),
        within: str = "",
        readers: frozenset[str] = frozenset(),
        allow_search: bool = True,
        browse_on_miss: bool = False,
    ) -> tuple[ToolDefinition, ...]:
        """An explicit page, object actions and the current goal compete only for display space."""
        links = self.links
        ranking = self._rank(goal.strip(), suggest=True) if goal.strip() else []
        relevance = set(ranking)
        # Once inside a child (album, folder), keep navigation and relevant
        # object actions. Replaying the initial goal alone would restart at the
        # root. A deliberate lookup can still expose any other action.
        if within:
            links = {n: keys for n, keys in links.items() if n == within or n in relevance}
            ranking = []
        linked = list(links)
        linked.sort(
            key=lambda name: (
                name not in relevance,
                bool(self.required[name] - links[name]),
                -len(links[name]),
            )
        )
        suggestions = (
            name
            if name in goal or goal.strip() in self.inputs[name]
            else self._source(name, links.get(name, set()))
            for name in (*linked, *ranking)
        )
        queue = dict.fromkeys((*selected, *suggestions))
        # A miss stays a miss. Neither browsing examples nor weak language
        # cues may displace an actual match, a page or a current object.
        extras = self.examples if browse_on_miss else ()
        if not (extras or queue or self.objects or within) and allow_search and readers:
            extras = self._reading_hints(goal, readers)
        remaining = self.capacity if allow_search else self.budget
        shown: set[str] = set()
        for name in (*queue, *extras):
            if self.max_entries is not None and len(shown) >= self.max_entries:
                break
            if name not in self.tools or name in shown:
                continue
            if self.cost[name] <= remaining or (not shown and name in queue):
                shown.add(name)
                remaining -= self.cost[name]
        # Keep the order of surviving definitions stable between otherwise different requests.
        return (
            *(self.tools[name] for name in self.order if name in shown),
            *((self.lookup,) if allow_search else ()),
        )


def directory(
    tools: Sequence[ToolDefinition],
    *,
    scope: str,
    budget: int = PAGE_TOKENS,
    objects: Iterable[tuple[str, str]] = (),
) -> Directory | None:
    """Leave small menus alone. A lookup that costs more than the whole menu saves nothing."""
    if len(tools) < 2 or tool_tokens(tools) <= budget:
        return None
    index = Directory(tools, scope=scope, budget=budget, objects=objects)
    if tool_tokens(tools) <= tool_tokens((index.lookup,)):
        return None
    return index


class ChatNavigation:
    """Transient choices for one turn. Never reuse an old query or an old scope in another turn."""

    def __init__(self, scope: str, goal: str, *, readers: frozenset[str] = frozenset()) -> None:
        self.scope = scope
        self.goal = goal
        self.readers = readers
        self.index: Directory | None = None
        self._next: Directory | None = None
        self.selected: tuple[str, ...] = ()
        self.objects: set[tuple[str, str]] = set()
        self._pages: list[str] = []
        self._looked_up = False
        self._miss = False
        self._used: list[str] = []
        self._queries: dict[str, str] = {}

    def project(
        self,
        tools: Sequence[ToolDefinition],
        *,
        budget: int,
        allow_search: bool,
        next_scope: frozenset[str] | None = None,
    ) -> tuple[ToolDefinition, ...]:
        # The caller has rechecked the live grants. Reuse only the local term weights
        # and prices of an identical menu within this turn. The exposed page can change.
        if (
            self.index is None
            or self.index.budget != budget
            or self.index.objects != self.objects
            or tuple(self.index.tools.values()) != tuple(tools)
        ):
            self.index = directory(tools, scope=self.scope, budget=budget, objects=self.objects)
        self._next = self.index if allow_search else None
        if not self.index:
            return tuple(tools)
        if allow_search and next_scope is not None and not self.index.tools.keys() <= next_scope:
            # At the end of the ordinary batch budget only viewport/channel actions
            # may have another step. Do not promise a plugin on a step it cannot reach.
            self._next = directory(
                [t for t in tools if t.name in next_scope],
                scope=self.scope,
                budget=budget,
                objects=self.objects,
            )
        if self._looked_up:
            self.selected = tuple(dict.fromkeys(self._pages))
        elif self._used:
            # A result can make previously invisible follow-ups more useful than the search page.
            self.selected = tuple(dict.fromkeys(self._used))
        browse_on_miss = self._miss and not self._pages
        self._miss = False
        self._used.clear()
        self._pages.clear()
        self._looked_up = False
        projected = self.index.project(
            self.goal,
            selected=self.selected,
            readers=self.readers,
            allow_search=self._next is not None,
            browse_on_miss=browse_on_miss,
        )
        if self._next and self._next is not self.index:
            return tuple(self._next.lookup if t.name == DISCOVER else t for t in projected)
        return projected

    async def lookup(self, args: dict[str, Any]) -> str:
        if self._next is None:
            raise ValueError("当前没有可浏览的工具目录")
        cursor = args.get("cursor", "")
        query = args.get("query", "").strip() or self._queries.get(cursor, "")
        page = self._next.search(query, cursor)
        if query and page.next_cursor:
            self._queries[page.next_cursor] = query
        self._looked_up = True
        self._miss |= page.status == "no_match"
        self._pages.extend(page.matches)
        return json.dumps(page.result(), ensure_ascii=False, separators=(",", ":"))

    def observe(self, name: str, output: str) -> None:
        if self.index is None or name not in self.index.tools:
            return
        self._used.append(name)
        if not name.startswith("qq_"):
            return
        try:
            receipt = json.loads(output)
        except (ValueError, RecursionError):
            return
        if (
            isinstance(receipt, dict)
            and receipt.get("status") == "observed"
            and receipt.get("evidence_type") == "bound_native_observation"
        ):
            self.objects.update((name, field) for field in object_fields(receipt.get("data")))


def _host_failure(name: str, content: str) -> str | None:
    """Retain only the host's refusal or write count, without plugin output or exception text."""
    if not name.startswith(("mcp_", "plugin_")):
        return None
    try:
        envelope = json.loads(content)
        if not isinstance(envelope, dict) or envelope.get("tool_id") != name:
            return None
        state = envelope.get("outcome")
        if state not in ("denied", "failed", "rejected", "timeout"):
            return None
        if "data" not in envelope and envelope.get("error"):
            # Handler exceptions can contain remote text. Keep only the local outcome.
            envelope["error"] = {"code": state, "message": "工具权限已变化，原错误详情不可用。"}
            return json.dumps(envelope, ensure_ascii=False)
        receipt = json.loads(envelope["data"])
        if not isinstance(receipt, dict) or receipt.get("status") != state or envelope.get("error"):
            return None
        if receipt == {"status": state, "data": ""}:
            return content
        host = receipt.get("host_state")
        if (
            name.startswith("plugin_")
            and isinstance(host, dict)
            and type(host.get("writes")) is int
            and host["writes"] >= 0
            and receipt == {"status": state, "data": "", "host_state": {"writes": host["writes"]}}
        ):
            return content
    except (KeyError, TypeError, ValueError, RecursionError):
        pass
    return None


def without_paging(message: ChatMessageIn) -> ChatMessageIn:
    """Keep catalogue facts but retire navigation hints on steps without a lookup."""
    if message.role != "tool":
        return message
    try:
        receipt = json.loads(message.content)
        if (
            not isinstance(receipt, dict)
            or receipt.get("tool_id") != DISCOVER
            or receipt.get("outcome") != "catalogue"
        ):
            return message
        page = json.loads(receipt["data"])
    except (KeyError, ValueError, TypeError, RecursionError):
        return message
    if not isinstance(page, dict) or not ("next_cursor" in page or "hint" in page):
        return message
    # Losing the ability to turn the page does not make the page exhaustive.
    if page.pop("next_cursor", None):
        page["partial"] = True
        detail = "当时此页之后还有匹配项。"
    else:
        detail = "仅查看过目录，"
    page.pop("hint", None)
    receipt["data"] = json.dumps(page, ensure_ascii=False, separators=(",", ":"))
    receipt["detail"] = detail + "未执行列出的操作。本步无法续查目录。"
    return replace(message, content=json.dumps(receipt, ensure_ascii=False))


def omit_stale_batches(messages: list[ChatMessageIn], withdrawn: set[str]) -> bool:
    """An opaque provider replay can span an entire batch. Never edit only half of it."""
    positions = {m.provider_call_id: i for i, m in enumerate(messages) if m.role == "tool"}
    changed = False
    for i, message in enumerate(messages):
        for call in message.tool_calls or ():
            if call.name == DISCOVER:
                # A refresh of one unrelated plugin need not erase a useful observation
                # (or encourage repeating an action). Drop unreadable pages conservatively.
                try:
                    envelope = json.loads(messages[positions[call.provider_call_id]].content)
                    matches = json.loads(envelope["data"])["matches"]
                    if (
                        isinstance(matches, list)
                        and withdrawn.isdisjoint(matches)
                        and call.parsed_arguments().get("query") not in withdrawn
                    ):
                        continue
                except (KeyError, TypeError, ValueError, RecursionError):
                    pass
            elif call.name not in withdrawn:
                continue
            elif (pos := positions.get(call.provider_call_id)) is not None:
                safe = _host_failure(call.name, messages[pos].content)
                if safe is not None:
                    if safe != messages[pos].content:
                        messages[pos] = replace(messages[pos], content=safe)
                        changed = True
                    continue
            # All subsequent calls (and any tool-provided media) may depend on the removed observation.
            del messages[i:]
            return True
    return changed
