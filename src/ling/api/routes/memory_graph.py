"""Read and rebuild the source-grounded memory graph."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import text

from ling.api.deps import CurrentAuth, DbSession
from ling.api.errors import LingError
from ling.api.guards import OwnerWrite
from ling.api.routes import memory_paging
from ling.contracts.v1 import ErrorCode
from ling.domains.memory import gist_graph, gist_library
from ling.domains.memory.graph import (
    GraphPart,
    build_memory_graph,
    read_event,
    read_graph,
    read_theme,
)
from ling.settings.service import published_memory_policy

router = APIRouter(prefix="/memory/graph", tags=["memory"])


class GraphRebuildBody(BaseModel):
    max_sources: int = Field(default=10_000, ge=1, le=10_000)


async def disable_memory_read_jit(session: DbSession) -> None:
    """Skip compilation of the visibility predicates on interactive reads.

    SET LOCAL expires on either commit or rollback of the request transaction.
    It must run on the session that executes the query.
    """
    await session.execute(text("SET LOCAL jit = off"))


def _validate_range(from_at: datetime | None, to_at: datetime | None) -> None:
    normalized_from = (
        from_at.replace(tzinfo=UTC) if from_at is not None and from_at.tzinfo is None else from_at
    )
    normalized_to = (
        to_at.replace(tzinfo=UTC) if to_at is not None and to_at.tzinfo is None else to_at
    )
    if normalized_from is not None and normalized_to is not None and normalized_from >= normalized_to:
        raise LingError(
            ErrorCode.invalid_request,
            "from_at 必须早于 to_at",
            status_code=422,
            field="from_at",
        )


@router.get("")
async def graph(
    request: Request,
    response: Response,
    auth: CurrentAuth,
    session: DbSession,
    from_at: datetime | None = Query(default=None),
    to_at: datetime | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    part: GraphPart | None = Query(default=None),
    atlas: bool = Query(default=False),
    snapshot: str | None = Query(default=None, max_length=4096),
) -> dict:
    """Return period themes and independent event nodes for the star map.

    Omit part for the full response. With part=events, page and exact total
    omit all clustering fields. With part=themes, return the complete set
    for the requested date range independently of event pagination. Add atlas
    to include [event id, date, title] for each visible node in that range.

    The response intentionally keeps sources one level deeper. The event and
    theme detail routes re-check the source visibility at read time, so a source
    retraction takes effect before the next nightly rebuild.
    """
    _validate_range(from_at, to_at)
    await disable_memory_read_jit(session)
    response.headers["Cache-Control"] = "private, no-store"
    policy = await published_memory_policy(session)
    if snapshot is not None and policy.gist_mode != "active":
        raise memory_paging.expired()
    if policy.records_on_request:
        page = None
        if policy.gist_mode == "active":
            zone = await gist_library.display_zone(session, auth.user.subject_id)
            page = await memory_paging.position(
                request, session, auth, policy, view="graph", token=snapshot,
                start=from_at, end=to_at, zone=zone.key,
            )
        data = await gist_graph.graph_page(
            session, auth.user.subject_id, policy, limit=limit, offset=offset,
            start=from_at, end=to_at, part=part, atlas=atlas, through=page.through if page else None,
        )
        if page and part != "themes" and data["state"] == "ready":
            data["snapshot"] = snapshot or page.snapshot()
        return data
    return await read_graph(
        session,
        subject_id=auth.user.subject_id,
        from_at=from_at,
        to_at=to_at,
        limit=limit,
        offset=offset,
        part=part, atlas=atlas,
    )


@router.get("/events/{event_id}")
async def event(event_id: str, auth: CurrentAuth, session: DbSession, response: Response) -> dict:
    await disable_memory_read_jit(session)
    response.headers["Cache-Control"] = "private, no-store"
    policy = await published_memory_policy(session)
    if policy.records_on_request:
        key, _, revision = event_id.rpartition("-r")
        row = await gist_library.find(session, auth.user.subject_id, policy, key)
        if not row or str(row[1].version) != revision:
            raise LingError(ErrorCode.not_found, "这件往事暂时不可用", status_code=404)
        item, batch = row
        current = await gist_library.detail(session, auth.user.subject_id, policy, item, batch)
        return {**gist_graph.node(current), "experience": current, "sources": []}
    result = await read_event(session, subject_id=auth.user.subject_id, event_id=event_id)
    if result is None:
        raise LingError(ErrorCode.not_found, "这件往事暂时不可用", status_code=404)
    return result


@router.get("/themes/{theme_id}")
async def theme(
    theme_id: str,
    response: Response,
    auth: CurrentAuth,
    session: DbSession,
    include_sources: bool = Query(default=True),
    from_at: datetime | None = Query(default=None),
    to_at: datetime | None = Query(default=None),
) -> dict:
    _validate_range(from_at, to_at)
    await disable_memory_read_jit(session)
    response.headers["Cache-Control"] = "private, no-store"
    policy = await published_memory_policy(session)
    if policy.records_on_request:
        grouped = await gist_graph.themes(
            session, auth.user.subject_id, policy, start=from_at, end=to_at, key=theme_id,
        )
        if not grouped:
            raise LingError(ErrorCode.not_found, "这个主题暂时不可用", status_code=404)
        return grouped[0]
    result = await read_theme(
        session, subject_id=auth.user.subject_id, theme_id=theme_id, from_at=from_at, to_at=to_at,
        include_sources=include_sources,
    )
    if result is None:
        raise LingError(ErrorCode.not_found, "这段时期概括暂时不可用", status_code=404)
    return result


@router.post("/rebuild")
async def rebuild(
    body: GraphRebuildBody,
    auth: OwnerWrite,
    session: DbSession,
) -> dict:
    """Synchronously rebuild the derived graph for the logged-in subject."""
    if (await published_memory_policy(session)).records_on_request:
        raise LingError(ErrorCode.conflict, "经历随对话自动整理，无需重建", status_code=409)
    result = await build_memory_graph(
        session,
        subject_id=auth.user.subject_id,
        max_sources=body.max_sources,
    )
    return {
        "graph_version": "memory-graph-v1",
        "state": "ready" if result.events else "empty",
        "events": result.events,
        "themes": result.themes,
        "sources": result.sources,
        "skipped_sources": result.skipped_sources,
        "built_at": result.built_at.isoformat(),
    }
