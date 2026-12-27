"""Stage bounded, witnessed resources on the *same* connector, never a caller-selected local path."""

from __future__ import annotations

import base64
import hashlib
import secrets
from typing import Any

from connectors.onebot.business import invoke

from ling.capabilities.qq_objects import source_value
from ling.capabilities.qq_observation import NUM
from ling.capabilities.qq_state import BoundScope, ScopeError, get_ref, keybox


async def source_bytes(db: Any, c: Any, s: BoundScope, ref: str) -> bytes:
    url = await source_value(db, s, keybox(c), ref, "resource", s.target)
    content, _ = await c.fetch_media(url)
    if not isinstance(content, bytes) or not 0 < len(content) <= 1024 * 1024:
        raise ScopeError("resource_unavailable_or_oversize")
    return content


async def stage_resource(db: Any, c: Any, s: BoundScope, ref: str) -> dict[str, str]:
    content = await source_bytes(db, c, s, ref)
    tag = secrets.token_hex(16)
    filename = "ling_" + tag + ".bin"
    sha = hashlib.sha256(content).hexdigest()
    res = await invoke(
        c,
        "upload_file_stream",
        {
            "stream_id": tag,
            "total_chunks": 1,
            "chunk_index": 0,
            "chunk_data": base64.b64encode(content).decode("ascii"),
            "file_size": len(content),
            "filename": filename,
            "expected_sha256": sha,
            "file_retention": 600000,
        },
    )
    if (
        not isinstance(res, dict)
        or res.get("stream_id") != tag
        or res.get("status") != "chunk_received"
    ):
        raise ScopeError("stage_no_chunk_receipt")
    res = await invoke(c, "upload_file_stream", {"stream_id": tag, "is_complete": True})
    if (
        not isinstance(res, dict)
        or res.get("status") != "file_complete"
        or res.get("stream_id") != tag
        or not res.get("file_path")
        or res.get("sha256") != sha
    ):
        raise ScopeError("stage_no_hash_receipt")
    path = str(res["file_path"])
    if path.replace("\\", "/").rsplit("/", 1)[-1] != filename:
        raise ScopeError("stage_wrong_file")
    return {"path": path, "sha256": sha, "name": filename}


async def file_plan(
    db: Any, c: Any, s: BoundScope, action: str, args: dict[str, Any]
) -> dict[str, Any]:
    if action == "create_flash_task":
        files = [(await stage_resource(db, c, s, r))["path"] for r in args["resource_refs"]]
        return {"files": files, **({"name": args["name"]} if "name" in args else {})}
    if action == "upload_file_stream":
        return await stage_resource(
            db, c, s, args["resource_ref"]
        )  # already staged, no third platform call
    if s.group:
        raise ScopeError("private_file_target")
    target = s.target
    if args.get("person_ref"):
        v, _ = await get_ref(db, s, keybox(c), args["person_ref"], {"person"})
        target = str(v)
    if not NUM.fullmatch(target):
        raise ScopeError("invalid_person")
    if action == "send_online_folder":
        # Deliberately distinct from a group folder id. Only a folder prepared by an
        # authorized native connector can be used; ordinary directory names are never paths.
        import asyncio
        from pathlib import PurePosixPath

        rec, _ = await get_ref(
            db, s, keybox(c), args["folder_ref"], {"staged_directory"}, target=target
        )
        try:
            b = await asyncio.to_thread(publication, s, rec["object"], target)
        except (ValueError, KeyError, TypeError, OSError):
            raise ScopeError("native_publication_no_longer_valid") from None
        if rec["sha256"] != b["sha256"]:
            raise ScopeError("native_publication_rebound")
        return {
            "user_id": target,
            "folder_path": str(PurePosixPath(b["native_root"]) / "objects" / b["object"]),
        }
    r = await stage_resource(db, c, s, args["resource_ref"])
    return {"user_id": target, "file_path": r["path"], "file_name": r["name"]}


def publication(
    scope: BoundScope, name: str, target: str | None, *, verify_bytes: bool = True
) -> dict:
    import hmac
    import json
    import os
    import time
    from pathlib import Path

    from connectors.onebot.publish_qq_asset import ID, key_bytes, mac, path_ok, tree_hash

    root_env = os.environ.get("LING_QQ_PUBLISHED_ROOT", "")
    key_env = os.environ.get("LING_QQ_PUBLISHER_KEY_FILE", "")
    if not root_env or not key_env or not ID.fullmatch(name):
        raise ScopeError("no_native_publication")
    root = Path(root_env)
    path = root / "manifests" / (name + ".json")
    path_ok(path)
    if not path.is_file() or path.stat().st_size > 4096:
        raise ScopeError("native_publication_unavailable")
    raw = json.loads(path.read_bytes())
    b = raw["body"]
    if (
        not hmac.compare_digest(raw["hmac"], mac(b, key_bytes(Path(key_env))))
        or b["v"] != 1
        or b["object"] != name
        or b["actor"] != scope.actor
        or b["instance"] != scope.instance
        or b.get("stable_instance") != scope.stable_instance
        or b["receiver"] != scope.receiver
        or b["window"] != scope.window_id
        or b["subject"] != scope.subject
        or not NUM.fullmatch(b["destination"])
        or scope.group
        or target
        and b["destination"] != target
        or not time.time() < b["until"] <= time.time() + 601
    ):
        raise ScopeError("native_publication_scope_or_expiry")
    if verify_bytes and (b["sha256"], b["entries"]) != tree_hash(root, name):
        raise ScopeError("published_contents_changed")
    return b


