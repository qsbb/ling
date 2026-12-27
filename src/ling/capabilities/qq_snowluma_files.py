"""SnowLuma directory snapshots. A filename alone never selects a file."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

from connectors.onebot.business import invoke

from ling.capabilities.qq_observation import cdn_url, clean
from ling.capabilities.qq_params import GROUP_REF, REF, TEXT, obj
from ling.capabilities.qq_state import BoundScope, ScopeError, get_ref, keybox, remember

_GROUP = {"group_id": "string"}
_FILE = _GROUP | {"file_id": "string"}
_FOLDER = _GROUP | {"folder_id": "string"}
_UPLOAD = {"file": "string", "name": "string"}
EXCLUSIVE = {
    "rename_group_file_folder": ("W", "群文件.重命名文件夹", "核对原文件夹及新名称"),
}
CONTRACTS: dict[str, tuple[dict[str, Any], str]] = {
    "get_group_root_files": (_GROUP, "files"),
    "get_group_files_by_folder": (_FOLDER, "files"),
    "get_group_file_url": (_FILE | {"busid?": "integer"}, "file_url"),
    "upload_group_file": (_GROUP | _UPLOAD | {"folder_id": "string"}, "uploaded"),
    "upload_private_file": ({"user_id": "string"} | _UPLOAD, "uploaded"),
    "delete_group_file": (_FILE, "null"),
    "trans_group_file": (_FILE, "ok"),
    "rename_group_file": (
        _FILE | {"current_parent_directory": "string", "new_name": "string"},
        "ok",
    ),
    "move_group_file": (
        _FILE | {"parent_directory": "string", "target_directory": "string"},
        "null",
    ),
    "create_group_file_folder": (_GROUP | {"name": "string", "parent_id": "string"}, "created"),
    "rename_group_file_folder": (_FOLDER | {"new_folder_name": "string"}, "null"),
    "delete_group_folder": (_FOLDER, "null"),
}
LISTS = {"get_group_root_files", "get_group_files_by_folder"}
READS = LISTS | {"get_group_file_url"}
UPLOADS = {"upload_group_file", "upload_private_file"}
_NAME = {**TEXT, "maxLength": 255, "description": "文件或目录名称，不含路径"}
_PAGE = {
    "start": {"type": "integer", "minimum": 0},
    "count": {"type": "integer", "minimum": 1, "maximum": 50},
}


def schema(action: str) -> dict[str, Any]:
    props = {"group_ref": GROUP_REF}
    required: list[str] = []
    if action in LISTS:
        props.update(_PAGE)
    if action in UPLOADS:
        props.update(resource_ref=REF, name=_NAME)
        required.extend(("resource_ref", "name"))
        if action == "upload_private_file":
            props.pop("group_ref")
            props["person_ref"] = REF
    native = CONTRACTS[action][0]
    if "file_id" in native:
        props["file_ref"] = REF
        required.append("file_ref")
    if "folder_id" in native and action != "upload_group_file":
        props["folder_ref"] = REF
        required.append("folder_ref")
    if action in {"move_group_file", "create_group_file_folder", "upload_group_file"}:
        props["destination_folder_ref"] = {**REF, "description": "目标文件夹，省略表示群根目录"}
    if action in {"rename_group_file", "rename_group_file_folder", "create_group_file_folder"}:
        k = "name" if action == "create_group_file_folder" else "new_name"
        props[k] = _NAME
        required.append(k)
    return obj(props, required)


def valid_id(v: Any) -> bool:
    return (
        isinstance(v, str)
        and 0 < len(v) <= 512
        and v.isprintable()
        and v.strip() not in {"", "/", ".", ".."}
    )


def valid_result(shape: str, p: dict, data: Any) -> bool:
    if shape == "null":
        return data is None
    if not isinstance(data, dict):
        return False
    if shape == "files":
        for kind in ("file", "folder"):
            rows = data.get(kind + "s")
            if not isinstance(rows, list):
                return False
            ids = set()
            for row in rows:
                if (
                    not isinstance(row, dict)
                    or str(row.get("group_id")) != p["group_id"]
                    or not valid_id(row.get(kind + "_id"))
                    or row[kind + "_id"] in ids
                    or not isinstance(row.get(kind + "_name"), str)
                    or len(row[kind + "_name"]) > 512
                ):
                    return False
                ids.add(row[kind + "_id"])
        return True
    if shape == "file_url":
        url = data.get("url")
        if not isinstance(url, str) or not cdn_url(url):
            return False
        parts = urlsplit(url)
        return (
            bool(re.fullmatch(r"/ftn_handler/[a-fA-F0-9]+/", parts.path))
            and parts.query == "fname=" + p["file_id"]
            and not parts.fragment
        )
    if shape == "uploaded":
        return valid_id(data.get("file_id"))
    if shape == "created":
        status = data.get("result")
        item = data.get("groupItem")
        folder = item.get("folderInfo") if isinstance(item, dict) else None
        return (
            isinstance(status, dict)
            and type(status.get("retCode")) is int
            and status["retCode"] == 0
            and isinstance(folder, dict)
            and valid_id(folder.get("folderId"))
            and folder.get("folderName") == p["name"]
        )
    return shape == "ok" and data.get("ok") is True


def _snapshot(row: dict, kind: str, parent: str) -> dict:
    entry = {"id": row[kind + "_id"], "parent": parent, "name": row[kind + "_name"]}
    for k in (
        "busid",
        "file_size",
        "upload_time",
        "modify_time",
        "create_time",
        "total_file_count",
        "last_upload_time",
    ):
        if type(row.get(k)) is int:
            entry[k] = row[k]
    return entry


async def observe(
    db: Any, s: BoundScope, box: Any, action: str, args: dict, p: dict, data: dict
) -> dict:
    if action == "get_group_file_url":
        # Once the requester has selected this group and specific file, its
        # resource is usable only in the same originating conversation.
        item, _ = await get_ref(
            db, s, box, args["file_ref"], {"sl_group_file"}, target=p["group_id"]
        )
        return {
            "resource_ref": await remember(
                db,
                s,
                box,
                kind="sl_asset",
                value={
                    "url": data["url"],
                    "label": f"群 {p['group_id']} · 文件 · {clean(item['name'])}",
                },
            )
        }
    start = args.get("start", 0)
    end = start + args.get("count", 25)
    out: dict[str, Any] = {"folders": [], "files": []}
    offset = 0
    for kind in ("folder", "file"):
        entries = data[kind + "s"]
        for row in entries[max(0, start - offset) : max(0, end - offset)]:
            item = _snapshot(row, kind, p.get("folder_id", "/"))
            display = {k: v for k, v in item.items() if k not in {"id", "name", "parent", "busid"}}
            display[kind + "_name"] = clean(item["name"])
            display[kind + "_ref"] = await remember(
                db, s, box, kind="sl_group_" + kind, value=item, target=p["group_id"]
            )
            out[kind + "s"].append(display)
        offset += len(entries)
    if offset > end:
        out["next_start"] = end
    return out


async def _listing(c: Any, group: str, parent: str) -> Any:
    action = "get_group_root_files" if parent == "/" else "get_group_files_by_folder"
    data = await invoke(
        c, action, {"group_id": int(group), **({"folder_id": parent} if parent != "/" else {})}
    )
    return data if valid_result("files", {"group_id": group}, data) else None


async def parameters(
    db: Any, c: Any, s: BoundScope, action: str, args: dict
) -> tuple[dict[str, Any], str, str | None]:
    from ling.capabilities.qq_objects import selected_group, source_value, validate_resource_label

    box = keybox(c)
    for field in ("name", "new_name"):
        if field in args:
            validate_resource_label(args[field])
    if action == "upload_private_file":
        if s.group:
            raise ScopeError("private_file_target")
        user = s.target
        if "person_ref" in args:
            user, _ = await get_ref(db, s, box, args["person_ref"], {"person"})
        target = str(user)
        p: dict[str, Any] = {"user_id": target}
    else:
        target = await selected_group(db, s, box, args)
        p = {"group_id": target}

    async def resolve(ref: str, kind: str) -> dict:
        item, _ = await get_ref(db, s, box, ref, {"sl_group_" + kind}, target=target)
        if action not in READS:
            listing = await _listing(c, target, item["parent"])
            if listing is None or not any(
                _snapshot(row, kind, item["parent"]) == item for row in listing[kind + "s"]
            ):
                raise ScopeError("group_file_changed")
        return item

    destination = "/"
    if ref := args.get("destination_folder_ref"):
        destination = (await resolve(ref, "folder"))["id"]
    if action in UPLOADS:
        p["file"] = await source_value(db, s, box, args["resource_ref"], "resource", s.target)
        p["name"] = args["name"]
        if action == "upload_group_file":
            p["folder_id"] = destination
    if "file_ref" in args:
        file = await resolve(args["file_ref"], "file")
        p["file_id"] = file["id"]
        if action == "get_group_file_url" and "busid" in file:
            p["busid"] = file["busid"]
        if action == "move_group_file":
            if destination == file["parent"]:
                raise ScopeError("same_file_directory")
            p.update(parent_directory=file["parent"], target_directory=destination)
        elif action == "rename_group_file":
            p.update(current_parent_directory=file["parent"], new_name=args["new_name"])
    if "folder_ref" in args:
        folder = await resolve(args["folder_ref"], "folder")
        p["folder_id"] = folder["id"]
        if action == "rename_group_file_folder":
            p["new_folder_name"] = args["new_name"]
    if action == "create_group_file_folder":
        p.update(parent_id=destination, name=args["name"])
    return p, target, None


async def readback(c: Any, action: str, p: dict, data: Any) -> bool:
    if action == "create_group_file_folder":
        folder = data["groupItem"]["folderInfo"]
        kind, identity, name, parent = "folder", folder["folderId"], p["name"], p["parent_id"]
    elif action == "upload_group_file":
        kind, identity, name, parent = "file", data["file_id"], p["name"], p["folder_id"]
    elif action in {"move_group_file", "rename_group_file"}:
        kind, identity, name = "file", p["file_id"], p.get("new_name")
        parent = p.get("target_directory") or p["current_parent_directory"]
    else:
        # No complete global directory index. Absence alone cannot prove deletion.
        return False
    listing = await _listing(c, p["group_id"], parent)
    return listing is not None and any(
        row[kind + "_id"] == identity and (name is None or row[kind + "_name"] == name)
        for row in listing[kind + "s"]
    )
