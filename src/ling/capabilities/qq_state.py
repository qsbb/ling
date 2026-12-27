"""Expiring, bound references to witnessed QQ objects, not another message history.

The opaque locator is not authority. Even after decryption readers must check
the original actor, account, instance, audience, expiry and withdrawal. Original
platform request flags never enter model/tool JSON or a plaintext diagnostics log.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from cryptography.exceptions import InvalidTag
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.config import get_settings
from ling.infra.qq_references import QQBoundReference as QQBoundReference
from ling.infra.security import SecretBox


@dataclass(frozen=True)
class BoundScope:
    actor: str
    instance: str
    receiver: str
    window_id: str
    subject: str
    target: str
    group: bool = False
    stable_instance: str = ""
    read_port: Any = field(default=None, compare=False, repr=False)

    @property
    def db_instance(self) -> str:
        return (
            "ob:"
            + hashlib.sha256(
                json.dumps([self.stable_instance, self.instance], separators=(",", ":")).encode()
            ).hexdigest()
            if self.stable_instance
            else self.instance
        )

    def for_account(self) -> BoundScope:
        return BoundScope(
            self.actor, self.instance, self.receiver, "", "", "", False, self.stable_instance
        )


class ScopeError(ValueError):
    pass


def keybox(connector: Any) -> SecretBox:
    box = getattr(connector, "_qq_ref_box", None)
    if box is None:
        box = SecretBox(get_settings())
        connector._qq_ref_box = box
    return box


async def remember(
    db: AsyncSession,
    scope: BoundScope,
    box: SecretBox,
    *,
    kind: str,
    value: Any,
    target: str = "",
    source_message: str | None = None,
    event_key: str | None = None,
    ttl: int = 900,
) -> str:
    # Source locators and flags are small; raw messages, file bodies and binary media
    # never belong in this short-lived handle table.
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    # Qzone pagination and reactions require the complete upstream object
    # (including unknown fields). Keep the ordinary locator bound unchanged.
    zone = kind.startswith(("nc_zone_", "sl_zone_", "nc_public_", "sl_public_"))
    if len(raw.encode()) > (65536 if zone else 8192) or not (0 < ttl <= 86400):
        raise ScopeError("source_too_large")
    if event_key:
        ident = box.onebot_source_label(
            json.dumps(
                [scope.actor, scope.db_instance, scope.receiver, kind, event_key],
                separators=(",", ":"),
            ).encode()
        )
        key = "qr_" + hashlib.sha256(ident.encode()).hexdigest()[:40]
    else:
        key = "qr_" + secrets.token_hex(20)
    now = datetime.now(UTC)
    # More than one worker may witness the same source. The dedupe row is not
    # refreshed by redelivery, which could otherwise resurrect expired approvals.
    await db.execute(
        delete(QQBoundReference).where(QQBoundReference.expires < now - timedelta(days=1))
    )
    await db.execute(
        insert(QQBoundReference)
        .values(
            id=key,
            actor=scope.actor,
            instance=scope.db_instance,
            receiver=scope.receiver,
            window_id=scope.window_id,
            subject=scope.subject,
            kind=kind,
            target=target or scope.target,
            source_message=source_message,
            ciphertext=box.encrypt(raw),
            expires=now + timedelta(seconds=ttl),
        )
        .on_conflict_do_nothing(index_elements=[QQBoundReference.id])
    )
    return key


def _available_refs(binding: BoundScope, target: str | None):
    q = select(QQBoundReference).where(
        QQBoundReference.actor == binding.actor,
        QQBoundReference.instance == binding.db_instance,
        QQBoundReference.receiver == binding.receiver,
        QQBoundReference.window_id == binding.window_id,
        QQBoundReference.subject == binding.subject,
        QQBoundReference.expires > datetime.now(UTC),
        QQBoundReference.claimed_by.is_(None),
    )
    if target is not None:
        q = q.where(QQBoundReference.target == target)
    return q.execution_options(populate_existing=True)


async def _read_value(
    db: AsyncSession, scope: BoundScope, box: SecretBox, row: QQBoundReference
) -> Any:
    if row.source_message:
        from ling.infra.models import Message

        msg = await db.get(Message, row.source_message, populate_existing=True)
        if (
            msg is None
            or msg.window_id != scope.window_id
            or msg.retracted_at is not None
            or msg.recalled_at is not None
            or msg.memory_hidden_at is not None
        ):
            raise ScopeError("source_withdrawn")
    try:
        return json.loads(box.decrypt(row.ciphertext))
    except (InvalidTag, ValueError, UnicodeError):
        # Rotation or corruption is not consent. Do not burn the one-use object.
        raise ScopeError("unreadable_bound_source") from None


async def verify_refs(
    db: AsyncSession,
    scope: BoundScope,
    box: SecretBox,
    refs: list[tuple[str, set[str]]],
    *,
    target: str,
) -> None:
    """Check a whole observation without claiming any child or changing its position."""
    if not refs:
        return
    if any(not isinstance(key, str) or not key.startswith("qr_") for key, _ in refs):
        raise ScopeError("unwitnessed_object")
    q = _available_refs(scope, target).where(QQBoundReference.id.in_({key for key, _ in refs}))
    rows = {row.id: row for row in await db.scalars(q)}
    for key, kinds in refs:
        row = rows.get(key)
        if row is None or row.kind not in kinds:
            raise ScopeError("scope_expired_or_used")
        await _read_value(db, scope, box, row)


async def get_ref(
    db: AsyncSession,
    scope: BoundScope,
    box: SecretBox,
    ref: str,
    kinds: set[str],
    *,
    target: str | None = None,
    account_request: bool = False,
    claim: str | None = None,
) -> tuple[Any, QQBoundReference]:
    if not isinstance(ref, str) or not ref.startswith("qr_"):
        raise ScopeError("unwitnessed_object")
    binding = scope.for_account() if account_request else scope
    q = _available_refs(binding, target).where(
        QQBoundReference.id == ref, QQBoundReference.kind.in_(kinds)
    )
    row = await db.scalar(q)
    if row is None:
        raise ScopeError("scope_expired_or_used")
    value = await _read_value(db, scope, box, row)
    if claim:
        claim_id = await db.scalar(
            update(QQBoundReference)
            .where(
                QQBoundReference.id == ref,
                QQBoundReference.claimed_by.is_(None),
                QQBoundReference.expires > datetime.now(UTC),
            )
            .values(claimed_by=claim)
            .returning(QQBoundReference.id)
        )
        if not claim_id:
            raise ScopeError("already_claimed")
    return value, row


async def describe_review_refs(
    db: AsyncSession,
    window: Any,
    subject: str,
    args: dict[str, Any],
    *,
    read_port: Any = None,
    box: SecretBox | None = None,
    tool: str = "",
) -> dict[str, str]:
    """Summaries for the authenticated reviewer only: no native flag, URL, path, or callback data."""
    from ling.capabilities.qq_objects import RESOURCE_KINDS, avatar_attachment, witnessed
    from ling.capabilities.qq_params import AVATARS
    from ling.domains.conversation.service import split_window_ref

    parts = split_window_ref(window.connector_window_ref or "")
    if not parts or window.channel != "onebot":
        return {}
    scope = BoundScope(
        window.actor_id,
        parts[0],
        window.platform_account_ref,
        window.id,
        subject,
        parts[2],
        parts[1] == "group",
        window.origin_instance_id,
        read_port,
    )
    box = box if box is not None else SecretBox(get_settings())
    result = {}
    if isinstance(args.get("files"), list):
        args = {
            **args,
            **{
                f"file_{i + 1}_ref": item["resource_ref"]
                for i, item in enumerate(args["files"])
                if isinstance(item, dict) and "resource_ref" in item
            },
        }
    for k, v in args.items():
        if not k.endswith(("_ref", "_refs")):
            continue
        for ref in v if isinstance(v, list) else [v]:
            label = f"{k}:{ref}"
            try:
                if not isinstance(ref, str):
                    raise ScopeError("invalid")
                avatar = k == "resource_ref" and tool.removeprefix("qq_") in AVATARS
                if ref.startswith("msg_"):
                    msg, mid = await witnessed(db, scope, ref)
                    result[label] = "当前会话可见的原消息 " + mid
                    if avatar:
                        try:
                            item, _ = await avatar_attachment(db, scope, msg, args.get("ordinal"))
                        except ScopeError:
                            result[label] = "不可核准：请用原消息中的附件序号指定一张可用图片"
                            continue
                        kind = "文件，执行前核对图片格式" if item.kind == "file" else "图片"
                        result[label] += f" · 附件序号 {item.ordinal}（{kind}）"
                    if k == "jump_message_ref":
                        from ling.capabilities.qq_sharing import public_link

                        _, host = public_link(msg.text or "", args.get("link_index"))
                        result[label] += " · 图文卡片将跳转至 " + host
                    continue
                row = await db.get(QQBoundReference, ref)
                if not row:
                    raise ScopeError("unknown")
                value, _ = await get_ref(
                    db, scope, box, ref, {row.kind}, account_request=row.kind.startswith("req_")
                )
                if avatar and ("ordinal" in args or row.kind not in RESOURCE_KINDS):
                    result[label] = "不可核准：请选择图片资源，只有原消息可以指定附件序号"
                    continue
                if row.kind.startswith("req_"):
                    if scope.group:
                        raise ScopeError("private")
                    result[label] = (
                        "请求类型："
                        + row.kind[4:]
                        + "，群："
                        + str(value["group"] or "无")
                        + "，发起人："
                        + str(value["applicant"])
                    )
                elif row.kind == "sl_album":
                    from ling.capabilities.qq_observation import clean

                    result[label] = f"群 {row.target} · 相册 · {clean(value['name'])}"
                elif row.kind == "sl_media":
                    kind = "视频" if value["kind"] == "video" else "图片"
                    result[label] = (
                        f"群 {row.target} · 相册 {value['album']} · {kind} {value['name']}"
                        + (f" · 上传时间 {value['time']}" if value.get("time") else "")
                    )
                elif row.kind in {"sl_voice", "nc_voice"}:
                    result[label] = f"群 {row.target} · 朗读音色 · {value['name']}"
                elif row.kind in {"sl_fileset", "sl_owned_set", "nc_fileset"}:
                    result[label] = "闪传文件集 · " + (value["label"] or "名称未提供")
                    if "size" in value:
                        result[label] += f" · {value['size']} 字节"
                elif row.kind in {"sl_flash_file", "nc_flash_file"}:
                    from ling.capabilities.qq_observation import clean

                    result[label] = (
                        f"闪传文件 · {clean(value['file']['name'])} · {value['file']['size']} 字节"
                    )
                elif row.kind in {"sl_flash_share", "nc_flash_share"}:
                    result[label] = (
                        "QQ 闪传公开分享链接 · "
                        + (value.get("label") or "名称未提供")
                        + "，收件人可能继续转发"
                    )
                elif row.kind in {"sl_asset", "nc_flash_asset"}:
                    result[label] = value["label"]
                elif row.kind in {"sl_group_folder", "sl_group_file"}:
                    from ling.capabilities.qq_observation import clean

                    what = "文件夹" if row.kind == "sl_group_folder" else "文件"
                    total = value.get("total_file_count")
                    result[label] = f"群 {row.target} · {what} · {clean(value['name'])}" + (
                        f"（含 {total} 个文件）" if total is not None else ""
                    )
                elif row.kind == "sl_category":
                    result[label] = "好友分组 · " + (value["label"] or str(value["id"]))
                elif row.kind == "profile_liker":
                    result[label] = "资料赞来源 QQ 号 " + str(value)
                elif row.kind in {"sl_favorite", "face_metadata"}:
                    result[label] = "本人收藏表情 · " + (value.get("label") or "无备注")
                elif row.kind == "sl_zone_card":
                    result[label] = "空间分享卡片 · " + value["label"] + " · " + value["notice"]
                elif row.kind == "post" or row.kind.startswith(
                    ("nc_zone_", "sl_zone_", "nc_public_", "sl_public_")
                ):
                    excerpt = value.get("label") if isinstance(value, dict) else None
                    family = row.kind.rsplit("_", 1)[-1]
                    description = {
                        "post": "本账号的说说",
                        "feed": "动态",
                        "full": "可创建公开分享链接的动态",
                        "comment": "评论",
                        "reply": "回复",
                        "cursor": "翻页位置",
                    }[family]
                    result[label] = description + (" · " + excerpt if excerpt else "（无文字摘要）")
                elif row.kind in {"group", "person", "found_person", "found_group", "member"}:
                    result[label] = (
                        "群号 " if row.kind in {"group", "found_group"} else "QQ 号 "
                    ) + str(value)
                else:
                    result[label] = "已验证当前会话来源：" + row.kind + "，关联目标：" + row.target
            except (KeyError, ValueError, TypeError):
                result[label] = "不可核准：来源已失效或不属于当前会话"
    return result