async def published_directory_items(db: Any, c: Any, s: BoundScope) -> list[dict]:
    import asyncio
    import os
    from pathlib import Path
    from time import time

    from connectors.onebot.publish_qq_asset import PublicationError, path_ok

    from ling.capabilities.qq_state import remember

    env = os.environ.get("LING_QQ_PUBLISHED_ROOT", "")
    if not env or s.group:
        return []
    d = Path(env) / "manifests"
    path_ok(d)
    rows: list[dict[str, Any]] = []
    if not d.is_dir():
        return rows
    from itertools import islice

    for path in islice(d.glob("*.json"), 100):
        try:
            b = await asyncio.to_thread(publication, s, path.stem, None)
            ttl = max(1, min(600, b["until"] - int(time())))
            handle = await remember(
                db,
                s,
                keybox(c),
                kind="staged_directory",
                value={"object": b["object"], "sha256": b["sha256"]},
                target=b["destination"],
                ttl=ttl,
            )
            person = await remember(
                db, s, keybox(c), kind="person", value=b["destination"], target=s.target, ttl=ttl
            )
            rows.append(
                {
                    "folder_ref": handle,
                    "destination_ref": person,
                    "destination": b["destination"],
                    "label": b["label"],
                    "entries": b["entries"],
                }
            )
        except (ValueError, KeyError, TypeError, OSError, PublicationError):
            continue
    return rows


def validate_zone_card(raw: Any) -> bool:
    import json
    import re

    if not isinstance(raw, str) or not 0 < len(raw) <= 8000:
        return False
    try:
        card = json.loads(raw)
    except (ValueError, RecursionError):
        return False
    return (
        isinstance(card, dict)
        and card.get("app") == "com.tencent.tuwen.lua"
        and not re.search(
            r"(?:rkey|access_token|authorization|cookie|Bearer |base64://|file://)",
            json.dumps(card),
            re.I,
        )
    )


async def native_segment(db: Any, c: Any, s: BoundScope, modality: str, ref: str) -> dict[str, Any]:
    """One stated modality, no silent text fallback and no protected source URL in a recipient's chat."""
    import json

    if modality == "link":
        from connectors.onebot.business import resolve_fileset

        from ling.capabilities.qq_snowluma import VERSION

        flash = (
            "sl_flash_share"
            if getattr(c, "_qq_observed_version", None) == VERSION
            else "nc_flash_share"
        )
        v, row = await get_ref(db, s, keybox(c), ref, {"group_share", flash})
        if row.kind == flash:
            if await resolve_fileset(c, v["url"]) != v["id"]:
                raise ScopeError("flash_share_changed")
            v = v["url"]
        return {"type": "text", "data": {"text": v}}
    if modality == "card":
        from ling.capabilities import qq_snowluma

        kinds = {"share_card"}
        if not s.group and getattr(c, "_qq_observed_version", None) == qq_snowluma.VERSION:
            kinds.add("sl_zone_card")
        v, row = await get_ref(db, s, keybox(c), ref, kinds)
        if row.kind == "sl_zone_card":
            if not validate_zone_card(v["value"]):
                raise ScopeError("unsafe_share_card")
            return {"type": "json", "data": {"data": v["value"]}}
        if isinstance(v, str):
            try:
                v = json.loads(v)
            except ValueError:
                raise ScopeError("not_a_supported_share_card") from None
        if not isinstance(v, dict) or v.get("app") not in {
            "com.tencent.qun.invite",
            "com.tencent.contact.lua",
            "com.tencent.miniapp_01",
            "com.tencent.structmsg",
        }:
            raise ScopeError("not_a_supported_share_card")
        raw = json.dumps(v, ensure_ascii=False, separators=(",", ":"))
        import re

        if len(raw) > 8000 or re.search(
            r"(?:rkey|access_token|authorization|cookie|Bearer |base64://|file://)", raw, re.I
        ):
            raise ScopeError("unsafe_share_card")
        return {"type": "json", "data": {"data": raw}}
    if modality == "face":
        v = await source_value(db, s, keybox(c), ref, "emoji", s.target)
        if not str(v).isascii() or not str(v).isdigit() or len(str(v)) > 6:
            raise ScopeError("unknown_native_face")
        return {"type": "face", "data": {"id": str(v)}}
    url = await source_value(db, s, keybox(c), ref, "resource", s.target)
    value, mime = await c.fetch_media(url)
    if not isinstance(value, bytes) or not 0 < len(value) <= 1024 * 1024:
        raise ScopeError("source_unavailable_or_oversize")
    if (
        modality not in {"file", "audio", "image", "video"}
        or modality != "file"
        and not str(mime).lower().startswith(modality + "/")
    ):
        raise ScopeError("source_modality_mismatch")
    return {
        "type": "record" if modality == "audio" else modality,
        "data": {"file": "base64://" + base64.b64encode(value).decode("ascii")},
    }
