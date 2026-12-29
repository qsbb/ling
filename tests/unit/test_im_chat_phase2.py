"""Phase 2 单元测试与真实 PostgreSQL 接口验收：IM 对话工作台全栈后端。

覆盖范围：
1. v1 契约向后兼容与严格校验（SessionRecord / ChatMessage / ReplyPreview /
   MessageAttachment / MessageReactionSummary，extra="forbid"）。
2. Alembic 迁移链完整性（单 head、无悬空 down_revision、0119 可逆脚本与 ORM 对齐）。
3. 已读游标与未读计数（单调递增、上限钳制、跨请求持久化、撤回摘要脱敏、跨用户 404）。
4. 服务端消息搜索（大小写不敏感、排除已撤回、before_sequence 分页与 has_more、
   跨窗口隔离、跨用户 404）。
5. 表情回应切换（增删切换、多用户聚合计数与 reacted_by_me 视图区分、
   GET /messages 透传 viewer_subject_id、跨窗口/跨用户 404、非法表情 422）。
6. 媒体预览安全边界（本地 Web 上传 PNG 正常返回且带 nosniff + private 缓存头；
   跨用户 404、跨会话 404、路径穿越 404、外部 https:// 渠道引用 404 且零外呼、
   非图片/SVG 404）。
7. 结构化回复 + 图片附件 + 表情包直发轮次提交（纯空/空白拒绝 422、纯图/纯表情包
   持久化 attachments_json 与回退文本、reply_to_message_id 校验与撤回后
   "原消息已撤回" 脱敏、跨会话引用/附件与缺失表情包 404）。
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import os
import struct
import uuid
import zlib
from collections import Counter, deque
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from ling.api.deps import (
    AuthContext,
    conversation_service,
    current_auth,
    get_session,
    get_settings_dep,
)
from ling.api.error_handlers import register_error_handlers
from ling.api.errors import not_found
from ling.api.routes import chat as chat_routes
from ling.api.routes import media as media_routes
from ling.api.routes import sessions as sessions_routes
from ling.config import Settings, require_database_url
from ling.contracts.v1 import (
    ChatMessage,
    MessageAttachment,
    MessageReactionSummary,
    Origin,
    ReplyPreview,
    SessionRecord,
    TurnState,
)
from ling.domains.conversation.service import (
    ConversationService,
    MessageView,
    WindowSummary,
    _attachment_fallback_label,
    _message_preview_text,
    _truncate_preview,
)
from ling.domains.identity.service import IdentityService, UserView
from ling.domains.media.stickers import StickerStore
from ling.infra.db import (
    Base,
    create_all_for_dev,
    dispose_engine,
    init_engine,
    session_scope,
)
from ling.infra.models import MediaEvidenceRow, Message, Window
from ling.infra.orm_registry import import_all_models

PROJECT_ROOT = Path(__file__).resolve().parents[2]
VERSIONS_DIR = PROJECT_ROOT / "migrations" / "versions"
WEB_ORIGIN = "http://testserver"
TEST_DB_URL = os.environ.get(
    "LING_TEST_DATABASE_URL",
    "postgresql+asyncpg://ling@127.0.0.1:55432/ling_test",
)


def _tiny_png(rgb: tuple[int, int, int] = (210, 40, 40)) -> bytes:
    """生成合法的 8x8 PNG 字节（不依赖外部文件）。"""

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return (
            struct.pack(">I", len(data))
            + body
            + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    width = height = 8
    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


def _tiny_png_data_url() -> str:
    return "data:image/png;base64," + base64.b64encode(_tiny_png()).decode("ascii")


def _parse_sse(raw: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    event_name = ""
    data_lines: list[str] = []
    for line in raw.splitlines():
        if line.startswith("event:"):
            event_name = line[len("event:") :].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:") :].strip())
        elif line == "":
            if event_name and data_lines:
                events.append((event_name, json.loads("\n".join(data_lines))))
            event_name = ""
            data_lines = []
    if event_name and data_lines:
        events.append((event_name, json.loads("\n".join(data_lines))))
    return events


@dataclass
class Phase2Env:
    owner_client: AsyncClient
    other_client: AsyncClient
    owner_subject_id: str
    other_subject_id: str
    settings: Settings
    schema: str


def _local_pg_url() -> str:
    database_url = require_database_url(TEST_DB_URL)
    url = make_url(database_url)
    if (
        url.get_backend_name() != "postgresql"
        or url.host not in {"127.0.0.1", "localhost", "::1"}
        or url.database != "ling_test"
    ):
        pytest.fail("Phase 2 数据库与接口测试必须使用本机 ling_test PostgreSQL 测试库")
    return database_url


_LOCAL_PG_PROBE: tuple[str, str | None] | None = None


async def _require_local_pg_reachable(database_url: str) -> None:
    global _LOCAL_PG_PROBE
    if _LOCAL_PG_PROBE is not None and _LOCAL_PG_PROBE[0] == database_url:
        if _LOCAL_PG_PROBE[1] is not None:
            pytest.skip(_LOCAL_PG_PROBE[1])
        return
    url = make_url(database_url)
    host = url.host or "127.0.0.1"
    port = int(url.port or 5432)
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=1.0
        )
    except OSError as exc:
        reason = (
            f"本机 PostgreSQL ({host}:{port}/{url.database}) 未启动，"
            f"跳过真实数据库集成用例: {exc}"
        )
        _LOCAL_PG_PROBE = (database_url, reason)
        pytest.skip(reason)
    else:
        writer.close()
        await writer.wait_closed()
        _LOCAL_PG_PROBE = (database_url, None)


@pytest_asyncio.fixture
async def phase2_env(tmp_path: Path) -> AsyncIterator[Phase2Env]:
    """独立 PostgreSQL schema + 真实 FastAPI app + owner / member 双登录态客户端。"""
    database_url = _local_pg_url()
    await _require_local_pg_reachable(database_url)
    os.environ.setdefault("LING_DATABASE_URL", database_url)
    from ling.app import create_app

    schema = f"p2_{uuid.uuid4().hex[:12]}"
    admin_engine = create_async_engine(database_url, isolation_level="AUTOCOMMIT")
    async with admin_engine.connect() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    await admin_engine.dispose()

    data_dir = tmp_path / f"ling-data-{schema}"
    data_dir.mkdir(parents=True, exist_ok=True)

    settings = Settings(
        env="test",
        database_url=database_url,
        db_search_path=schema,
        data_dir=data_dir,
        bootstrap_admin_user="owner_tester",
        bootstrap_admin_password="owner-password-123",
        root_key="phase2-root-key-" + schema,
        test_mode=True,
        cookie_secure=False,
        actor_id="actor_ling",
        persona_id="persona_ling",
        access_mode="off",
        access_list=frozenset(),
        log_access_denials=True,
        onebot_ws_port=None,
        onebot_ws_url=None,
        qqbot_enabled=False,
        attention_tickets_enabled=False,
        bili_watch_enabled=False,
    )

    await dispose_engine()
    engine = init_engine(settings)
    await create_all_for_dev(engine)

    app = create_app(settings)
    transport = ASGITransport(app=app)
    headers = {"Origin": WEB_ORIGIN}

    try:
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=transport, base_url=WEB_ORIGIN, headers=headers) as owner_client,
            AsyncClient(transport=transport, base_url=WEB_ORIGIN, headers=headers) as other_client,
        ):
            r_login = await owner_client.post(
                "/v1/auth/login",
                json={"username": "owner_tester", "password": "owner-password-123"},
            )
            assert r_login.status_code == 200, r_login.text
            owner_me = await owner_client.get("/v1/auth/me")
            assert owner_me.status_code == 200, owner_me.text
            owner_subject_id = owner_me.json()["user"]["subject_id"]

            async with session_scope() as session:
                other_user = await IdentityService(session).create_user(
                    username="member_tester",
                    password="member-password-123",
                    role="member",
                )
                other_subject_id = other_user.subject_id

            r_other_login = await other_client.post(
                "/v1/auth/login",
                json={"username": "member_tester", "password": "member-password-123"},
            )
            assert r_other_login.status_code == 200, r_other_login.text

            yield Phase2Env(
                owner_client=owner_client,
                other_client=other_client,
                owner_subject_id=owner_subject_id,
                other_subject_id=other_subject_id,
                settings=settings,
                schema=schema,
            )
    finally:
        await dispose_engine()
        cleanup_engine = create_async_engine(database_url, isolation_level="AUTOCOMMIT")
        async with cleanup_engine.connect() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await cleanup_engine.dispose()


async def _create_session(client: AsyncClient, title: str = "测试会话") -> str:
    resp = await client.post("/v1/sessions", json={"title": title})
    assert resp.status_code == 201, resp.text
    return resp.json()["session_id"]


async def _grant_media_consent(client: AsyncClient) -> None:
    resp = await client.put(
        "/v1/consents",
        json={"scope": "media.inbound", "granted": True},
    )
    assert resp.status_code == 200, resp.text


# =========================================================================== #
# 1. 契约序列化与向后兼容（StrictModel extra="forbid"）
# =========================================================================== #


def test_phase2_contracts_backwards_compat_and_strict_validation() -> None:
    now = datetime.now(UTC)

    # 旧载荷构造 SessionRecord（不传任何 Phase 2 字段）必须成功并带安全默认值
    legacy_session = SessionRecord(
        session_id="win_legacy",
        actor_id="actor_ling",
        subject_id="subj_1",
        window_id="win_legacy",
        title="旧会话",
        created_at=now,
        updated_at=now,
    )
    assert legacy_session.last_message_preview is None
    assert legacy_session.last_message_at is None
    assert legacy_session.last_message_role is None
    assert legacy_session.latest_sequence == 0
    assert legacy_session.last_read_sequence is None
    assert legacy_session.unread_count == 0

    # 新字段边界校验：负数与未知字段必须被拒绝
    with pytest.raises(ValidationError):
        SessionRecord(
            session_id="win_bad",
            actor_id="actor_ling",
            subject_id="subj_1",
            window_id="win_bad",
            title="非法未读",
            created_at=now,
            updated_at=now,
            unread_count=-1,
        )
    with pytest.raises(ValidationError):
        SessionRecord.model_validate({
            "session_id": "win_extra",
            "actor_id": "actor_ling",
            "subject_id": "subj_1",
            "window_id": "win_extra",
            "title": "多余字段",
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
            "unknown_extra": 1,
        })

    # 旧载荷构造 ChatMessage（不传任何 Phase 2 字段）必须保持兼容
    legacy_msg = ChatMessage(
        message_id="msg_legacy",
        role="user",
        text="你好",
        created_at=now,
    )
    assert legacy_msg.reply_to_message_id is None
    assert legacy_msg.reply_preview is None
    assert legacy_msg.attachments == []
    assert legacy_msg.reactions == []

    # 完整 Phase 2 嵌套序列化 + JSON 往返
    rp = ReplyPreview(
        message_id="msg_origin",
        sender_name="小星",
        role="user",
        excerpt="早安",
        recalled=False,
    )
    att = MessageAttachment(
        kind="image",
        evidence_id="media_001",
        preview_url="/v1/sessions/win_1/media/media_001/preview",
        label="风景.png",
        mime="image/png",
        description="蓝天白云",
    )
    rx = MessageReactionSummary(emoji="👍", count=2, reacted_by_me=True)
    rich_msg = ChatMessage(
        message_id="msg_rich",
        role="user",
        text="看这个",
        created_at=now,
        reply_to_message_id="msg_origin",
        reply_preview=rp,
        attachments=[att],
        reactions=[rx],
    )
    dumped = rich_msg.model_dump(mode="json")
    restored = ChatMessage.model_validate(dumped)
    assert restored.reply_preview == rp
    assert restored.attachments == [att]
    assert restored.reactions == [rx]

    # 三个新 DTO 均强制 extra="forbid" 且校验字段约束
    with pytest.raises(ValidationError):
        ReplyPreview.model_validate({
            "message_id": "msg_1",
            "excerpt": "hi",
            "unexpected": True,
        })
    with pytest.raises(ValidationError):
        MessageAttachment.model_validate({
            "kind": "image",
            "unexpected": "x",
        })
    with pytest.raises(ValidationError):
        MessageReactionSummary(emoji="", count=1)
    with pytest.raises(ValidationError):
        MessageReactionSummary(emoji="👍", count=0)
    with pytest.raises(ValidationError):
        MessageReactionSummary.model_validate({
            "emoji": "👍",
            "count": 1,
            "unexpected": 1,
        })


# =========================================================================== #
# 2. Alembic 迁移链完整性与 ORM 元数据对齐
# =========================================================================== #


def _normalize_down_revisions(value: object, path: Path) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, Sequence):
        items = tuple(value)
        assert all(isinstance(item, str) for item in items), f"{path.name}: {value!r}"
        return items
    raise AssertionError(f"{path.name}: 非法 down_revision {value!r}")


def test_alembic_migration_chain_single_head_and_phase2_schema_alignment() -> None:
    paths = sorted(
        p for p in VERSIONS_DIR.glob("*.py") if not p.name.startswith("._")
    )
    assert paths, "未找到 Alembic 迁移脚本"

    revisions: dict[str, tuple[tuple[str, ...], Path, object]] = {}
    for path in paths:
        spec = importlib.util.spec_from_file_location(f"_p2_mig_{path.stem}", path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        rev = getattr(module, "revision", None)
        assert isinstance(rev, str) and rev, f"{path.name} 缺少 revision"
        assert rev not in revisions, f"重复 revision: {rev}"
        downs = _normalize_down_revisions(getattr(module, "down_revision", None), path)
        revisions[rev] = (downs, path, module)

    # 无悬空 down_revision，且严格单 head + 拓扑全覆盖
    children: dict[str, list[str]] = {rev: [] for rev in revisions}
    indegree: Counter[str] = Counter()
    for rev, (downs, path, _mod) in revisions.items():
        for down in downs:
            assert down in revisions, f"{path.name} 引用不存在的 down_revision={down!r}"
            children[down].append(rev)
            indegree[rev] += 1

    heads = [rev for rev, kids in children.items() if not kids]
    assert len(heads) == 1, f"Alembic 必须保持单 head，当前为: {heads}"
    # 0120 紧接 IM 二期迁移是历史约定；后续合法迁移可以延伸唯一 head。
    assert revisions["0120_platform_window_identity"][0] == ("0119_im_chat_phase2",)

    queue = deque(rev for rev in revisions if indegree[rev] == 0)
    visited: list[str] = []
    while queue:
        cur = queue.popleft()
        visited.append(cur)
        for nxt in children[cur]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    assert len(visited) == len(revisions), "迁移链存在环或不可达节点"

    _, _, phase2_mod = revisions["0119_im_chat_phase2"]
    assert callable(getattr(phase2_mod, "upgrade", None))
    assert callable(getattr(phase2_mod, "downgrade", None))

    # ORM 模型元数据必须与迁移一致
    import_all_models()
    windows_tbl = Base.metadata.tables["windows"]
    assert "last_read_sequence" in windows_tbl.c
    assert windows_tbl.c["last_read_sequence"].nullable is True

    messages_tbl = Base.metadata.tables["messages"]
    assert "reply_to_message_id" in messages_tbl.c
    assert messages_tbl.c["reply_to_message_id"].nullable is True
    assert "attachments_json" in messages_tbl.c
    assert messages_tbl.c["attachments_json"].nullable is True
    reply_fks = [
        fk
        for fk in messages_tbl.foreign_keys
        if fk.parent.name == "reply_to_message_id"
        and fk.column.table.name == "messages"
        and fk.column.name == "id"
    ]
    assert len(reply_fks) == 1
    assert (reply_fks[0].ondelete or "").upper() == "SET NULL"

    assert "message_reactions" in Base.metadata.tables
    rx_tbl = Base.metadata.tables["message_reactions"]
    for col in ("id", "window_id", "message_id", "subject_id", "emoji", "created_at"):
        assert col in rx_tbl.c
    unique_col_sets = {
        tuple(c.name for c in cons.columns)
        for cons in rx_tbl.constraints
        if getattr(cons, "name", None) == "uq_message_reactions_msg_subj_emoji"
    }
    assert ("message_id", "subject_id", "emoji") in unique_col_sets
    index_map = {idx.name: tuple(c.name for c in idx.columns) for idx in rx_tbl.indexes}
    assert index_map.get("ix_message_reactions_window_msg") == ("window_id", "message_id")


# =========================================================================== #
# 2B. 无数据库离线单元测试（请求体校验、媒体安全边界、摘要/契约映射、路由接线）
# =========================================================================== #


def test_phase2_request_body_validators_and_mime_inference() -> None:
    # SendTurnBody: 纯空 / 纯空白且无附件无表情包 -> 校验失败
    for blank in ("", "   \n\t "):
        with pytest.raises(ValidationError):
            chat_routes.SendTurnBody(client_turn_id="ct_1", text=blank)

    # SendTurnBody: 纯图 / 纯表情包 / 回复+正文均合法，最多 9 张图
    img_only = chat_routes.SendTurnBody(
        client_turn_id="ct_img",
        text="",
        attachment_evidence_ids=["media_1"],
    )
    assert img_only.attachment_evidence_ids == ["media_1"]

    stk_only = chat_routes.SendTurnBody(
        client_turn_id="ct_stk",
        text="",
        sticker_id="stk_1",
    )
    assert stk_only.sticker_id == "stk_1"

    reply_body = chat_routes.SendTurnBody(
        client_turn_id="ct_rep",
        text="同意",
        reply_to_message_id="msg_origin",
    )
    assert reply_body.reply_to_message_id == "msg_origin"

    with pytest.raises(ValidationError):
        chat_routes.SendTurnBody(
            client_turn_id="ct_too_many",
            text="",
            attachment_evidence_ids=[f"media_{i}" for i in range(10)],
        )

    # ToggleReactionBody: 去除首尾空白；纯空白或 >16 字符拒绝
    ok_rx = sessions_routes.ToggleReactionBody(emoji=" 👍 ")
    assert ok_rx.emoji == "👍"
    for bad_emoji in ("", "   ", "x" * 17):
        with pytest.raises(ValidationError):
            sessions_routes.ToggleReactionBody(emoji=bad_emoji)

    # MarkSessionReadBody: 非负整数
    assert sessions_routes.MarkSessionReadBody(sequence=0).sequence == 0
    assert sessions_routes.MarkSessionReadBody(sequence=42).sequence == 42
    with pytest.raises(ValidationError):
        sessions_routes.MarkSessionReadBody(sequence=-1)

    # _mime_from_media_ref 仅解析 file: 前缀且受控后缀
    assert chat_routes._mime_from_media_ref("file:/tmp/a.png") == "image/png"
    assert chat_routes._mime_from_media_ref("file:/tmp/a.JPEG") == "image/jpeg"
    assert chat_routes._mime_from_media_ref("file:/tmp/a.webp") == "image/webp"
    assert chat_routes._mime_from_media_ref("file:/tmp/a.gif") == "image/gif"
    assert chat_routes._mime_from_media_ref("file:/tmp/evil.svg") is None
    assert chat_routes._mime_from_media_ref("https://example.invalid/a.png") is None


def test_media_preview_local_reader_and_security_boundaries_unit(tmp_path: Path) -> None:
    media_root = tmp_path / "media"
    media_root.mkdir(parents=True, exist_ok=True)

    png_bytes = _tiny_png()
    jpeg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF"
    gif_bytes = b"GIF89a\x01\x00\x01\x00\x00\x00\x00;"
    webp_bytes = b"RIFF\x12\x00\x00\x00WEBPVP8 \x00\x00"
    svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'

    assert media_routes._sniff_image_mime(png_bytes) == "image/png"
    assert media_routes._sniff_image_mime(jpeg_bytes) == "image/jpeg"
    assert media_routes._sniff_image_mime(gif_bytes) == "image/gif"
    assert media_routes._sniff_image_mime(webp_bytes) == "image/webp"
    assert media_routes._sniff_image_mime(svg_bytes) is None
    assert media_routes._sniff_image_mime(b"<html>hi</html>") is None
    assert media_routes._sniff_image_mime(b"") is None

    # 合法本地 PNG/WEBP 位于 media_root 内 -> 允许读取
    good_png = media_root / "media_ok.png"
    good_png.write_bytes(png_bytes)
    assert media_routes._read_local_preview_image(
        f"file:{good_png.resolve()}", media_root=media_root
    ) == (png_bytes, "image/png")

    # 扩展名伪装为 .png 但正文为 SVG -> 按魔数嗅探拒绝
    fake_svg = media_root / "evil.png"
    fake_svg.write_bytes(svg_bytes)
    assert (
        media_routes._read_local_preview_image(
            f"file:{fake_svg.resolve()}", media_root=media_root
        )
        is None
    )

    # 空文件 -> 拒绝
    empty_png = media_root / "empty.png"
    empty_png.write_bytes(b"")
    assert (
        media_routes._read_local_preview_image(
            f"file:{empty_png.resolve()}", media_root=media_root
        )
        is None
    )

    # 路径穿越到 media_root 外部的合法 PNG -> 拒绝
    outside_png = tmp_path / "secret.png"
    outside_png.write_bytes(png_bytes)
    traversal_ref = f"file:{media_root / '..' / 'secret.png'}"
    assert (
        media_routes._read_local_preview_image(traversal_ref, media_root=media_root)
        is None
    )

    # 外部 URL / 相对路径 / UNC / NUL / media_root 目录本身 -> 一律拒绝
    for bad_ref in (
        "https://example.invalid/pic.png",
        "http://127.0.0.1/pic.png",
        "pending:upload:abc",
        "file:relative.png",
        "file://server/share/a.png",
        "file:\\\\server\\share\\a.png",
        f"file:{good_png.resolve()}\x00.png",
        f"file:{media_root.resolve()}",
    ):
        assert (
            media_routes._read_local_preview_image(bad_ref, media_root=media_root)
            is None
        ), bad_ref


@pytest.mark.asyncio
async def test_media_preview_route_uniform_404_and_zero_ssrf_unit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    media_root = tmp_path / "media"
    media_root.mkdir(parents=True, exist_ok=True)
    png_bytes = _tiny_png()
    valid_file = media_root / "media_valid.png"
    valid_file.write_bytes(png_bytes)
    svg_file = media_root / "media_svg.svg"
    svg_file.write_bytes(b'<svg xmlns="http://www.w3.org/2000/svg"></svg>')

    evidence_table = {
        ("win_a", "media_valid"): SimpleNamespace(
            evidence_id="media_valid", kind="image", media_ref=f"file:{valid_file.resolve()}"
        ),
        ("win_a", "media_https"): SimpleNamespace(
            evidence_id="media_https",
            kind="image",
            media_ref="https://example.invalid/channel.png",
        ),
        ("win_a", "media_svg"): SimpleNamespace(
            evidence_id="media_svg", kind="image", media_ref=f"file:{svg_file.resolve()}"
        ),
        ("win_a", "media_video"): SimpleNamespace(
            evidence_id="media_video", kind="video", media_ref=f"file:{valid_file.resolve()}"
        ),
    }
    state = {"subject_id": "subj_owner", "role": "owner"}

    async def _fake_get_window(self, window_id: str, *, subject_id: str, recovery_owner: bool = False):
        if window_id not in {"win_a", "win_b"} or subject_id != "subj_owner":
            raise not_found("会话不存在")
        return SimpleNamespace(id=window_id, subject_id="subj_owner")

    async def _fake_evidence_get(self, evidence_id: str, *, window_id: str):
        return evidence_table.get((window_id, evidence_id))

    from ling.domains.media.service import MediaEvidenceService

    monkeypatch.setattr(ConversationService, "get_window", _fake_get_window)
    monkeypatch.setattr(MediaEvidenceService, "get", _fake_evidence_get)

    outbound_calls: list[str] = []
    real_async_send = httpx.AsyncClient.send

    async def _guard_async_send(self: httpx.AsyncClient, request: httpx.Request, *args, **kwargs):
        if request.url.host != "testserver":
            outbound_calls.append(str(request.url))
            pytest.fail(f"媒体预览绝不允许外呼 HTTP: {request.url}")
        return await real_async_send(self, request, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", _guard_async_send)

    app = FastAPI()
    register_error_handlers(app)
    app.include_router(media_routes.router, prefix="/v1")

    async def _override_auth() -> AuthContext:
        return AuthContext(
            user=UserView(
                id="usr_1",
                username="tester",
                display_name="Tester",
                role=state["role"],
                subject_id=state["subject_id"],
                must_change_password=False,
            ),
            token="tok",
            source="cookie",
        )

    async def _override_session():
        yield SimpleNamespace()

    def _override_settings():
        return SimpleNamespace(actor_id="actor_ling", data_dir=tmp_path)

    app.dependency_overrides[current_auth] = _override_auth
    app.dependency_overrides[get_session] = _override_session
    app.dependency_overrides[get_settings_dep] = _override_settings

    async with AsyncClient(transport=ASGITransport(app=app), base_url=WEB_ORIGIN) as client:
        r_ok = await client.get("/v1/sessions/win_a/media/media_valid/preview")
        assert r_ok.status_code == 200, r_ok.text
        assert r_ok.content == png_bytes
        assert r_ok.headers["content-type"].startswith("image/png")
        assert r_ok.headers.get("x-content-type-options") == "nosniff"
        assert r_ok.headers.get("cache-control") == "private, max-age=300"

        # 缺失 / 跨会话 / 非图片 / 外链 / SVG / 跨用户 均返回统一 404 文案
        r_missing = await client.get("/v1/sessions/win_a/media/media_missing/preview")
        assert r_missing.status_code == 404
        base_err = {
            k: v for k, v in r_missing.json()["error"].items() if k not in {"request_id", "trace_id"}
        }
        assert base_err["message"] == "媒体不存在"

        for url in (
            "/v1/sessions/win_b/media/media_valid/preview",
            "/v1/sessions/win_a/media/media_video/preview",
            "/v1/sessions/win_a/media/media_https/preview",
            "/v1/sessions/win_a/media/media_svg/preview",
        ):
            resp = await client.get(url)
            assert resp.status_code == 404, url
            err = {
                k: v for k, v in resp.json()["error"].items() if k not in {"request_id", "trace_id"}
            }
            assert err == base_err

        state["subject_id"] = "subj_other"
        state["role"] = "member"
        r_cross = await client.get("/v1/sessions/win_a/media/media_valid/preview")
        assert r_cross.status_code == 404
        cross_err = {
            k: v for k, v in r_cross.json()["error"].items() if k not in {"request_id", "trace_id"}
        }
        assert cross_err == base_err
        assert outbound_calls == []


def test_conversation_preview_formatting_and_session_record_mapping_unit() -> None:
    now = datetime.now(UTC)

    # _truncate_preview 折叠空白并限制长度
    assert _truncate_preview("  你好\n\t世界  ", 80) == "你好 世界"
    truncated = _truncate_preview("前" * 100, 80)
    assert len(truncated) == 80 and truncated.endswith("…")

    # _attachment_fallback_label 覆盖全部附件类型
    assert _attachment_fallback_label([{"kind": "sticker", "label": "开心"}]) == "[表情包:开心]"
    assert _attachment_fallback_label([{"kind": "image"}]) == "[图片]"
    assert _attachment_fallback_label([{"kind": "voice"}]) == "[语音]"
    assert _attachment_fallback_label([{"kind": "video"}]) == "[视频]"
    assert _attachment_fallback_label([{"kind": "file", "label": "a.pdf"}]) == "[文件:a.pdf]"

    # _message_preview_text 撤回脱敏 / 语音遮蔽 / 空文本附件兜底
    retracted_row = SimpleNamespace(
        retracted_at=now, recalled_at=None, output_modality="text", attachment_display=None, text="机密"
    )
    assert _message_preview_text(retracted_row, recalled_text="撤回了一条消息") == "撤回了一条消息"

    recalled_row = SimpleNamespace(
        retracted_at=None, recalled_at=now, output_modality="text", attachment_display=None, text="机密"
    )
    assert _message_preview_text(recalled_row, recalled_text="原消息已撤回") == "原消息已撤回"

    voice_row = SimpleNamespace(
        retracted_at=None, recalled_at=None, output_modality="voice", attachment_display=None, text="语音转写"
    )
    assert _message_preview_text(voice_row, recalled_text="撤回了一条消息") == "[语音]"

    attach_only_row = SimpleNamespace(
        retracted_at=None,
        recalled_at=None,
        output_modality="text",
        attachment_display=None,
        text="",
        attachments_json=[{"kind": "image", "evidence_id": "media_1"}],
    )
    assert _message_preview_text(attach_only_row, recalled_text="撤回了一条消息") == "[图片]"

    # ConversationService.to_session_record 注入 WindowSummary
    fake_win = SimpleNamespace(
        id="win_1",
        actor_id="actor_ling",
        subject_id="subj_1",
        recovery_owner_subject_id=None,
        title="工作台会话",
        created_at=now,
        updated_at=now,
        message_count=5,
        archived=False,
        onebot_receive_only=False,
        display_name_override=None,
        channel="web",
        platform_reference="",
        group_reply_max_parts=None,
        pinned_at=None,
        contact_unavailable_reason=None,
        last_message_at=None,
        last_read_sequence=2,
    )
    summary = WindowSummary(
        last_message_preview="最新一句",
        last_message_at=now,
        last_message_role="actor",
        latest_sequence=5,
        last_read_sequence=2,
        unread_count=3,
    )
    rec = ConversationService.to_session_record(fake_win, summary=summary)
    assert rec.last_message_preview == "最新一句"
    assert rec.last_message_role == "actor"
    assert rec.latest_sequence == 5
    assert rec.last_read_sequence == 2
    assert rec.unread_count == 3

    # MessageView.to_contract 携带 Phase 2 结构化字段并保留语音正文遮蔽
    mv = MessageView(
        message_id="msg_1",
        turn_id="turn_1",
        role="actor",
        text="语音脚本正文",
        output_modality="voice",
        state=TurnState.completed,
        created_at=now,
        sequence=5,
        origin=Origin.model_inference,
        error_code=None,
        model_label="test",
        reply_to_message_id="msg_0",
        reply_preview=ReplyPreview(message_id="msg_0", excerpt="原消息已撤回", recalled=True),
        attachments=(MessageAttachment(kind="image", evidence_id="media_1"),),
        reactions=(MessageReactionSummary(emoji="👍", count=2, reacted_by_me=True),),
    )
    participant_contract = mv.to_contract(operator=False)
    operator_contract = mv.to_contract(operator=True)
    assert participant_contract.text == ""
    assert operator_contract.text == "语音脚本正文"
    assert participant_contract.reply_preview == mv.reply_preview
    assert participant_contract.attachments == list(mv.attachments)
    assert participant_contract.reactions == list(mv.reactions)


@pytest.mark.asyncio
async def test_sessions_phase2_routes_wiring_unit() -> None:
    now = datetime.now(UTC)
    calls: list[tuple[str, dict]] = []
    auth_state = {"subject_id": "subj_owner", "role": "owner"}

    sample_view = MessageView(
        message_id="msg_hit",
        turn_id="turn_1",
        role="user",
        text="Alpine sunrise",
        state=TurnState.completed,
        created_at=now,
        sequence=3,
        origin=Origin.user_statement,
        error_code=None,
        model_label=None,
        reactions=(MessageReactionSummary(emoji="👍", count=2, reacted_by_me=True),),
    )

    class _FakeConversation:
        async def get_window(self, window_id: str, *, subject_id: str, recovery_owner: bool = False):
            calls.append(("get_window", {"window_id": window_id, "subject_id": subject_id, "recovery_owner": recovery_owner}))
            if window_id != "win_a" or subject_id != "subj_owner":
                raise not_found("会话不存在")
            return SimpleNamespace(id=window_id, channel="web", subject_id=subject_id)

        async def mark_window_read(
            self, window_id: str, *, subject_id: str, sequence: int, recovery_owner: bool = False
        ) -> tuple[int, int]:
            calls.append(("mark_window_read", {"window_id": window_id, "subject_id": subject_id, "sequence": sequence, "recovery_owner": recovery_owner}))
            if subject_id != "subj_owner":
                raise not_found("会话不存在")
            clamped = min(5, max(2, sequence))
            return clamped, max(0, 5 - clamped)

        async def list_messages(
            self, window_id: str, *, limit: int = 100, before_sequence: int | None = None,
            after_sequence: int | None = None, viewer_subject_id: str | None = None,
        ):
            calls.append(("list_messages", {"window_id": window_id, "viewer_subject_id": viewer_subject_id,
                                            "after_sequence": after_sequence}))
            return [sample_view]

        async def active_turn(self, window_id: str):
            return None

        async def search_messages(
            self,
            window_id: str,
            *,
            query: str,
            limit: int = 30,
            before_sequence: int | None = None,
            viewer_subject_id: str | None = None,
            operator: bool = False,
        ):
            calls.append(
                (
                    "search_messages",
                    {
                        "window_id": window_id,
                        "query": query,
                        "limit": limit,
                        "before_sequence": before_sequence,
                        "viewer_subject_id": viewer_subject_id,
                        "operator": operator,
                    },
                )
            )
            return [sample_view], True

        async def toggle_reaction(
            self,
            window_id: str,
            message_id: str,
            *,
            subject_id: str,
            emoji: str,
            recovery_owner: bool = False,
        ):
            calls.append(("toggle_reaction", {"window_id": window_id, "message_id": message_id, "subject_id": subject_id, "emoji": emoji}))
            if message_id == "msg_other_win":
                raise not_found("消息不存在")
            return [MessageReactionSummary(emoji=emoji, count=1, reacted_by_me=True)]

    app = FastAPI()
    register_error_handlers(app)
    app.include_router(sessions_routes.router, prefix="/v1")

    async def _override_auth() -> AuthContext:
        return AuthContext(
            user=UserView(
                id="usr_1",
                username="owner",
                display_name="Owner",
                role=auth_state["role"],
                subject_id=auth_state["subject_id"],
                must_change_password=False,
            ),
            token="tok",
            source="cookie",
        )

    app.dependency_overrides[current_auth] = _override_auth
    app.dependency_overrides[conversation_service] = lambda: _FakeConversation()

    async with AsyncClient(transport=ASGITransport(app=app), base_url=WEB_ORIGIN) as client:
        # POST /read
        r_read = await client.post("/v1/sessions/win_a/read", json={"sequence": 4})
        assert r_read.status_code == 200, r_read.text
        assert r_read.json() == {"session_id": "win_a", "last_read_sequence": 4, "unread_count": 1}

        r_read_bad = await client.post("/v1/sessions/win_a/read", json={"sequence": -5})
        assert r_read_bad.status_code == 422

        # GET /messages 透传 viewer_subject_id
        r_msgs = await client.get("/v1/sessions/win_a/messages", params={"after_sequence": 2})
        assert r_msgs.status_code == 200, r_msgs.text
        assert r_msgs.json()["messages"][0]["reactions"] == [
            {"emoji": "👍", "count": 2, "reacted_by_me": True}
        ]
        assert any(
            name == "list_messages" and payload["viewer_subject_id"] == "subj_owner"
            and payload["after_sequence"] == 2
            for name, payload in calls
        )

        # GET /messages/search
        r_search = await client.get(
            "/v1/sessions/win_a/messages/search",
            params={"q": "alpine", "limit": 2, "before_sequence": 10},
        )
        assert r_search.status_code == 200, r_search.text
        assert r_search.json()["has_more"] is True
        assert len(r_search.json()["messages"]) == 1
        assert any(
            name == "search_messages"
            and payload["query"] == "alpine"
            and payload["limit"] == 2
            and payload["before_sequence"] == 10
            and payload["viewer_subject_id"] == "subj_owner"
            and payload["operator"] is False
            for name, payload in calls
        )

        r_search_empty = await client.get(
            "/v1/sessions/win_a/messages/search", params={"q": ""}
        )
        assert r_search_empty.status_code == 422

        # POST /reactions
        r_rx = await client.post(
            "/v1/sessions/win_a/messages/msg_hit/reactions", json={"emoji": "❤️"}
        )
        assert r_rx.status_code == 200, r_rx.text
        assert r_rx.json() == {
            "message_id": "msg_hit",
            "reactions": [{"emoji": "❤️", "count": 1, "reacted_by_me": True}],
        }

        r_rx_404 = await client.post(
            "/v1/sessions/win_a/messages/msg_other_win/reactions", json={"emoji": "❤️"}
        )
        assert r_rx_404.status_code == 404

        r_rx_blank = await client.post(
            "/v1/sessions/win_a/messages/msg_hit/reactions", json={"emoji": "   "}
        )
        assert r_rx_blank.status_code == 422

        # 非管理员请求 view=operator -> 403；跨用户访问 -> 404
        auth_state["subject_id"] = "subj_other"
        auth_state["role"] = "member"
        r_op_403 = await client.get(
            "/v1/sessions/win_a/messages/search",
            params={"q": "alpine", "view": "operator"},
        )
        assert r_op_403.status_code == 403
        r_other_404 = await client.post("/v1/sessions/win_a/read", json={"sequence": 5})
        assert r_other_404.status_code == 404


# =========================================================================== #
# 3. 已读游标、未读计数与会话摘要预览（含撤回脱敏与跨用户 404）
# =========================================================================== #


@pytest.mark.asyncio
async def test_read_cursor_monotonic_clamp_recalled_preview_and_cross_user_404(
    phase2_env: Phase2Env,
) -> None:
    sid = await _create_session(phase2_env.owner_client, "已读测试")

    # 写入 4 条消息（第 4 条稍后撤回，以验证摘要脱敏）
    async with session_scope() as session:
        conv = ConversationService(session, actor_id=phase2_env.settings.actor_id)
        m1 = await conv.add_message(sid, role="user", text="第一条消息")
        m2 = await conv.add_message(sid, role="actor", text="第二条回复")
        m3 = await conv.add_message(sid, role="user", text="第三条" + "长" * 100)
        m4 = await conv.add_message(sid, role="user", text="机密内容不应泄露")
        assert [m1.sequence, m2.sequence, m3.sequence, m4.sequence] == [1, 2, 3, 4]

    # 初始未读：4 条未读，摘要展示最新非撤回正文
    r_list = await phase2_env.owner_client.get("/v1/sessions")
    assert r_list.status_code == 200, r_list.text
    rec = next(s for s in r_list.json()["sessions"] if s["session_id"] == sid)
    assert rec["latest_sequence"] == 4
    assert rec["last_read_sequence"] is None
    assert rec["unread_count"] == 4
    assert rec["last_message_preview"] == "机密内容不应泄露"

    # 推进已读到 2 -> unread=2
    r_read2 = await phase2_env.owner_client.post(
        f"/v1/sessions/{sid}/read", json={"sequence": 2}
    )
    assert r_read2.status_code == 200, r_read2.text
    assert r_read2.json() == {
        "session_id": sid,
        "last_read_sequence": 2,
        "unread_count": 2,
    }

    # 单调性：传更小的 sequence=1 绝不能回退游标
    r_read1 = await phase2_env.owner_client.post(
        f"/v1/sessions/{sid}/read", json={"sequence": 1}
    )
    assert r_read1.status_code == 200, r_read1.text
    assert r_read1.json()["last_read_sequence"] == 2
    assert r_read1.json()["unread_count"] == 2

    # 跨用户调用 /read 必须返回 404 且不能改动 owner 的已读游标
    r_other = await phase2_env.other_client.post(
        f"/v1/sessions/{sid}/read", json={"sequence": 4}
    )
    assert r_other.status_code == 404, r_other.text

    r_after_other = await phase2_env.owner_client.get(f"/v1/sessions/{sid}")
    assert r_after_other.status_code == 200
    assert r_after_other.json()["last_read_sequence"] == 2
    assert r_after_other.json()["unread_count"] == 2

    # 上限钳制：sequence=999 必须钳制到 latest_sequence=4，unread=0
    r_read_huge = await phase2_env.owner_client.post(
        f"/v1/sessions/{sid}/read", json={"sequence": 999}
    )
    assert r_read_huge.status_code == 200, r_read_huge.text
    assert r_read_huge.json() == {
        "session_id": sid,
        "last_read_sequence": 4,
        "unread_count": 0,
    }

    # 撤回最新消息（m4）：SessionRecord.last_message_preview 必须显示 "撤回了一条消息"，不泄露原文
    async with session_scope() as session:
        row4 = await session.get(Message, m4.message_id)
        assert row4 is not None
        row4.retracted_at = datetime.now(UTC)

    r_retracted = await phase2_env.owner_client.get(f"/v1/sessions/{sid}")
    assert r_retracted.status_code == 200, r_retracted.text
    assert r_retracted.json()["last_message_preview"] == "撤回了一条消息"
    assert "机密内容" not in (r_retracted.json()["last_message_preview"] or "")

    # 配对正向断言：再新增一条超长正常消息 -> 摘要截断 <= 80 字符且保留前文
    async with session_scope() as session:
        conv = ConversationService(session, actor_id=phase2_env.settings.actor_id)
        await conv.add_message(sid, role="actor", text="前缀可见_" + "字" * 120)

    r_long = await phase2_env.owner_client.get(f"/v1/sessions/{sid}")
    assert r_long.status_code == 200, r_long.text
    preview = r_long.json()["last_message_preview"]
    assert preview is not None
    assert preview.startswith("前缀可见_")
    assert len(preview) <= 80
    assert r_long.json()["unread_count"] == 1


# =========================================================================== #
# 4. 服务端消息搜索（大小写不敏感、分页、排除撤回、隔离、跨用户 404）
# =========================================================================== #


@pytest.mark.asyncio
async def test_server_side_message_search_pagination_retracted_and_isolation(
    phase2_env: Phase2Env,
) -> None:
    sid_a = await _create_session(phase2_env.owner_client, "搜索会话A")
    sid_b = await _create_session(phase2_env.owner_client, "搜索会话B")

    async with session_scope() as session:
        conv = ConversationService(session, actor_id=phase2_env.settings.actor_id)
        kept_ids: list[str] = []
        for _idx, text_val in enumerate(
            [
                "Alpine sunrise #1",
                "无关闲聊",
                "go alpine hiking #2",
                "ALPINE camp #3",
                "alpine tea #4",
                "Alpine moon #5",
            ],
            start=1,
        ):
            mv = await conv.add_message(sid_a, role="user", text=text_val)
            if "alpine" in text_val.lower():
                kept_ids.append(mv.message_id)

        # 同一关键词的已撤回消息（必须被排除）
        retracted = await conv.add_message(sid_a, role="user", text="ALPINE secret retracted")
        row_ret = await session.get(Message, retracted.message_id)
        assert row_ret is not None
        row_ret.retracted_at = datetime.now(UTC)

        # 另一会话的匹配消息（绝不能跨会话泄露）
        other_win_msg = await conv.add_message(sid_b, role="user", text="ALPINE in session B")

    # 分页抓取：5 条可见匹配，limit=2 -> 3 页（2, 2, 1），最新优先且无重复
    collected_ids: list[str] = []
    collected_seqs: list[int] = []

    p1 = await phase2_env.owner_client.get(
        f"/v1/sessions/{sid_a}/messages/search",
        params={"q": "AlPiNe", "limit": 2},
    )
    assert p1.status_code == 200, p1.text
    b1 = p1.json()
    assert b1["has_more"] is True
    assert len(b1["messages"]) == 2
    collected_ids.extend(m["message_id"] for m in b1["messages"])
    collected_seqs.extend(m["sequence"] for m in b1["messages"])

    p2 = await phase2_env.owner_client.get(
        f"/v1/sessions/{sid_a}/messages/search",
        params={"q": "AlPiNe", "limit": 2, "before_sequence": b1["messages"][-1]["sequence"]},
    )
    assert p2.status_code == 200, p2.text
    b2 = p2.json()
    assert b2["has_more"] is True
    assert len(b2["messages"]) == 2
    collected_ids.extend(m["message_id"] for m in b2["messages"])
    collected_seqs.extend(m["sequence"] for m in b2["messages"])

    p3 = await phase2_env.owner_client.get(
        f"/v1/sessions/{sid_a}/messages/search",
        params={"q": "AlPiNe", "limit": 2, "before_sequence": b2["messages"][-1]["sequence"]},
    )
    assert p3.status_code == 200, p3.text
    b3 = p3.json()
    assert b3["has_more"] is False
    assert len(b3["messages"]) == 1
    collected_ids.extend(m["message_id"] for m in b3["messages"])
    collected_seqs.extend(m["sequence"] for m in b3["messages"])

    assert collected_seqs == sorted(collected_seqs, reverse=True)
    assert len(collected_ids) == len(set(collected_ids)) == 5
    assert set(collected_ids) == set(kept_ids)
    assert retracted.message_id not in collected_ids
    assert other_win_msg.message_id not in collected_ids

    # 跨用户搜索必须返回 404
    r_other = await phase2_env.other_client.get(
        f"/v1/sessions/{sid_a}/messages/search",
        params={"q": "alpine"},
    )
    assert r_other.status_code == 404, r_other.text


# =========================================================================== #
# 5. 表情回应切换、多用户计数与 reacted_by_me、跨窗口/跨用户 404
# =========================================================================== #


@pytest.mark.asyncio
async def test_emoji_reactions_toggle_multi_user_and_404_guards(
    phase2_env: Phase2Env,
) -> None:
    sid_a = await _create_session(phase2_env.owner_client, "回应会话A")
    sid_b = await _create_session(phase2_env.owner_client, "回应会话B")

    async with session_scope() as session:
        conv = ConversationService(session, actor_id=phase2_env.settings.actor_id)
        msg_a = await conv.add_message(sid_a, role="actor", text="今晚看星星吗？")
        msg_b = await conv.add_message(sid_b, role="actor", text="另一个会话的消息")

    # 1) 添加回应
    r_add = await phase2_env.owner_client.post(
        f"/v1/sessions/{sid_a}/messages/{msg_a.message_id}/reactions",
        json={"emoji": "👍"},
    )
    assert r_add.status_code == 200, r_add.text
    assert r_add.json() == {
        "message_id": msg_a.message_id,
        "reactions": [{"emoji": "👍", "count": 1, "reacted_by_me": True}],
    }

    # 2) 多用户同一表情聚合 + 按 viewer_subject_id 区分 reacted_by_me（同库态正反配对）
    #    给窗口设 recovery_owner 或由 service 模拟另一成员（例如群窗口/共享查看者）回应
    async with session_scope() as session:
        win = await session.get(Window, sid_a)
        assert win is not None
        conv = ConversationService(session, actor_id=phase2_env.settings.actor_id)
        # 在同消息写入第二位用户的 "👍"（直接使用模型行模拟多参与者群回应）
        from ling.infra.models import MessageReaction

        session.add(
            MessageReaction(
                id=f"mrx_{uuid.uuid4().hex[:12]}",
                window_id=sid_a,
                message_id=msg_a.message_id,
                subject_id="subj_peer_2",
                emoji="👍",
            )
        )
        await session.flush()

        # 同一个数据库快照下：owner 视角 reacted_by_me=True，第三人视角 reacted_by_me=False
        view_owner = await conv.get_message(
            sid_a, msg_a.message_id, viewer_subject_id=phase2_env.owner_subject_id
        )
        view_third = await conv.get_message(
            sid_a, msg_a.message_id, viewer_subject_id="subj_unreacted_viewer"
        )
        assert view_owner is not None and view_third is not None
        assert view_owner.reactions == (
            MessageReactionSummary(emoji="👍", count=2, reacted_by_me=True),
        )
        assert view_third.reactions == (
            MessageReactionSummary(emoji="👍", count=2, reacted_by_me=False),
        )

    # 3) GET /v1/sessions/{sid}/messages 必须透传 viewer_subject_id 并返回准确计数
    r_msgs = await phase2_env.owner_client.get(f"/v1/sessions/{sid_a}/messages")
    assert r_msgs.status_code == 200, r_msgs.text
    target_msg = next(
        m for m in r_msgs.json()["messages"] if m["message_id"] == msg_a.message_id
    )
    assert target_msg["reactions"] == [{"emoji": "👍", "count": 2, "reacted_by_me": True}]

    # 4) 再次点击同一表情 -> 取消自己的回应（count 2 -> 1，reacted_by_me=False）
    r_remove = await phase2_env.owner_client.post(
        f"/v1/sessions/{sid_a}/messages/{msg_a.message_id}/reactions",
        json={"emoji": "👍"},
    )
    assert r_remove.status_code == 200, r_remove.text
    assert r_remove.json() == {
        "message_id": msg_a.message_id,
        "reactions": [{"emoji": "👍", "count": 1, "reacted_by_me": False}],
    }

    # 验证 GET /messages 也同步变成 reacted_by_me=False
    r_msgs_after = await phase2_env.owner_client.get(f"/v1/sessions/{sid_a}/messages")
    target_after = next(
        m for m in r_msgs_after.json()["messages"] if m["message_id"] == msg_a.message_id
    )
    assert target_after["reactions"] == [{"emoji": "👍", "count": 1, "reacted_by_me": False}]

    # 两个浏览器标签同时点同一个新表情，应顺序执行两次切换而不是触发唯一约束 500。
    reaction_url = f"/v1/sessions/{sid_a}/messages/{msg_a.message_id}/reactions"
    both = await asyncio.gather(
        phase2_env.owner_client.post(reaction_url, json={"emoji": "🎉"}),
        phase2_env.owner_client.post(reaction_url, json={"emoji": "🎉"}),
    )
    assert [response.status_code for response in both] == [200, 200]
    assert sorted(any(rx["emoji"] == "🎉" for rx in r.json()["reactions"]) for r in both) == [False, True]

    # 5) 跨窗口 message_id 必须 404
    r_cross_win = await phase2_env.owner_client.post(
        f"/v1/sessions/{sid_a}/messages/{msg_b.message_id}/reactions",
        json={"emoji": "❤️"},
    )
    assert r_cross_win.status_code == 404, r_cross_win.text

    # 6) 跨用户必须 404
    r_cross_user = await phase2_env.other_client.post(
        f"/v1/sessions/{sid_a}/messages/{msg_a.message_id}/reactions",
        json={"emoji": "❤️"},
    )
    assert r_cross_user.status_code == 404, r_cross_user.text

    # 7) 空/纯空白或超长 emoji 必须 422
    r_blank = await phase2_env.owner_client.post(
        f"/v1/sessions/{sid_a}/messages/{msg_a.message_id}/reactions",
        json={"emoji": "   "},
    )
    assert r_blank.status_code == 422
    r_long = await phase2_env.owner_client.post(
        f"/v1/sessions/{sid_a}/messages/{msg_a.message_id}/reactions",
        json={"emoji": "x" * 17},
    )
    assert r_long.status_code == 422


# =========================================================================== #
# 6. 媒体预览安全边界（本地图片合法返回 / 跨用户 / 跨会话 / 路径穿越 / 零外呼 / SVG拒绝）
# =========================================================================== #


@pytest.mark.asyncio
async def test_media_preview_security_boundaries_and_zero_ssrf(
    phase2_env: Phase2Env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _grant_media_consent(phase2_env.owner_client)
    sid_a = await _create_session(phase2_env.owner_client, "媒体会话A")
    sid_b = await _create_session(phase2_env.owner_client, "媒体会话B")

    png_bytes = _tiny_png()
    r_up = await phase2_env.owner_client.post(
        f"/v1/sessions/{sid_a}/media",
        files={"upload": ("photo.png", png_bytes, "image/png")},
    )
    assert r_up.status_code == 200, r_up.text
    eid_valid = r_up.json()["evidence_id"]

    # 正向：本用户 + 本会话 + 本地 file: PNG -> 200 + 正确 MIME + nosniff + private 缓存
    r_ok = await phase2_env.owner_client.get(
        f"/v1/sessions/{sid_a}/media/{eid_valid}/preview"
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.content == png_bytes
    assert r_ok.headers["content-type"].startswith("image/png")
    assert r_ok.headers.get("x-content-type-options") == "nosniff"
    assert "private" in (r_ok.headers.get("cache-control") or "")

    # 负向 1：跨用户 -> 404（且与不存在资源文案一致，不泄露存在性）
    r_missing = await phase2_env.owner_client.get(
        f"/v1/sessions/{sid_a}/media/media_nonexistent/preview"
    )
    assert r_missing.status_code == 404
    r_cross_user = await phase2_env.other_client.get(
        f"/v1/sessions/{sid_a}/media/{eid_valid}/preview"
    )
    assert r_cross_user.status_code == 404
    err_cross = {
        k: v
        for k, v in r_cross_user.json()["error"].items()
        if k not in {"request_id", "trace_id"}
    }
    err_miss = {
        k: v
        for k, v in r_missing.json()["error"].items()
        if k not in {"request_id", "trace_id"}
    }
    assert err_cross == err_miss

    # 负向 2：跨会话（eid_valid 属于 sid_a，但从 sid_b 请求）-> 404
    r_wrong_session = await phase2_env.owner_client.get(
        f"/v1/sessions/{sid_b}/media/{eid_valid}/preview"
    )
    assert r_wrong_session.status_code == 404

    # 构造 3 个恶意/入站 MediaEvidenceRow：路径穿越、外链 https://、SVG 文件
    outside_png = phase2_env.settings.data_dir / "outside_secret.png"
    outside_png.write_bytes(png_bytes)
    traversal_ref = f"file:{phase2_env.settings.data_dir / 'media' / '..' / 'outside_secret.png'}"

    svg_file = phase2_env.settings.data_dir / "media" / "evil_xss.svg"
    svg_file.parent.mkdir(parents=True, exist_ok=True)
    svg_file.write_bytes(b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>')

    eid_traversal = f"media_trav_{uuid.uuid4().hex[:8]}"
    eid_https = f"media_ext_{uuid.uuid4().hex[:8]}"
    eid_svg = f"media_svg_{uuid.uuid4().hex[:8]}"
    async with session_scope() as session:
        for eid, ref in (
            (eid_traversal, traversal_ref),
            (eid_https, "https://example.invalid/inbound-channel-pic.png"),
            (eid_svg, f"file:{svg_file.resolve()}"),
        ):
            session.add(
                MediaEvidenceRow(
                    id=eid,
                    actor_id=phase2_env.settings.actor_id,
                    subject_id=phase2_env.owner_subject_id,
                    window_id=sid_a,
                    kind="image",
                    media_ref=ref,
                    dedupe_key=f"dk_{eid}",
                )
            )

    # 负向 3：路径穿越（即便目标确实是合法 PNG 文件）-> 404
    r_trav = await phase2_env.owner_client.get(
        f"/v1/sessions/{sid_a}/media/{eid_traversal}/preview"
    )
    assert r_trav.status_code == 404

    # 负向 4：外部 https:// 渠道引用 -> 404 且严格零外呼 HTTP
    outbound_calls: list[object] = []
    real_async_send = httpx.AsyncClient.send

    async def _guard_async_send(self: httpx.AsyncClient, request: httpx.Request, *args, **kwargs):
        if request.url.host != "testserver":
            outbound_calls.append(str(request.url))
            pytest.fail(f"媒体预览绝不允许发起外呼 HTTP 请求: {request.url}")
        return await real_async_send(self, request, *args, **kwargs)

    def _guard_sync_send(self: httpx.Client, request: httpx.Request, *args, **kwargs):
        outbound_calls.append(str(request.url))
        pytest.fail(f"媒体预览绝不允许发起同步外呼 HTTP 请求: {request.url}")

    monkeypatch.setattr(httpx.AsyncClient, "send", _guard_async_send)
    monkeypatch.setattr(httpx.Client, "send", _guard_sync_send)

    r_ext = await phase2_env.owner_client.get(
        f"/v1/sessions/{sid_a}/media/{eid_https}/preview"
    )
    assert r_ext.status_code == 404
    assert outbound_calls == []

    # 负向 5：media_dir 内的 SVG（非允许图片魔数）-> 404，绝不以 SVG/HTML 返回
    r_svg = await phase2_env.owner_client.get(
        f"/v1/sessions/{sid_a}/media/{eid_svg}/preview"
    )
    assert r_svg.status_code == 404


# =========================================================================== #
# 7. 结构化回复 + 附件 + 表情包直发轮次提交
# =========================================================================== #


@pytest.mark.asyncio
async def test_structured_turn_submission_reply_attachments_and_sticker(
    phase2_env: Phase2Env,
) -> None:
    await _grant_media_consent(phase2_env.owner_client)
    sid_a = await _create_session(phase2_env.owner_client, "多模态发送A")
    sid_b = await _create_session(phase2_env.owner_client, "多模态发送B")

    # 1) 纯空 / 纯空白且无附件无表情包 -> 422
    for empty_text in ("", "   \n\t "):
        r_empty = await phase2_env.owner_client.post(
            f"/v1/sessions/{sid_a}/turns",
            json={"client_turn_id": f"ct_empty_{uuid.uuid4().hex[:6]}", "text": empty_text},
        )
        assert r_empty.status_code == 422, r_empty.text

    # 准备：上传一张图片到 sid_a、一张图片到 sid_b，并在 StickerStore 写入一个表情包
    r_up_a = await phase2_env.owner_client.post(
        f"/v1/sessions/{sid_a}/media",
        files={"upload": ("cat.png", _tiny_png(), "image/png")},
    )
    assert r_up_a.status_code == 200, r_up_a.text
    eid_a = r_up_a.json()["evidence_id"]
    alternate_png = _tiny_png((30, 80, 190))
    r_up_a_second = await phase2_env.owner_client.post(
        f"/v1/sessions/{sid_a}/media",
        files={"upload": ("second.png", alternate_png, "image/png")},
    )
    assert r_up_a_second.status_code == 200, r_up_a_second.text
    eid_a_second = r_up_a_second.json()["evidence_id"]
    assert eid_a_second != eid_a

    r_up_b = await phase2_env.owner_client.post(
        f"/v1/sessions/{sid_b}/media",
        files={"upload": ("other.png", _tiny_png(), "image/png")},
    )
    assert r_up_b.status_code == 200, r_up_b.text
    eid_b = r_up_b.json()["evidence_id"]

    sticker_store = StickerStore(phase2_env.settings.data_dir / "stickers.json")
    sticker = sticker_store.add_sticker("开心比耶", "happy", _tiny_png_data_url(), "image/png")

    # 2) 纯图片发送：按选择顺序保存多张图，重复 ID 不写入。
    r_img_turn = await phase2_env.owner_client.post(
        f"/v1/sessions/{sid_a}/turns",
        json={
            "client_turn_id": "ct_img_only_1",
            "text": "",
            "attachment_evidence_ids": [eid_a_second, eid_a, eid_a_second],
        },
    )
    assert r_img_turn.status_code == 200, r_img_turn.text
    img_events = _parse_sse(r_img_turn.text)
    started_img = next(data for ev, data in img_events if ev == "turn.started")
    img_user_msg = started_img["user_message"]
    assert img_user_msg["attachments"] == [
        {
            "kind": "image",
            "face_id": None,
            "segment_type": None,
            "evidence_id": image_id,
            "sticker_id": None,
            "preview_url": f"/v1/sessions/{sid_a}/media/{image_id}/preview",
            "label": "图片",
            "mime": "image/png",
            "description": None,
        }
        for image_id in [eid_a_second, eid_a]
    ]
    for item, expected_bytes in zip(img_user_msg["attachments"], [alternate_png, _tiny_png()], strict=True):
        preview = await phase2_env.owner_client.get(item["preview_url"])
        assert preview.status_code == 200 and preview.content == expected_bytes
    assert img_user_msg["text"].strip() != ""

    # 3) 纯表情包发送（text="" + sticker_id）
    r_sticker_turn = await phase2_env.owner_client.post(
        f"/v1/sessions/{sid_a}/turns",
        json={
            "client_turn_id": "ct_sticker_only_1",
            "text": "",
            "sticker_id": sticker.sticker_id,
        },
    )
    assert r_sticker_turn.status_code == 200, r_sticker_turn.text
    sticker_events = _parse_sse(r_sticker_turn.text)
    started_stk = next(data for ev, data in sticker_events if ev == "turn.started")
    stk_user_msg = started_stk["user_message"]
    assert len(stk_user_msg["attachments"]) == 1
    assert stk_user_msg["attachments"][0]["kind"] == "sticker"
    assert stk_user_msg["attachments"][0]["sticker_id"] == sticker.sticker_id
    assert stk_user_msg["attachments"][0]["label"] == "开心比耶"
    assert stk_user_msg["attachments"][0]["preview_url"] == sticker.image_url
    assert "开心比耶" in stk_user_msg["text"]

    # 4) 不存在的 sticker_id -> 404；跨会话 attachment_evidence_ids -> 404
    r_bad_stk = await phase2_env.owner_client.post(
        f"/v1/sessions/{sid_a}/turns",
        json={
            "client_turn_id": "ct_bad_stk",
            "text": "",
            "sticker_id": "stk_does_not_exist",
        },
    )
    assert r_bad_stk.status_code == 404, r_bad_stk.text

    r_cross_att = await phase2_env.owner_client.post(
        f"/v1/sessions/{sid_a}/turns",
        json={
            "client_turn_id": "ct_cross_att",
            "text": "",
            "attachment_evidence_ids": [eid_b],
        },
    )
    assert r_cross_att.status_code == 404, r_cross_att.text

    # 5) 结构化引用回复：seed 原消息，发引用轮次 -> 返回 reply_preview；撤回原消息后脱敏为 "原消息已撤回"
    async with session_scope() as session:
        conv = ConversationService(session, actor_id=phase2_env.settings.actor_id)
        origin_a = await conv.add_message(sid_a, role="user", text="原消息：今天去喝拿铁")
        origin_b = await conv.add_message(sid_b, role="user", text="B会话原消息")

    # 跨会话 reply_to_message_id -> 404
    r_cross_reply = await phase2_env.owner_client.post(
        f"/v1/sessions/{sid_a}/turns",
        json={
            "client_turn_id": "ct_cross_reply",
            "text": "跨会话引用",
            "reply_to_message_id": origin_b.message_id,
        },
    )
    assert r_cross_reply.status_code == 404, r_cross_reply.text

    # 同会话合法引用
    r_reply_turn = await phase2_env.owner_client.post(
        f"/v1/sessions/{sid_a}/turns",
        json={
            "client_turn_id": "ct_valid_reply",
            "text": "好呀一起去",
            "reply_to_message_id": origin_a.message_id,
        },
    )
    assert r_reply_turn.status_code == 200, r_reply_turn.text
    reply_events = _parse_sse(r_reply_turn.text)
    started_reply = next(data for ev, data in reply_events if ev == "turn.started")
    reply_msg_id = started_reply["user_message"]["message_id"]
    assert started_reply["user_message"]["reply_to_message_id"] == origin_a.message_id
    assert started_reply["user_message"]["reply_preview"]["message_id"] == origin_a.message_id
    assert started_reply["user_message"]["reply_preview"]["recalled"] is False
    assert "拿铁" in started_reply["user_message"]["reply_preview"]["excerpt"]

    # 历史接口同样带出 attachments 与 reply_preview
    r_hist = await phase2_env.owner_client.get(f"/v1/sessions/{sid_a}/messages")
    assert r_hist.status_code == 200, r_hist.text
    hist_by_id = {m["message_id"]: m for m in r_hist.json()["messages"]}
    assert [
        attachment["evidence_id"]
        for attachment in hist_by_id[img_user_msg["message_id"]]["attachments"]
    ] == [eid_a_second, eid_a]
    assert hist_by_id[stk_user_msg["message_id"]]["attachments"][0]["sticker_id"] == sticker.sticker_id
    assert hist_by_id[reply_msg_id]["reply_preview"]["recalled"] is False
    assert "拿铁" in hist_by_id[reply_msg_id]["reply_preview"]["excerpt"]

    # 撤回被引用的原消息 -> reply_preview.recalled=True 且 excerpt 强制脱敏为 "原消息已撤回"
    async with session_scope() as session:
        origin_row = await session.get(Message, origin_a.message_id)
        assert origin_row is not None
        origin_row.retracted_at = datetime.now(UTC)

    r_hist_recalled = await phase2_env.owner_client.get(f"/v1/sessions/{sid_a}/messages")
    assert r_hist_recalled.status_code == 200, r_hist_recalled.text
    reply_after = next(
        m for m in r_hist_recalled.json()["messages"] if m["message_id"] == reply_msg_id
    )
    assert reply_after["reply_preview"]["message_id"] == origin_a.message_id
    assert reply_after["reply_preview"]["recalled"] is True
    assert reply_after["reply_preview"]["excerpt"] == "原消息已撤回"
    assert "拿铁" not in reply_after["reply_preview"]["excerpt"]

    # The new attachment list must not bring media back into a recalled message.
    async with session_scope() as session:
        image_row = await session.get(Message, img_user_msg["message_id"])
        assert image_row is not None
        image_row.retracted_at = datetime.now(UTC)
    recalled_image_history = await phase2_env.owner_client.get(f"/v1/sessions/{sid_a}/messages")
    recalled_image = next(
        m for m in recalled_image_history.json()["messages"]
        if m["message_id"] == img_user_msg["message_id"]
    )
    assert recalled_image["attachments"] == []


@pytest.mark.asyncio
async def test_reply_previews_preserve_voice_and_hidden_content_boundaries(
    phase2_env: Phase2Env,
) -> None:
    client = phase2_env.owner_client
    sid = await _create_session(client, "引用可见性")
    async with session_scope() as session:
        conv = ConversationService(session, actor_id=phase2_env.settings.actor_id)
        voice = await conv.add_message(sid, role="actor", text="仅后台可见的语音正文")
        voice_row = await session.get(Message, voice.message_id)
        assert voice_row is not None
        voice_row.output_modality = "voice"
        voice_reply = await conv.add_message(
            sid, role="user", text="可见回复", reply_to_message_id=voice.message_id,
        )
        hidden = await conv.add_message(sid, role="user", text="不应复制到新摘要的正文")
        hidden_row = await session.get(Message, hidden.message_id)
        assert hidden_row is not None
        hidden_row.memory_hidden_at = datetime.now(UTC)
        hidden_reply = await conv.add_message(
            sid, role="user", text="第二条可见回复", reply_to_message_id=hidden.message_id,
        )

    for path, params in (("messages", {"limit": 1}), ("messages/search", {"q": "可见回复"})):
        response = await client.get(f"/v1/sessions/{sid}/{path}", params=params)
        assert response.status_code == 200, response.text
        messages = {m["message_id"]: m for m in response.json()["messages"]}
        assert messages[hidden_reply.message_id]["reply_preview"] is None
        assert "不应复制到新摘要的正文" not in response.text

    response = await client.get(f"/v1/sessions/{sid}/messages", params={"limit": 4})
    assert response.status_code == 200
    messages = {m["message_id"]: m for m in response.json()["messages"]}
    assert messages[voice.message_id]["text"] == ""
    assert messages[voice_reply.message_id]["reply_preview"]["excerpt"] == "[语音]"
    assert "仅后台可见的语音正文" not in response.text

    operator = await client.get(f"/v1/sessions/{sid}/messages", params={"view": "operator"})
    assert operator.status_code == 200
    operator_messages = {m["message_id"]: m for m in operator.json()["messages"]}
    assert operator_messages[voice.message_id]["text"] == "仅后台可见的语音正文"
    assert operator_messages[voice_reply.message_id]["reply_preview"]["excerpt"] == "[语音]"

    latest_window = await _create_session(client, "不扩散隐藏内容")
    async with session_scope() as session:
        conv = ConversationService(session, actor_id=phase2_env.settings.actor_id)
        newest = await conv.add_message(latest_window, role="user", text="不要显示在列表里")
        newest_row = await session.get(Message, newest.message_id)
        assert newest_row is not None
        newest_row.memory_hidden_at = datetime.now(UTC)
    listed = await client.get("/v1/sessions")
    summary = next(item for item in listed.json()["sessions"] if item["session_id"] == latest_window)
    assert summary["last_message_preview"] is None
    assert "不要显示在列表里" not in listed.text


@pytest.mark.asyncio
async def test_receive_only_archive_cannot_upload_or_react(phase2_env: Phase2Env) -> None:
    client = phase2_env.owner_client
    await _grant_media_consent(client)
    sid = "win_fixture_archive"
    async with session_scope() as session:
        session.add(Window(
            id=sid, actor_id=phase2_env.settings.actor_id,
            persona_id=phase2_env.settings.persona_id, subject_id=f"qrecwin:{sid}",
            recovery_owner_subject_id=phase2_env.owner_subject_id, channel="onebot",
            visibility="admin_only", origin_status="unknown",
            connector_window_ref="recovery/fixture-route/fixture-event",
        ))
        await session.flush()
        row = Message(
            id="msg_fixture_archive", window_id=sid, role="user", text="只读档案样本",
            recovery_record_only=True, state=TurnState.stopped.value, sequence=1,
        )
        session.add(row)
    response = await client.get(f"/v1/sessions/{sid}/messages")
    assert response.status_code == 200 and "只读档案样本" in response.text
    reaction = await client.post(
        f"/v1/sessions/{sid}/messages/msg_fixture_archive/reactions", json={"emoji": "👍"},
    )
    assert reaction.status_code == 409, reaction.text
    upload = await client.post(
        f"/v1/sessions/{sid}/media", files={"upload": ("archive.png", _tiny_png(), "image/png")},
    )
    assert upload.status_code == 404, upload.text
    outsider = await phase2_env.other_client.post(
        f"/v1/sessions/{sid}/messages/msg_fixture_archive/reactions", json={"emoji": "👍"},
    )
    assert outsider.status_code == 404, outsider.text
