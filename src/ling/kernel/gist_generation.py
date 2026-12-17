"""Generate an evidence-backed proposal from an authorized, immutable observation."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from ling.domains.memory.gist_proposal import (
    COMPACT,
    PROMPT,
    REPAIR,
    IncompleteEvidence,
    Proposal,
    compact_part,
    needs_compaction,
    validate_proposal,
)
from ling.kernel import behavior
from ling.kernel.gist_metrics import GistAttempt
from ling.models.router import ModelRouter
from ling.ports.config import EffectiveConfig


async def generate(
    router: ModelRouter, cfg: EffectiveConfig, observation: dict, *,
    recheck: Callable[[], Awaitable[None]], attempt: GistAttempt,
) -> Proposal:
    inputs = {m["id"]: m["text"] for m in observation["messages"]}
    previous = {e["id"] for e in observation["previous"]}
    attempt.begin("propose")
    output = await behavior.request_behavior(
        router, cfg, profile="memory.extract", prompt=PROMPT, observation=observation,
        require_stop=True, allow_fallback=False, limit=8192, timeout=60, recheck_authorization=recheck,
        observe=attempt.observe, on_failure=attempt.failed,
    )
    try:
        try:
            proposal = validate_proposal(output, inputs, previous, before_compaction=True)
        except IncompleteEvidence as gap:
            await recheck()
            attempt.begin("repair")
            fixed = await behavior.request_behavior(
                router, cfg, profile="memory.extract", prompt=REPAIR,
                observation={"messages": observation["messages"], "parts": [p.model_dump() for p in gap.parts]},
                limit=4096, timeout=40, require_stop=True, allow_fallback=False,
                observe=attempt.observe, on_failure=attempt.failed, recheck_authorization=recheck,
            )
            proposal = gap.corrected(fixed, inputs, previous)
        events = []
        for event in proposal.events:
            if needs_compaction(event, inputs):
                # One candidate per request. A compact response cannot clear the recent topic
                # or silently take credit for a different event in the same slice.
                await recheck()
                refs = {k for p in [event.title, *event.gist] for k in p.refs}
                failed: list[str] = []
                attempt.begin("compact")
                compact = await behavior.request_behavior(
                    router, cfg, profile="memory.extract", prompt=COMPACT, require_stop=True,
                    observation={
                        "persona": observation["persona"], "topic": event.title.text,
                        "draft": [part.text for part in event.gist],
                        "messages": [m for m in observation["messages"] if m["id"] in refs],
                    },
                    on_failure=failed.append, limit=4096, timeout=40, allow_fallback=False,
                    recheck_authorization=recheck, observe=attempt.observe,
                )
                if failed:
                    attempt.failed(failed[-1])
                    raise RuntimeError("经历压缩未完成")
                part = compact_part(compact, refs)
                if part is None:
                    continue
                event.gist = [part]
                if needs_compaction(event, inputs, compacted=True):
                    raise ValueError("unusable compressed recollection")
            events.append(event)
        proposal.events = events
        return validate_proposal(proposal.model_dump(exclude_unset=True), inputs, previous)
    except ValueError:
        if attempt.code in {"propose", "compact", "repair"}:
            attempt.code = "invalid_output"
        # Do not put pydantic errors containing conversation text into the outbox.
        raise RuntimeError("经历提案未通过校验") from None
