"""验证 confirm_recall_proposal 使用 OwnerWriteAction 守卫。"""

from __future__ import annotations

from typing import get_args, get_type_hints

from fastapi.params import Depends

from ling.api.guards import OwnerWriteGuard
from ling.api.routes.recall import confirm_recall_proposal


def test_confirm_recall_proposal_uses_owner_write_action() -> None:
    """confirm_recall_proposal 必须通过 OwnerWriteAction 校验 owner 角色与同源策略。"""
    hints = get_type_hints(confirm_recall_proposal, include_extras=True)
    auth_hint = hints["auth"]
    metadata = get_args(auth_hint)[1:]
    guards = [
        item.dependency
        for item in metadata
        if isinstance(item, Depends) and isinstance(item.dependency, OwnerWriteGuard)
    ]
    assert len(guards) == 1
    assert guards[0].content_type is None
