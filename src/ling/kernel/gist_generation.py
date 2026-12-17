"""Generate an evidence-backed proposal from an authorized, immutable observation."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from ling.domains.memory.gist_proposal import (
    COMPACT,
    PROMPT,
    REPAIR,
    RETITLE,
    Event,
    IncompleteEvidence,
    Part,
    Proposal,
    compact_part,
    copied_title,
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
        async def rewrite(event: Event, *, title: bool) -> Part | None:
            # Each retry receives only the evidence of the field it is rewriting.
            # A summary can also depend on the topic, a title cannot use other drafts.
            await recheck()
            refs = set(event.title.refs)
            if not title:
                refs.update(k for part in event.gist for k in part.refs)
            failed: list[str] = []
            attempt.begin("compact")
            compact = await behavior.request_behavior(
                router, cfg, profile="memory.extract", prompt=RETITLE if title else COMPACT, require_stop=True,
                observation={
                    "persona": observation["persona"], "topic": event.title.text,
                    "draft": [event.title.text] if title else [part.text for part in event.gist],
                    "messages": [m for m in observation["messages"] if m["id"] in refs],
                },
                on_failure=failed.append, limit=4096, timeout=40, allow_fallback=False,
                recheck_authorization=recheck, observe=attempt.observe,
            )
            if failed:
                attempt.failed(failed[-1])
                raise RuntimeError("经历压缩未完成")
            return compact_part(compact, refs)

        events = []
        for event in proposal.events:
            if copied_title(event, inputs):
                replacement = await rewrite(event, title=True)
                if replacement is None:
                    continue
                event.title = replacement
                if copied_title(event, inputs):
                    raise ValueError("unusable revised title")
            if needs_compaction(event, inputs):
                part = await rewrite(event, title=False)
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
