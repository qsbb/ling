"""Locate an existing recollection from private citations without returning their text."""

from __future__ import annotations

from sqlalchemy import CTE, ColumnElement, case, func, literal, or_, select, true

from ling.infra.gist_privacy import PRIVATE
from ling.infra.models import MemoryGist as Gist
from ling.infra.models import MemoryGistBatch as Batch
from ling.infra.models import Message


def citation_matches(
    window_id: str, filters: tuple[ColumnElement[bool], ...], terms: list[str], cue: str,
) -> CTE:
    """Only ids and scores leave this query. Use the same admission gate as summary search."""
    # Enumerate the bounded input ids, not every message in this window per event.
    source = func.unnest(Batch.message_ids).table_valued("mid").render_derived()
    links = (
        select(
            Gist.id, func.lower(func.concat_ws(" ", Gist.title, Gist.gist)).label("summary"),
            source.c.mid,
        )
        .select_from(Gist)
        .join(Batch, Batch.id == Gist.batch_id)
        .join(source, true())
        .where(
            *filters, Batch.window_id == window_id, Batch.visibility.in_(PRIVATE),
            Batch.kind.in_(("live", "history")), Gist.edited.is_(False),
            Gist.evidence["gist"].contains(func.jsonb_build_array(func.jsonb_build_array(source.c.mid))),
        ).cte("gist_citations").prefix_with("MATERIALIZED")
    )
    # Fetch each cited message by its unique id before applying the window
    # and content filters. OFFSET 0 keeps the lateral lookup from being flattened.
    original = (
        select(Message.text, Message.window_id, Message.role)
        .where(Message.id == links.c.mid).correlate(links).offset(0).lateral()
    )
    body = func.lower(original.c.text)
    cited = (
        select(links.c.id, links.c.summary, func.string_agg(body, " ").label("evidence"))
        .select_from(links).join(original, true())
        .where(
            original.c.window_id == window_id, original.c.role == "user",
            or_(*(body.contains(t.lower(), autoescape=True) for t in terms)),
        )
        .group_by(links.c.id, links.c.summary).subquery()
    )
    # A citation can cover multiple stories. Check for two distinct anchors
    # shared with this particular summary as well as two independent cue hits.
    positions = func.generate_series(1, func.length(cited.c.summary) - 1).table_valued("pos").render_derived()
    fragment = func.substr(cited.c.summary, positions.c.pos, 2)
    anchored = (
        select(fragment).distinct().select_from(positions).where(
            fragment.op("!~")(r"[[:space:][:punct:]]"), func.strpos(cited.c.evidence, fragment) > 0,
        ).offset(1).limit(1).correlate(cited).exists()
    )
    matches = sum(
        (case((cited.c.evidence.contains(t.lower(), autoescape=True), 1), else_=0) for t in terms), literal(0),
    )
    missing = func.length(func.translate(literal(cue), cited.c.evidence, ""))
    # Prevent a nested loop over summaries from re-running the anchor check
    # for each pair of events. No message content is in the materialized scores.
    return select(
        cited.c.id, matches.label("hits"), missing.label("missing"),
    ).where(matches >= 2, anchored).cte("gist_cue_scores").prefix_with("MATERIALIZED")
