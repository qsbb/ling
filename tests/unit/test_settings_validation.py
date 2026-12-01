"""设置校验规则的纯单元测试（不依赖数据库）。"""

from __future__ import annotations

from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.security import SecretBox
from ling.settings.service import ConfigService


def _service() -> ConfigService:
    # validate_payload 不访问数据库与 SecretBox，传占位对象即可。
    return ConfigService(
        cast(AsyncSession, None),
        cast(SecretBox, None),
        test_mode_default=True,
        persona_id="persona_ling",
    )


@pytest.mark.asyncio
async def test_validate_payload_warns_when_reply_when_available_without_inbound_merge() -> None:
    """reply_when_available=True 且 inbound_merge_enabled=False 时必须给出明确校验提示。"""
    service = _service()
    issues = await service.validate_payload(
        {
            "test_mode": True,
            "providers": [],
            "profiles": [],
            "dialogue": {
                "inbound_merge_enabled": False,
                "reply_when_available": True,
            },
        }
    )
    matched = [i for i in issues if i.field == "dialogue.reply_when_available"]
    assert len(matched) == 1
    assert matched[0].severity == "warning"
    assert not matched[0].blocking
    assert "连发合并" in matched[0].message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "dialogue",
    [
        {"inbound_merge_enabled": True, "reply_when_available": True},
        {"inbound_merge_enabled": True, "reply_when_available": False},
        {"inbound_merge_enabled": False, "reply_when_available": False},
        {},
    ],
)
async def test_validate_payload_accepts_consistent_dialogue_merge_flags(
    dialogue: dict[str, bool],
) -> None:
    """合法组合不产生 dialogue.reply_when_available 校验问题。"""
    service = _service()
    issues = await service.validate_payload(
        {
            "test_mode": True,
            "providers": [],
            "profiles": [],
            "dialogue": dialogue,
        }
    )
    assert [i for i in issues if i.field == "dialogue.reply_when_available"] == []
