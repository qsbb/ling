"""Locate an existing recollection from private citations without returning their text."""

from __future__ import annotations

from sqlalchemy import CTE, ColumnElement, case, func, literal, or_, select, true

from ling.infra.gist_privacy import PRIVATE
from ling.infra.models import MemoryGist as Gist
from ling.infra.models import Message


def citation_matches(
    window_id: str, readable: CTE, event_filters: tuple[ColumnElement[bool], ...],
    terms: list[str], cue: str,
) -> CTE:
    """Only ids and scores leave this query. Use the same admission gate as summary search."""
    # Enumerate the bounded input ids, not every message in this window per event.
    source = func.unnest(readable.c.message_ids).table_valued("mid").render_derived()
    links = (
        select(
            Gist.id, func.lower(func.concat_ws(" ", Gist.title, Gist.gist)).label("summary"),
            source.c.mid,
        )
        .select_from(Gist)
        .join(readable, readable.c.id == Gist.batch_id)
        .join(source, true())
        .where(
            *event_filters, readable.c.window_id == window_id, readable.c.visibility.in_(PRIVATE),
            readable.c.kind.in_(("live", "history")), Gist.edited.is_(False),
            Gist.evidence["gist"].contains(func.jsonb_build_array(func.jsonb_build_array(source.c.mid))),
        ).cte("gist_citations").prefix_with("MATERIALIZED")
    )
    # A single source may be cited by many events. Match each distinct message
    # once and join back through the original links, never through batch id alone.
    ids = select(links.c.mid).distinct().subquery()
    original = (
        select(Message.text, Message.window_id, Message.role)
        .where(Message.id == ids.c.mid).correlate(ids).offset(0).lateral()
    )
    body = func.lower(original.c.text)
    # Materialize only the matching private citations inside this statement.
    # Otherwise a nested loop can repeat the distinct lookup for every link.
    matching = (
        select(ids.c.mid, body.label("body")).select_from(ids).join(original, true())
        .where(
            original.c.window_id == window_id, original.c.role == "user",
            or_(*(body.contains(t.lower(), autoescape=True) for t in terms)),
        ).cte("gist_matching_sources").prefix_with("MATERIALIZED")
    )
    cited = (
        select(links.c.id, links.c.summary, func.string_agg(matching.c.body, " ").label("evidence"))
        .select_from(links).join(matching, matching.c.mid == links.c.mid)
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
