"""Short-lived indexes of witnessed group objects for a subsequent activity decision.

Only the native reader can issue these indexes. The underlying object locators keep
their own expiry, source and target. A checkpoint contains only the receipt.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities.action_settlement import KIND
from ling.capabilities.qq_observation import clean
from ling.capabilities.qq_state import BoundScope, ScopeError, get_ref, remember, verify_refs
from ling.capabilities.tools import ToolSpec
from ling.infra.models import Operation
from ling.infra.security import SecretBox

LISTINGS = {
    "qq_get_qun_album_list": {"album", "attach_info", "cursor"},
    "qq_get_group_album_media_list": {"album", "batch", "lloc", "media", "attach_info", "cursor"},
    "qq_get_group_root_files": {"file", "folder", "bus"},
    "qq_get_group_files_by_folder": {"file", "folder", "bus"},
    "qq_get_group_file_url": {"file", "link"},
}
DESCRIPTIONS = {
    "qq_get_qun_album_list": "已列出当前群的相册。",
    "qq_get_group_album_media_list": "已列出所选群相册的媒体。",
    "qq_get_group_root_files": "已读取群文件根目录。",
    "qq_get_group_files_by_folder": "已读取所选群文件夹的内容。",
    "qq_get_group_file_url": "已取得所选群文件的下载链接，未读取文件内容。",
}
PARENTS = {
    "qq_get_group_album_media_list": "album_ref",
    "qq_get_group_files_by_folder": "folder_ref",
    "qq_get_group_file_url": "file_ref",
}
_KINDS = {
    "album": {"album", "sl_album"},
    "file": {"file", "sl_group_file"},
    "folder": {"folder", "sl_group_folder"},
    "bus": {"bus"},
    "link": {"url"},
    "batch": {"batch"},
    "lloc": {"media"},
    "media": {"sl_media"},
    "cursor": {"sl_album_cursor"},
    "attach_info": {"cursor"},
}
_FIELDS = {
    **{key: key for key in _KINDS},
    "album_id": "album",
    "albumId": "album",
    "file_id": "file",
    "fileId": "file",
    "folder_id": "folder",
    "folderId": "folder",
    "batch_id": "batch",
    "batchId": "batch",
    "lloc": "lloc",
    "attach_info": "attach_info",
    "busid": "bus",
}
_LABELS = ("album_name", "folder_name", "file_name", "fileName", "name", "title")
_LISTS = (
    "albums",
    "album_list",
    "albumList",
    "media",
    "media_list",
    "mediaList",
    "files",
    "folders",
    "list",
    "items",
)
_KIND = "activity_listing"

# A visit started outside a conversation is limited to these native lists.
# In particular, asking for a download URL is a separate platform action.
VISIT_ROOTS = {
    "qq_get_qun_album_list": "相册",
    "qq_get_group_root_files": "群文件",
}
VISIT_CHILDREN = {
    "qq_get_qun_album_list": "qq_get_group_album_media_list",
    "qq_get_group_root_files": "qq_get_group_files_by_folder",
}


def visit_readers(grants: list[str]) -> frozenset[str]:
    return frozenset(
        name
        for root, child in VISIT_CHILDREN.items()
        if root in grants
        for name in (root, child)
        if name in grants
    )


def model_spec(spec: ToolSpec, *, in_group: bool, activity: bool) -> ToolSpec:
    """Expose only choices that the current OneBot destination actually permits."""
    schema = spec.input_schema
    fields = schema.get("properties", {})
    required = list(schema.get("required", []))
    # A bound group cannot be redirected. Do not invite a model to invent
    # another selector. Keep the original schema and submitted arguments intact.
    if in_group and "group_ref" in fields and "group_ref" not in required:
        fields = {k: v for k, v in fields.items() if k != "group_ref"}
        schema = {**schema, "properties": fields}
        spec = replace(spec, input_schema=schema)
    if spec.tool_id not in LISTINGS:
        return spec

    if in_group:
        location = "只看当前群。"
    else:
        if "group_ref" in fields and "group_ref" not in required:
            required.append("group_ref")
        location = "用已取得的 group_ref 选择群。"
    description = spec.description + location
    if spec.tool_id == "qq_get_group_file_url":
        description = (
            "群文件.另向平台请求单个文件的下载链接。file_ref 填清单中的文件引用。" + location
        )
    elif parent := PARENTS.get(spec.tool_id):
        if parent in fields and parent not in required:
            # NapCat accepts folder and folder_id. Both use the same witnessed folder_ref.
            required.append(parent)
        label = "相册" if parent == "album_ref" else "文件夹"
        description += f"{parent} 填列表中所选{label}的引用。"
    elif in_group and not required and spec.tool_id == "qq_get_qun_album_list":
        description += "列出本群有哪些相册，首页参数为 {}。"
    if "attach_info_ref" in fields and not activity:
        description += "仅翻页才填 attach_info_ref。"
    if activity and in_group and "file_count" in required and "file_count" in fields:
        fields = {
            **fields,
            "file_count": {
                "description": "这次希望列出的条数，首页也要填。",
                **fields["file_count"],
            },
        }
    return replace(
        spec,
        description=description,
        input_schema={**schema, "properties": fields, "required": required},
    )


def progress(reader: str, page: dict[str, Any]) -> str:
    """A parent label is only copied from the preceding, bound listing."""
    if page.get("parent", {}).get("name"):
        if reader == "qq_get_group_album_media_list":
            return "已从本群的相册列表选中相册，并已取得它的媒体列表。"
        if reader == "qq_get_group_files_by_folder":
            return f"已选中群文件夹，并已读到里面的清单。本页显示 {len(page['items'])} 项。"
    return DESCRIPTIONS[reader]


def _items(data: Any, allowed: set[str]):
    if isinstance(data, list):
        for child in data:
            yield from _items(child, allowed)
    if not isinstance(data, dict):
        return
    refs = {
        field + "_ref": value
        for key, value in data.items()
        if key.endswith("_ref")
        and (field := _FIELDS.get(key[:-4])) in allowed
        and isinstance(value, str)
        and re.fullmatch("qr_[a-f0-9]{40}", value)
    }
    if refs:
        label = next((clean(data[k]) for k in _LABELS if isinstance(data.get(k), str)), "")
        yield {**refs, **({"name": label} if label else {})}
    for child in data.values():
        if isinstance(child, (list, dict)):
            yield from _items(child, allowed)


async def capture(
    db: AsyncSession,
    scope: BoundScope,
    box: SecretBox,
    operation_id: str,
    capability: str,
    observed: Any,
    version: str | None,
    args: dict,
) -> str | None:
    if not scope.group or capability not in LISTINGS:
        return None
    op = await db.get(Operation, operation_id)
    if (
        not op
        or op.kind != KIND
        or op.state != "dispatching"
        or op.actor_id != scope.actor
        or op.subject_id != scope.subject
        or op.payload.get("target") != scope.window_id
        or op.payload.get("tool") != capability
        or not str(op.payload.get("origin")).startswith("activity:")
    ):
        return None
    page: dict[str, Any] = {
        "operation": operation_id,
        "tool": capability,
        "version": version,
        "items": [],
    }
    if field := PARENTS.get(capability):
        parent = args.get(field)
        if isinstance(parent, str) and re.fullmatch("qr_[a-f0-9]{40}", parent):
            page["parent"] = {field: parent}
            if source := op.payload.get("input_page"):
                try:
                    previous, _ = await get_ref(
                        db, scope, box, source, {_KIND}, target=scope.target
                    )
                except ScopeError:
                    previous = None
                if isinstance(previous, dict) and previous.get("version") == version:
                    for entry in [*previous["items"], previous.get("parent", {})]:
                        if entry.get(field) == parent and entry.get("name"):
                            page["parent"]["name"] = entry["name"]
                            break
    if isinstance(observed, dict):
        if observed.get("incomplete") or observed.get("has_more"):
            page["partial"] = True
        if type(observed.get("next_start")) is int and observed["next_start"] >= 0:
            page.update(next_start=observed["next_start"], partial=True)
    # A link response must actually contain a native URL locator. The parent
    # file is supplied by the action's input, never by unrelated response IDs.
    link_result = capability == "qq_get_group_file_url"
    for item in _items(observed, {"link"} if link_result else LISTINGS[capability]):
        if set(item) <= {"cursor_ref", "attach_info_ref"}:
            page.update(continuation=item, partial=True)
            continue
        page["items"].append(item)
        # Keep the existing chat reader's result bound and the locator store's byte bound.
        packed = json.dumps(page, ensure_ascii=False, separators=(",", ":"))
        if len(packed) > 3500 or len(packed.encode()) > 8192:
            page["items"].pop()
            page["partial"] = True
            break
    empty = observed == [] or (
        isinstance(observed, dict)
        and any(observed.get(k) == [] for k in _LISTS)
        and not any(observed.get(k) for k in _LISTS)
    )
    if link_result and not page["items"]:
        return None
    if not page["items"] and not empty and "continuation" not in page:
        return None
    # An empty continuation is not an empty catalogue. Preserve that distinction
    # with the encrypted page, without retaining any request parameters.
    if (
        empty
        and not page["items"]
        and capability in VISIT_ROOTS
        and set(args) <= {"file_count"}
        and not page.get("partial")
    ):
        page["empty_root"] = True
    return await remember(db, scope, box, kind=_KIND, value=page)


async def reread(
    db: AsyncSession,
    scope: BoundScope,
    box: SecretBox,
    receipt: dict,
    version: str | None,
) -> dict | None:
    """Resolve the original immutable page or none. Never shift an index after an item disappears."""
    if not scope.group or receipt.get("tool") not in LISTINGS:
        return None
    try:
        page, _ = await get_ref(
            db, scope, box, receipt.get("evidence_ref", ""), {_KIND}, target=scope.target
        )
        if (
            not isinstance(page, dict)
            or page.get("operation") != receipt.get("operation_id")
            or page.get("tool") != receipt["tool"]
            or page.get("version") != version
            or not isinstance(page.get("items"), list)
        ):
            return None
        refs = []
        for item in [*page["items"], page.get("parent", {}), page.get("continuation", {})]:
            if not isinstance(item, dict):
                return None
            for key, ref in item.items():
                if key == "name":
                    continue
                field = key.removesuffix("_ref")
                if not key.endswith("_ref") or field not in LISTINGS[receipt["tool"]]:
                    return None
                refs.append((ref, _KINDS[field]))
        await verify_refs(db, scope, box, refs, target=scope.target)
    except ScopeError:
        return None
    return {
        "items": page["items"],
        "partial": page.get("partial", False),
        **{k: page[k] for k in ("parent", "continuation", "next_start", "empty_root") if k in page},
    }
