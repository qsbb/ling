"""S1 单元测试：知识库与世界书（Knowledge & Lorebook）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from ling.api.routes.manage import (
    KnowledgeCreateRequest,
    KnowledgeImportRequest,
    KnowledgeUpdateRequest,
)
from ling.domains.knowledge.service import (
    DEFAULT_TTL_HOURS,
    KnowledgeService,
    split_document_chunks,
)
from ling.infra.models import KnowledgeItem

# ------------------------------------------------------------------ split_document_chunks


class TestSplitDocumentChunks:
    def test_empty_and_whitespace_content(self) -> None:
        assert split_document_chunks("world.md", "") == []
        assert split_document_chunks("world.md", "   \n\t\n  ") == []
        assert split_document_chunks("world.md", "# 只有标题\n\n## 没有正文\n") == []

    def test_markdown_multilevel_headings(self) -> None:
        md = (
            "# 艾尔大陆\n\n"
            "大陆被双月环绕。\n\n"
            "## 阵营\n\n"
            "### 银塔学院\n"
            "银塔学院研究星象与以太。\n\n"
            "学院位于北境雪原。\n\n"
            "## 地理\n"
            "南境是常年雾气弥漫的沼泽。\n"
        )
        chunks = split_document_chunks("lorebook.md", md)
        assert chunks == [
            ("艾尔大陆", "大陆被双月环绕。"),
            ("艾尔大陆 / 阵营 / 银塔学院", "银塔学院研究星象与以太。"),
            ("艾尔大陆 / 阵营 / 银塔学院", "学院位于北境雪原。"),
            ("艾尔大陆 / 地理", "南境是常年雾气弥漫的沼泽。"),
        ]
        # 确定性验证
        assert split_document_chunks("lorebook.md", md) == chunks

    def test_plain_text_paragraphs_use_filename_stem(self) -> None:
        txt = "第一段设定内容。\r\n\r\n第二段设定内容。\n\n\n第三段设定内容。"
        chunks = split_document_chunks("docs/设定集.txt", txt)
        assert chunks == [
            ("设定集", "第一段设定内容。"),
            ("设定集", "第二段设定内容。"),
            ("设定集", "第三段设定内容。"),
        ]

    def test_oversized_paragraph_splits_safely(self) -> None:
        # 句末标点切分
        sentences = "".join(f"这是第{i}句世界观设定。" for i in range(20))
        chunks = split_document_chunks("long.txt", sentences, max_chunk_chars=50)
        assert len(chunks) > 1
        assert all(1 <= len(claim) <= 50 for _, claim in chunks)
        assert "".join(claim.replace("\n", "") for _, claim in chunks) == sentences

        # 无标点长串硬切
        raw = "A" * 125
        hard_chunks = split_document_chunks("raw.txt", raw, max_chunk_chars=50)
        assert [len(c) for _, c in hard_chunks] == [50, 50, 25]
        assert "".join(c for _, c in hard_chunks) == raw

    def test_max_chunks_cap(self) -> None:
        content = "\n\n".join(f"段落 {i}" for i in range(60))
        chunks = split_document_chunks("many.txt", content, max_chunks=12)
        assert len(chunks) == 12
        assert chunks[0] == ("many", "段落 0")
        assert chunks[-1] == ("many", "段落 11")
        assert split_document_chunks("many.txt", content, max_chunks=0) == []


# ------------------------------------------------------------------ Pydantic 请求模型


class TestKnowledgeRequestSchemas:
    def test_create_request_defaults_and_boundaries(self) -> None:
        req = KnowledgeCreateRequest(topic="世界观", claim="双月纪元始于三千年前")
        assert req.source_kind == "user_statement"
        assert req.source_url is None
        assert req.ttl_hours is None
        assert req.visibility == "subject_private"

        req_full = KnowledgeCreateRequest(
            topic="T" * 160,
            claim="C" * 4000,
            source_url="https://example.com/wiki",
            source_kind="verified_source",
            ttl_hours=87600,
            visibility="public",
        )
        assert req_full.ttl_hours == 87600
        assert req_full.visibility == "public"

    def test_create_request_extra_forbid_and_invalid_bounds(self) -> None:
        with pytest.raises(ValidationError):
            KnowledgeCreateRequest(topic="t", claim="c", unknown_field="x")  # type: ignore[call-arg]
        with pytest.raises(ValidationError):
            KnowledgeCreateRequest(topic="", claim="c")
        with pytest.raises(ValidationError):
            KnowledgeCreateRequest(topic="t" * 161, claim="c")
        with pytest.raises(ValidationError):
            KnowledgeCreateRequest(topic="t", claim="")
        with pytest.raises(ValidationError):
            KnowledgeCreateRequest(topic="t", claim="c" * 4001)
        with pytest.raises(ValidationError):
            KnowledgeCreateRequest(topic="t", claim="c", ttl_hours=0)
        with pytest.raises(ValidationError):
            KnowledgeCreateRequest(topic="t", claim="c", ttl_hours=87601)
        with pytest.raises(ValidationError):
            KnowledgeCreateRequest(topic="t", claim="c", source_kind="model_guess")  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            KnowledgeCreateRequest(topic="t", claim="c", visibility="group_scope")  # type: ignore[arg-type]

    def test_import_request_extra_forbid_and_boundaries(self) -> None:
        req = KnowledgeImportRequest(filename="lore.md", content="# 标题\n正文")
        assert req.ttl_hours is None
        assert req.visibility == "subject_private"

        with pytest.raises(ValidationError):
            KnowledgeImportRequest(filename="lore.md", content="ok", extra_key=1)  # type: ignore[call-arg]
        with pytest.raises(ValidationError):
            KnowledgeImportRequest(filename="", content="ok")
        with pytest.raises(ValidationError):
            KnowledgeImportRequest(filename="f" * 201, content="ok")
        with pytest.raises(ValidationError):
            KnowledgeImportRequest(filename="lore.md", content="")
        with pytest.raises(ValidationError):
            KnowledgeImportRequest(filename="lore.md", content="x" * 200001)
        with pytest.raises(ValidationError):
            KnowledgeImportRequest(filename="lore.md", content="ok", ttl_hours=0)
        with pytest.raises(ValidationError):
            KnowledgeImportRequest(filename="lore.md", content="ok", ttl_hours=87601)

    def test_update_request_extra_forbid_and_ttl_sentinel(self) -> None:
        # 省略 ttl_hours 时不在 model_fields_set 中
        req_omit = KnowledgeUpdateRequest(topic="新标题")
        assert "ttl_hours" not in req_omit.model_fields_set

        # 显式传 ttl_hours=None 时在 model_fields_set 中（语义：设为永久有效）
        req_clear = KnowledgeUpdateRequest(ttl_hours=None)
        assert "ttl_hours" in req_clear.model_fields_set
        assert req_clear.ttl_hours is None

        with pytest.raises(ValidationError):
            KnowledgeUpdateRequest(topic="ok", unexpected=True)  # type: ignore[call-arg]
        with pytest.raises(ValidationError):
            KnowledgeUpdateRequest(topic="t" * 161)
        with pytest.raises(ValidationError):
            KnowledgeUpdateRequest(ttl_hours=0)
        with pytest.raises(ValidationError):
            KnowledgeUpdateRequest(visibility="invalid")  # type: ignore[arg-type]


# ------------------------------------------------------------------ ttl_hours=None 永久有效语义


class _FakeSession:
    def __init__(self, scalar_result: Any = None) -> None:
        self.added: list[Any] = []
        self.deleted: list[Any] = []
        self.flushed = 0
        self._scalar_result = scalar_result

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        self.flushed += 1

    async def scalar(self, _stmt: Any) -> Any:
        return self._scalar_result

    async def delete(self, obj: Any) -> None:
        self.deleted.append(obj)


class TestPermanentTtlSemantics:
    @pytest.mark.asyncio
    async def test_add_with_ttl_none_sets_valid_until_none(self) -> None:
        session = _FakeSession()
        service = KnowledgeService(session)  # type: ignore[arg-type]

        view = await service.add(
            topic="世界书",
            claim="北境永冬持续六个月。",
            source_url=None,
            source_kind="user_statement",
            ttl_hours=None,
            owner_subject_id="subj_1",
            visibility="subject_private",
        )
        assert view.valid_until is None
        assert view.expired is False
        assert len(session.added) == 1
        row: KnowledgeItem = session.added[0]
        assert row.valid_until is None
        assert row.owner_subject_id == "subj_1"
        assert row.visibility == "subject_private"

    @pytest.mark.asyncio
    async def test_add_with_positive_ttl_computes_valid_until(self) -> None:
        session = _FakeSession()
        service = KnowledgeService(session)  # type: ignore[arg-type]

        view_default = await service.add(
            topic="天气",
            claim="今天多云。",
            source_url=None,
            source_kind="user_statement",
        )
        assert view_default.valid_until == view_default.observed_at + timedelta(hours=DEFAULT_TTL_HOURS)
        assert view_default.expired is False

        view_custom = await service.add(
            topic="活动",
            claim="晚八点集合。",
            source_url=None,
            source_kind="user_statement",
            ttl_hours=48,
        )
        assert view_custom.valid_until == view_custom.observed_at + timedelta(hours=48)
        assert view_custom.expired is False

    @pytest.mark.asyncio
    async def test_update_item_ttl_unset_vs_none_vs_positive(self) -> None:
        now = datetime.now(UTC)
        original_expiry = now + timedelta(hours=12)
        row = KnowledgeItem(
            id="kn_1",
            topic="旧主题",
            claim="旧内容",
            source_url=None,
            source_kind="user_statement",
            observed_at=now,
            valid_until=original_expiry,
            confidence=0.6,
            owner_subject_id="subj_1",
            visibility="subject_private",
        )
        session = _FakeSession(scalar_result=row)
        service = KnowledgeService(session)  # type: ignore[arg-type]

        # 省略 ttl_hours 不改变原 valid_until
        v1 = await service.update_item("kn_1", owner_subject_id="subj_1", topic="新主题")
        assert v1 is not None
        assert v1.topic == "新主题"
        assert v1.valid_until == original_expiry

        # ttl_hours=None 清空为永久有效
        v2 = await service.update_item("kn_1", owner_subject_id="subj_1", ttl_hours=None)
        assert v2 is not None
        assert v2.valid_until is None
        assert v2.expired is False

        # ttl_hours=72 重新设置有效期
        v3 = await service.update_item("kn_1", owner_subject_id="subj_1", ttl_hours=72)
        assert v3 is not None
        assert v3.valid_until is not None
        assert v3.valid_until > now + timedelta(hours=71)

    @pytest.mark.asyncio
    async def test_import_document_writes_permanent_user_statements(self) -> None:
        session = _FakeSession()
        service = KnowledgeService(session)  # type: ignore[arg-type]

        views = await service.import_document(
            owner_subject_id="subj_1",
            filename="lore.md",
            content="# 角色档案\n\n主角擅长星象学。\n\n## 道具\n\n怀表可倒流三秒。",
            ttl_hours=None,
            visibility="public",
        )
        assert len(views) == 2
        assert all(v.source_kind == "user_statement" for v in views)
        assert all(v.valid_until is None and not v.expired for v in views)
        assert views[0].topic == "角色档案"
        assert views[1].topic == "角色档案 / 道具"
