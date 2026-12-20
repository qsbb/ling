"""Accept expiring media descriptions as window-bound observations, never as user claims."""

from typing import Literal

from ling.contracts.v1 import MemoryProposal, Origin, Visibility
from ling.domains.memory.service import SEDIMENT_SLOT, MemoryService
from ling.ports.media_observation import MediaObservation


def _summary(item: MediaObservation) -> str:
    if item.kind == "video":
        label = "之前看过的视频预览" if item.video_preview_verified else "已有视频描述"
    else:
        kind = {"image": "图片", "audio": "语音", "emoji": "表情"}.get(item.kind, "东西")
        label = f"之前看过一个{kind}"
    return f"{label}（{item.created_at.date().isoformat()}）：{item.description.strip()}"


async def accept_media_observation(
    service: MemoryService,
    item: MediaObservation,
) -> Literal["written", "already", "skipped"]:
    """An existing record, even a tombstone, owns its original deduplication key."""
    if not item.source_event_id or item.description_origin == Origin.model_inference.value:
        return "skipped"
    key = f"media:{item.evidence_id}"
    if await service.already_proposed(turn_id=key, slot=SEDIMENT_SLOT):
        return "already"
    memory_id = await service.propose(
        MemoryProposal(
            proposal_id=f"media_sediment:{item.evidence_id}",
            kind="assertion",
            text=_summary(item),
            origin=Origin.external_observation,
            source_event_ids=[item.source_event_id],
            visibility=Visibility.window_private,
            confidence=0.6,
        ),
        subject_id=item.subject_id,
        source_window_id=item.window_id,
        source_visibility=item.visibility,
        turn_id=key,
        slot=SEDIMENT_SLOT,
        value=item.evidence_id,
    )
    return "written" if memory_id is not None else "skipped"
