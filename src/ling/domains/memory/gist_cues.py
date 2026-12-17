"""Locate an existing recollection from private citations without returning their text."""

from __future__ import annotations

from sqlalchemy import ColumnElement, Subquery, and_, any_, case, func, literal, or_, select

from ling.infra.gist_privacy import PRIVATE
from ling.infra.models import MemoryGist as Gist
from ling.infra.models import MemoryGistBatch as Batch
from ling.infra.models import Message


def citation_matches(
    window_id: str, filters: tuple[ColumnElement[bool], ...], terms: list[str], cue: str,
) -> Subquery:
    """Only ids and scores cross this subquery. Use the exact same admission gate as summary search."""
    body = func.lower(Message.text)
    cited = (
        select(
            Gist.id, func.lower(func.concat_ws(" ", Gist.title, Gist.gist)).label("summary"),
            func.string_agg(body, " ").label("evidence"),
        )
        .select_from(Gist)
        .join(Batch, Batch.id == Gist.batch_id)
        .join(Message, and_(
            Message.window_id == Batch.window_id, Message.id == any_(Batch.message_ids),
            Gist.evidence["gist"].contains(func.jsonb_build_array(func.jsonb_build_array(Message.id))),
        ))
        .where(
            *filters, Batch.window_id == window_id, Batch.visibility.in_(PRIVATE),
            Batch.kind.in_(("live", "history")), Gist.edited.is_(False), Message.role == "user",
            or_(*(body.contains(t.lower(), autoescape=True) for t in terms)),
        )
        .group_by(Gist.id).subquery()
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
    return select(
        cited.c.id, matches.label("hits"), missing.label("missing"),
    ).where(matches >= 2, anchored).subquery()
