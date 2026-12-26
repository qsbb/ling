"""What the current reader can still preview before the next delivery tick."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.delivery_keys import digest, target_fingerprint
from ling.domains.proactive.binding import snapshot_metadata
from ling.domains.proactive.service import OpportunityView, ProactivityService
from ling.domains.proactive.sources import private_followup
from ling.infra.models import ProactiveDraftBinding, ProactiveOpportunity, Window, utcnow
from ling.kernel.continuity_sharing import share_evidence
from ling.kernel.intent_handoff import speech_source_available
from ling.kernel.proactive.dispatch import draft_turn_current, same_draft_persona
from ling.settings.window_policy import runtime_window_snapshot

if TYPE_CHECKING:
    from ling.settings.service import ConfigService

logger = logging.getLogger(__name__)


async def _visible(db: AsyncSession, row: ProactiveOpportunity, config: ConfigService) -> bool:
    now = utcnow()
    if row.related_memory_id and not await share_evidence(db, row, now=now):
        return False
    if not private_followup(row):
        return True
    # A read may hide an obsolete draft, but never retires the wish or claims delivery.
    if not await speech_source_available(db, row, now=now, retire_invalid=False):
        return False
    if row.draft_text is None:
        return True
    binding = await db.get(ProactiveDraftBinding, row.id)
    if binding is None:
        # Direct drafts were checked against the original turn by speech_source_available.
        return True
    snapshot = binding.snapshot
    if (binding.state != "ready" or binding.target_window_id != row.target_window_id
            or not isinstance(snapshot, dict)):
        return False
    window = await db.get(Window, row.target_window_id)
    if not window or target_fingerprint(window) != snapshot.get("target_fingerprint"):
        return False
    if snapshot.get("turn_id") and (
        snapshot.get("account_digest") != digest(window.platform_account_ref)
        or not await draft_turn_current(db, row, window, snapshot)
    ):
        return False
    current = snapshot_metadata(await runtime_window_snapshot(config, window.id))
    return same_draft_persona(snapshot, current)


async def pending_previews(
    db: AsyncSession, service: ProactivityService, subject_id: str, config: ConfigService, *, operator: bool,
) -> list[OpportunityView]:
    async def source_visible(row: ProactiveOpportunity) -> bool:
        try:
            return await _visible(db, row, config)
        except Exception:  # noqa: BLE001 - a failed check is no evidence for displaying a draft.
            logger.info("暂时无法核实主动联系的草稿来源")
            return False

    return await service.pending(subject_id, source_visible=source_visible, operator=operator)
