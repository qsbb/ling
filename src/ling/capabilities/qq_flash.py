"""QQ Flash Transfer. Selections, download addresses and sharing are separate operations."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

from connectors.onebot.business import invoke, qfile_code, resolve_fileset

from ling.capabilities.qq_observation import NUM, cdn_url, clean
from ling.capabilities.qq_params import REF, TEXT, arr, obj
from ling.capabilities.qq_state import BoundScope, ScopeError, get_ref, keybox, remember

LIST = "list_filesets"
INFO = "get_fileset_info"
CONTENTS = "get_flash_file_list"
URL = "get_flash_file_url"
SHARE = "get_share_link"
SEND = "send_flash_msg"
CREATE = "create_flash_task"
DOWNLOAD = "download_fileset"
RENAME = "rename_flash_file"
DELETE = "delete_flash_file"
OWNED = {LIST, RENAME, DELETE}
READS = {LIST, INFO, CONTENTS, URL, SHARE}
COMMON = {INFO, CONTENTS, URL, SHARE, SEND, DOWNLOAD}
EXCLUSIVE = {
    LIST: ("R", "闪传.浏览本账号的文件集", "仅供已授权的私聊查看"),
    RENAME: ("W", "闪传.重命名本人文件集", "按当前账号列表核对，改名后回读"),
    DELETE: ("D", "闪传.删除本人整个文件集", "重新核对文件集和内容摘要，不按文件名删除"),
}
_SET = {"fileset_id": "string"}
_ITEM = _SET | {"file_index": "integer"}
CONTRACTS: dict[str, tuple[dict[str, Any], str]] = {
    LIST: ({}, "filesets"),
    INFO: (_SET, "detail"),
    CONTENTS: (_SET, "contents"),
    URL: (_ITEM, "url"),
    DOWNLOAD: (_ITEM, "download"),
    SHARE: (_SET, "share"),
    CREATE: (
        {"files": [{"fields": {"file": "string", "name": "string"}}], "name": "string"},
        "created",
    ),
    RENAME: (_SET | {"new_name": "string"}, "null"),
    DELETE: (_SET, "null"),
    SEND: (_SET | {"user_id?": "string", "group_id?": "string"}, "shared"),
}


def schema(action: str, *, sl: bool) -> dict:
    if action == LIST:
        return obj({"start": {"type": "integer", "minimum": 0}})
    if action == CREATE:
        source = obj(
            {"resource_ref": REF, "name": {**TEXT, "maxLength": 255}}, ("resource_ref", "name")
        )
        return obj({"files": arr(source), "name": {**TEXT, "maxLength": 64}}, ("files", "name"))
    if action == URL or (sl and action == DOWNLOAD):
        return obj(
            {"file_ref": {**REF, "description": "从闪传文件列表中选定的一项"}}, ("file_ref",)
        )
    props: dict[str, Any] = {
        "fileset_ref": {
            **REF,
            "description": "文件集引用。查看详情也可用含一个 QQ 闪传官方链接的原消息引用。",
        }
    }
    required = ["fileset_ref"]
    if action == SEND:
        props["destination_ref"] = REF
    if action == CONTENTS:
        props["start"] = {"type": "integer", "minimum": 0}
    if action == RENAME:
        props["new_name"] = {**TEXT, "maxLength": 64}
        required.append("new_name")
    return obj(props, required)


def _id(v: Any) -> bool:
    return isinstance(v, str) and 0 < len(v) <= 512 and v.isprintable() and bool(v.strip())


def _size(v: Any) -> bool:
    return type(v) is int and 0 <= v < 2**53


def _download_url(value: Any, file_id: str = "") -> bool:
    if not isinstance(value, str) or not cdn_url(value):
        return False
    url = urlsplit(value)
    ids = parse_qs(url.query).get("fileid", [])
    return (
        url.hostname == "multimedia.qfile.qq.com"
        and url.path == "/download"
        and len(ids) == 1
        and _id(ids[0])
        and (not file_id or ids[0] == file_id)
        and not url.fragment
    )


def valid_result(action: str, p: dict, data: Any) -> bool:
    if action in {RENAME, DELETE}:
        return data is None
    if action == SHARE:
        return qfile_code(data) is not None
    if action in {LIST, CONTENTS, INFO}:
        if action == INFO:
            if not isinstance(data, dict) or data.get("fileset_id") != p["fileset_id"]:
                return False
            data = data.get("file_list")
        return isinstance(data, list) and all(
            isinstance(x, dict)
            and _id(x.get("fileset_id"))
            and (action == LIST or x["fileset_id"] == p["fileset_id"])
            and isinstance(x.get("file_name"), str)
            and len(x["file_name"]) <= 512
            and _size(x.get("size"))
            for x in data
        )
    if not isinstance(data, dict):
        return False
    if action == CREATE:
        return _id(data.get("fileset_id")) and data.get("task_id") == data["fileset_id"]
    if action == SEND:
        # SnowLuma 2.4.2 explicitly returns a compatibility 0. No message exists to recall.
        return type(data.get("message_id")) is int and data["message_id"] == 0
    if action in {URL, DOWNLOAD}:
        return _download_url(data.get("url")) and (
            action == URL
            or (_size(data.get("file_size")) and isinstance(data.get("file_name"), str))
        )
    return False


def prepare(action: str, p: dict) -> None:
    if action == SEND and ("user_id" in p) == ("group_id" in p):
        raise ScopeError("missing_or_ambiguous_send_target")
    if action == CREATE and (
        not p["files"] or any(not cdn_url(item["file"]) for item in p["files"])
    ):
        raise ScopeError("untrusted_flash_source")
    if action in {URL, DOWNLOAD} and p["file_index"] < 1:
        raise ScopeError("invalid_flash_index")


def _snapshot(entry: dict) -> str:
    # Signed download URLs rotate. They are not content identity.
    return hashlib.sha256(
        json.dumps(
            [entry.get(k) for k in ("fileset_id", "file_id", "file_name", "size", "orig_name")],
            ensure_ascii=False,
        ).encode()
    ).hexdigest()


def _upload_result(data: Any, sl: bool) -> str | None:
    if not isinstance(data, dict):
        return None
    if sl:
        return data["fileset_id"]
    info = data.get("createFlashTransferResult")
    if (
        isinstance(info, dict)
        and type(data.get("result")) is int
        and data["result"] == 0
        and _id(info.get("fileSetId"))
    ):
        return info["fileSetId"]
    return None


async def _owned(c: Any, identity: str) -> dict | None:
    rows = await invoke(c, LIST, {})
    if not valid_result(LIST, {}, rows):
        return None
    matches = [row for row in rows if row["fileset_id"] == identity]
    return matches[0] if len(matches) == 1 else None


def _entries(data: Any, fileset: str, sl: bool) -> list[dict] | None:
    if sl:
        if not valid_result(CONTENTS, {"fileset_id": fileset}, data):
            return None
        return [
            {"id": row.get("file_id"), "name": row["file_name"], "size": row["size"], "index": i}
            for i, row in enumerate(data, 1)
        ]
    if (
        not isinstance(data, dict)
        or type(data.get("result")) is not int
        or data["result"] != 0
        or not isinstance(data.get("fileLists"), list)
    ):
        return None
    entries = []
    for folder in data["fileLists"]:
        if not isinstance(folder, dict) or not isinstance(folder.get("fileList"), list):
            return None
        for i, row in enumerate(folder["fileList"]):
            if (
                not isinstance(row, dict)
                or row.get("fileSetId") != fileset
                or not isinstance(row.get("name"), str)
                or len(row["name"]) > 512
                or not re.fullmatch("[0-9]{1,19}", str(row.get("fileSize")))
            ):
                return None
            entries.append(
                {
                    "id": row.get("srvFileId") or row.get("cliFileId"),
                    "name": row["name"],
                    "size": int(row["fileSize"]),
                    "index": i,
                    "dir": bool(row.get("isDir")),
                }
            )
    return entries


async def parameters(
    db: Any, c: Any, s: BoundScope, action: str, args: dict, *, sl: bool
) -> tuple[dict[str, Any], str, str | None]:
    from ling.capabilities.qq_objects import source_value, validate_resource_label, witnessed

    box = keybox(c)
    if action in OWNED and s.group:
        raise ScopeError("private_flash_library")
    if action == LIST:
        return {}, s.target, None
    if action == CREATE:
        validate_resource_label(args["name"])
        files = []
        for item in args["files"]:
            validate_resource_label(item["name"])
            url = await source_value(db, s, box, item["resource_ref"], "resource", s.target)
            files.append({"file": url, "name": item["name"]})
        return {"files": files, "name": args["name"]}, s.target, None
    if action == URL or (sl and action == DOWNLOAD):
        item, r = await get_ref(
            db,
            s,
            box,
            args["file_ref"],
            {"sl_flash_file" if sl else "nc_flash_file"},
            target=s.target,
        )
        fileset = item["fileset"]
        current = _entries(await invoke(c, CONTENTS, {"fileset_id": fileset}), fileset, sl)
        if current is None or [x for x in current if x["index"] == item["file"]["index"]] != [
            item["file"]
        ]:
            raise ScopeError("flash_item_changed")
        return (
            {"fileset_id": fileset, "file_index": item["file"]["index"]},
            s.target,
            r.source_message,
        )
    ref = args["fileset_ref"]
    if action == INFO and ref.startswith("msg_"):
        from connectors.onebot.message import source_links

        message, _ = await witnessed(db, s, ref)
        urls = [url for url, _ in source_links(message.text or "").values() if qfile_code(url)]
        if len(urls) != 1:
            raise ScopeError("expected_one_qq_fileset_share")
        fileset = await resolve_fileset(c, urls[0])
        if not _id(fileset):
            raise ScopeError("unresolved_fileset_share")
        return {"fileset_id": fileset}, s.target, ref
    value, r = await get_ref(
        db,
        s,
        box,
        ref,
        {"sl_fileset", "sl_owned_set"} if sl else {"nc_fileset", "fileset"},
        target=s.target,
    )
    identity = value if r.kind == "fileset" else value["id"]
    if not _id(identity):
        raise ScopeError("invalid_flash_set")
    p = {"fileset_id": identity}
    target = s.target
    if action in {RENAME, DELETE}:
        if r.kind != "sl_owned_set":
            raise ScopeError("not_owned_fileset")
        if action == RENAME:
            validate_resource_label(args["new_name"])
            p["new_name"] = args["new_name"]
    if r.kind == "sl_owned_set" and action in {RENAME, DELETE, SEND}:
        current_row = await _owned(c, identity)
        if not current_row or _snapshot(current_row) != value["snapshot"]:
            raise ScopeError("flash_set_changed")
    if action == SEND:
        group = s.group
        if dest := args.get("destination_ref"):
            v, d = await get_ref(db, s, box, dest, {"group", "person"})
            group = d.kind == "group"
            target = str(v)
        if not NUM.fullmatch(target) or (s.group and (not group or target != s.target)):
            raise ScopeError("wrong_destination")
        p["group_id" if group else "user_id"] = target
    return p, target, r.source_message


async def observe(
    db: Any,
    s: BoundScope,
    box: Any,
    action: str,
    args: dict,
    p: dict,
    data: Any,
    *,
    sl: bool,
    source: str | None,
) -> dict | None:
    # A lookup can outlive its originating message or short-lived handle.
    try:
        if source:
            from ling.capabilities.qq_objects import witnessed

            await witnessed(db, s, source)
        return await _observe(db, s, box, action, args, p, data, sl=sl, source=source)
    except ScopeError:
        return None


async def _observe(
    db: Any,
    s: BoundScope,
    box: Any,
    action: str,
    args: dict,
    p: dict,
    data: Any,
    *,
    sl: bool,
    source: str | None,
) -> dict | None:
    async def remember_set(identity: str, label: str) -> str:
        return await remember(
            db,
            s,
            box,
            kind="sl_fileset" if sl else "nc_fileset",
            value={"id": identity, "label": label},
            source_message=source,
        )

    if not sl and (
        not isinstance(data, dict) or type(data.get("result")) is not int or data["result"] != 0
    ):
        return None
    if action == CREATE:
        ident = _upload_result(data, sl)
        if not ident:
            return None
        return {"fileset_ref": await remember_set(ident, clean(args.get("name", "")))}
    if action == LIST:
        start = args.get("start", 0)
        rows = []
        for x in data[start : start + 25]:
            label = clean(x["file_name"])
            handle = await remember(
                db,
                s,
                box,
                kind="sl_owned_set",
                value={
                    "id": x["fileset_id"],
                    "label": label,
                    "size": x["size"],
                    "snapshot": _snapshot(x),
                },
            )
            rows.append({"name": label, "size": x["size"], "fileset_ref": handle})
        out: dict[str, Any] = {"filesets": rows}
        if start + len(rows) < len(data):
            out["next_start"] = start + len(rows)
        return out
    if action == INFO:
        identity = p["fileset_id"]
        if sl:
            files = data["file_list"]
            count = len(files)
            label = clean(files[0]["file_name"]) if files else ""
            size = sum(x["size"] for x in files)
        else:
            info = data.get("fileSet") if isinstance(data, dict) else None
            if (
                not isinstance(info, dict)
                or info.get("fileSetId") != identity
                or not isinstance(info.get("name"), str)
                or not _size(info.get("totalFileSize"))
                or not _size(info.get("totalFileCount"))
            ):
                return None
            label = clean(info["name"])
            size = info["totalFileSize"]
            count = info["totalFileCount"]
        return {
            "name": label,
            "entries": count,
            "size": size,
            "fileset_ref": await remember_set(identity, label),
        }
    if action == CONTENTS:
        entries = _entries(data, p["fileset_id"], sl)
        if entries is None:
            return None
        rows = []
        start = args.get("start", 0)
        for item in entries[start : start + 25]:
            entry = {"name": clean(item["name"]), "size": item["size"]}
            if _id(item["id"]) and not item.get("dir"):
                entry["file_ref"] = await remember(
                    db,
                    s,
                    box,
                    kind="sl_flash_file" if sl else "nc_flash_file",
                    value={"fileset": p["fileset_id"], "file": item},
                    source_message=source,
                )
            rows.append(entry)
        out = {"files": rows}
        if start + len(rows) < len(entries):
            out["next_start"] = start + len(rows)
        if not sl and any(folder.get("isEnd") is not True for folder in data["fileLists"]):
            out["incomplete"] = True
        return out
    if action == SHARE:
        url = data if sl else data.get("shareLink") if isinstance(data, dict) else None
        if not qfile_code(url):
            return None
        selected, _ = await get_ref(
            db,
            s,
            box,
            args["fileset_ref"],
            {"sl_owned_set", "sl_fileset"} if sl else {"nc_fileset", "fileset"},
            target=s.target,
        )
        label = selected.get("label", "") if isinstance(selected, dict) else ""
        return {
            "link_ref": await remember(
                db,
                s,
                box,
                kind="sl_flash_share" if sl else "nc_flash_share",
                value={"url": url, "id": p["fileset_id"], "label": label},
                source_message=source,
            )
        }
    if action in {URL, DOWNLOAD}:
        obj, _ = await get_ref(
            db,
            s,
            box,
            args["file_ref"],
            {"sl_flash_file" if sl else "nc_flash_file"},
            target=s.target,
        )
        file = obj["file"]
        url = data.get("url" if sl else "transferUrl") if isinstance(data, dict) else None
        if not _download_url(url, file["id"] if sl else ""):
            return None
        if action == DOWNLOAD and (
            file["size"] != data["file_size"] or file["name"] != data["file_name"]
        ):
            return None
        return {
            "file_name": clean(file["name"]),
            "file_size": file["size"],
            "resource_ref": await remember(
                db,
                s,
                box,
                kind="sl_asset" if sl else "nc_flash_asset",
                source_message=source,
                value={"url": url, "label": "闪传文件 · " + clean(file["name"])},
            ),
        }
    return None


async def renamed(c: Any, p: dict) -> bool:
    found = await _owned(c, p["fileset_id"])
    return bool(found and found["file_name"] == p["new_name"])
