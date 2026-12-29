"""账号拆分和有来源的记忆归位共用调用方的事务。"""

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.identity.service import IdentityService
from ling.domains.memory.service import restore_account_memories

logger = logging.getLogger(__name__)


async def unmerge_subject(session: AsyncSession, source_id: str) -> dict:
    detached = await IdentityService(session).detach_subject(source_id)
    if detached is None:
        return {"source_id": source_id, "restored_memories": 0}

    restored = await restore_account_memories(
        session, subject_id=source_id, source_accounts=list(detached.source_accounts),
        previous=detached.previous, claimed=detached.claimed,
    )
    logger.info(
        "拆分 subject：%s（从 %s 拆出，归位 %d 条记忆）", source_id, detached.previous, restored,
    )
    return {
        "source_id": source_id,
        "was_merged_into": detached.previous,
        "restored_memories": restored,
    }
