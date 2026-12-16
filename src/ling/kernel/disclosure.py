"""Source-bound, read-only prompt projection for the *isolated* chat surface.

A grant authorizes a ceiling, never a decision to speak. Unknown or derived
sources are closed until a producer supplies an authoritative dependency chain.
No raw source, evidence, grant id or denial reason is returned to the model.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.chat_disclosure import ChatDisclosureGrant as Grant
from ling.infra.models import AgendaPlanRow, Persona, ScheduleIntentionRow, Subject, User, Window
from ling.kernel import activity_creative
from ling.kernel.audience import AudienceSnapshot

Level = Literal["none", "busy", "summary", "detail"]
_EXPLICIT_SOURCES = ("schedule_segment:", "creative_draft:")


class DisclosureUnavailable(ValueError):
    """No content-bearing fields in errors."""


@dataclass(frozen=True)
class Scope:
    owner: str
    actor: str
    subject: str
    window: str
    persona: str
    persona_revision: int
    generation: int
    policy_revision: int
    readable: bool


async def resolve_scope(session: AsyncSession, *, owner: str, actor: str, window: str,
                        preview_persona_id: str | None = None) -> Scope:
    # Column reads bypass stale ORM identity-map values on a send-time recheck.
    from ling.settings.user_preferences import owner_subject_id
    if owner != await owner_subject_id(session):
        raise DisclosureUnavailable("owner_unavailable")
    row = (await session.execute(
        select(Window.subject_id, Window.persona_id, Persona.revision, Subject.forget_generation)
        .join(Subject, Subject.id == Window.subject_id).join(Persona, Persona.id == Window.persona_id)
        .where(Window.id == window, Window.actor_id == actor, Window.channel == "web",
               Window.visibility.in_(("subject_private", "window_private")), Window.archived.is_(False),
               Subject.merged_into.is_(None),
               select(User.id).where(User.role == "owner", User.disabled.is_(False),
                                     User.subject_id == owner).exists())
    )).one_or_none()
    if row is None:
        raise DisclosureUnavailable("window_unavailable")
    snapshot = await AudienceSnapshot.freeze(
        session, subject_id=row.subject_id, window_id=window, window_visibility="subject_private",
    )
    persona_id, revision = row.persona_id, row.revision
    if preview_persona_id and preview_persona_id != persona_id:
        # A pre-activation trial may select a candidate only by verifying the
        # committed, owner-scoped batch. Never trust a client-supplied world id.
        if row.subject_id != owner or not snapshot.allows_long_term_memory():
            raise DisclosureUnavailable("candidate_unavailable")
        from ling.domains.role_inheritance.service import load_committed_owner_material
        material = await load_committed_owner_material(
            session, actor_id=actor, persona_id=preview_persona_id, viewer_subject_id=owner,
            forget_generation=row.forget_generation, is_group=False, sealed=False, message=None,
        )
        revision = await session.scalar(select(Persona.revision).where(Persona.id == preview_persona_id))
        if not material or revision is None:
            raise DisclosureUnavailable("candidate_unavailable")
        persona_id = preview_persona_id
    return Scope(owner, actor, row.subject_id, window, persona_id, revision,
                 row.forget_generation, snapshot.revision, snapshot.allows_long_term_memory())


@dataclass(frozen=True)
class Source:
    revision: int
    lane: str
    busy: str = ""
    summary: str = ""
    detail: str = ""

    def field(self, level: str) -> str:
        return {"busy": self.busy, "summary": self.summary, "detail": self.detail}.get(level, "")


def _when(dt: datetime, tz: str) -> str:
    from ling.domains.agenda.service import resolve_timezone
    return dt.astimezone(resolve_timezone(tz)).strftime("%Y-%m-%d %H:%M")


async def _source(
    session: AsyncSession, scope: Scope, ref: str, *, message: str | None = None,
) -> Source | None:
    kind, _, key = ref.partition(":")
    if not key or not scope.readable:
        return None
    if kind == "schedule_segment":
        slot = await activity_creative.own_slot(session, scope.actor, key)
        if not slot:
            return None
        segment, plan = slot.segment, slot.plan
        start = _when(segment.start_at, plan.timezone)
        end = _when(segment.end_at, plan.timezone)
        return Source(plan.revision, "agenda",
                      summary=f"{start[:10]} 有一项暂定计划。",
                      detail=f"暂定计划为 {start} 至 {end} {segment.title}，执行情况未知。")
    if kind == "creative_draft":
        records = await activity_creative.lookup(session, scope.actor, key)
        if not records:
            return None
        draft, slot = records[0]
        label = "模拟拍照" if draft.kind == "photo_share" else "画作"
        # A draft grant does not also grant its underlying agenda or image prompt.
        return Source(slot.plan.revision, "creative", summary=f"存过一份{label}草稿。",
                      detail=f"{label}草稿的配文是「{draft.caption}」。")
    if kind == "agenda_plan":
        row = await session.scalar(select(AgendaPlanRow).where(
            AgendaPlanRow.id == key, AgendaPlanRow.actor_id == scope.actor
        ).execution_options(populate_existing=True))
        if row is None or row.state not in {"planned", "active", "cancelled"}:
            return None
        # Only a direct, standalone plan. No grants on a derived plan can launder
        # somebody else's private message, a preparation dependency or event.
        if row.source_event_ids not in ([], ["life_calendar"]):
            return None
        title = (getattr(row, "calendar_title", None) or row.title
                 if row.source_event_ids == ["life_calendar"] else row.title)
        start, end = _when(row.start_at, row.timezone), _when(row.end_at, row.timezone)
        if row.state == "cancelled":
            return Source(row.revision, "agenda", summary="原来的一个安排已取消。",
                          detail=f"已取消原定 {start} 的安排：{title}。")
        fixed = row.commitment_level == "confirmed"
        status = "已约好" if fixed else "可能想"
        return Source(row.revision, "agenda",
                      busy=f"{start} 至 {end} 有安排。" if fixed else "",
                      summary=f"{start[:10]} 有一项{'已确认' if fixed else '暂定'}安排。",
                      detail=f"{status} {start} 至 {end} {title}。")
    if kind == "schedule_intention":
        row = await session.scalar(select(ScheduleIntentionRow).where(
            ScheduleIntentionRow.id == key, ScheduleIntentionRow.actor_id == scope.actor
        ).execution_options(populate_existing=True))
        if row is None or row.source_kind != "user" or not row.source_ref.startswith("life_calendar:"):
            return None
        if row.prep_source_ref or row.state not in {"proposed", "planned", "confirmed"}:
            return None
        # An intention occupies no time slot. Never turn it into fake busy time.
        when = f"{row.target_start_day} 至 {row.target_end_day}"
        return Source(row.revision, "agenda", summary=f"{when} 有个尚未锁定时段的打算。",
                      detail=f"{when} 的打算：{row.title}；没有锁定具体时段。")
    if kind == "role-inheritance" and scope.subject == scope.owner:
        from ling.domains.role_inheritance.service import load_committed_owner_material

        rows = await load_committed_owner_material(
            session, actor_id=scope.actor, persona_id=scope.persona, viewer_subject_id=scope.subject,
            forget_generation=scope.generation, is_group=False, sealed=False, message=message,
        )
        for item in rows:
            if item.get("source_ref") != ref or item.get("audience") != "owner_private":
                continue
            if not ref.startswith(f"role-inheritance:{item['namespace']}:"):
                continue
            revision = item.get("revision")
            if not isinstance(revision, int):
                continue
            if item.get("kind") == "worldbook":
                return Source(revision, "inheritance",
                              summary="有一条命中话题的已审核世界设定。",
                              detail=f"世界设定（{item['strength']}；{item['awareness']}）：{item['text']}")
            return Source(revision, "inheritance",
                          summary="有一条与角色有关的已审核前史材料。",
                          detail=f"角色前史（{item['strength']}；{item['awareness']}）：{item['text']}")
    return None


def _match(scope: Scope):
    return (Grant.window_id == scope.window, Grant.actor_id == scope.actor,
            Grant.subject_id == scope.subject, Grant.owner_id == scope.owner,
            Grant.persona_id == scope.persona, Grant.persona_revision == scope.persona_revision,
            Grant.forget_generation == scope.generation, Grant.policy_revision == scope.policy_revision)


async def set_grant(session: AsyncSession, scope: Scope, *, ref: str, level: Level,
                    source_revision: int, expected_revision: int,
                    expires_at: datetime) -> int:
    now = datetime.now(UTC)
    if expires_at.tzinfo is None or (level != "none" and expires_at <= now):
        raise DisclosureUnavailable("invalid_expiry")
    if level != "none":
        source = await _source(session, scope, ref)
        if source is None or source.revision != source_revision or not source.field(level):
            raise DisclosureUnavailable("source_unavailable")
    values = dict(owner_id=scope.owner, subject_id=scope.subject, actor_id=scope.actor,
                  persona_id=scope.persona, persona_revision=scope.persona_revision,
                  policy_revision=scope.policy_revision, forget_generation=scope.generation,
                  source_revision=source_revision, level=level, expires_at=expires_at,
                  revision=expected_revision + 1)
    stmt = insert(Grant).values(window_id=scope.window, source_ref=ref, **values)
    if expected_revision == 0:
        stmt = stmt.on_conflict_do_nothing(index_elements=[Grant.window_id, Grant.source_ref])
    else:
        from sqlalchemy import update
        updated = await session.scalar(update(Grant).where(
            Grant.window_id == scope.window, Grant.source_ref == ref,
            Grant.owner_id == scope.owner, Grant.revision == expected_revision,
        ).values(**values).returning(Grant.revision))
        if updated is None:
            raise DisclosureUnavailable("grant_revision_changed")
        return updated
    revision = await session.scalar(stmt.returning(Grant.revision))
    if revision is None:
        raise DisclosureUnavailable("grant_revision_changed")
    return revision


@dataclass(frozen=True)
class Field:
    ref: str
    grant_revision: int
    source_revision: int
    lane: str
    text: str


@dataclass(frozen=True)
class Projection:
    scope: Scope
    fields: tuple[Field, ...]


async def project(
    session: AsyncSession, scope: Scope, *, limit: int = 12, message: str = "",
    only: str | None = None,
) -> Projection:
    if not scope.readable:
        return Projection(scope, ())
    query = select(Grant).where(
        *_match(scope), Grant.level != "none", Grant.expires_at > datetime.now(UTC),
    )
    if only is not None:
        query = query.where(Grant.source_ref == only)
    grants = await session.scalars(query.order_by(Grant.source_ref).execution_options(populate_existing=True))
    fields: list[Field] = []
    # A stale or ineligible record cannot consume the visible budget.
    for grant in grants:
        # Legacy trials never selected an individual plan or draft.
        if only is None and grant.source_ref.startswith(_EXPLICIT_SOURCES):
            continue
        source = await _source(session, scope, grant.source_ref, message=message)
        if source is None or source.revision != grant.source_revision:
            continue
        text = source.field(grant.level)
        if text:
            fields.append(Field(grant.source_ref, grant.revision, source.revision, source.lane, text))
            if len(fields) >= limit:
                break
    return Projection(scope, tuple(fields))


async def inspect_share(session: AsyncSession, scope: Scope, ref: str) -> dict:
    """Owner preview. Reading the available fields does not grant them to any conversation."""
    if not ref.startswith(_EXPLICIT_SOURCES):
        raise DisclosureUnavailable("unsupported_source")
    source = await _source(session, scope, ref)
    if source is None:
        raise DisclosureUnavailable("source_unavailable")
    grant = await session.scalar(select(Grant).where(
        Grant.window_id == scope.window, Grant.owner_id == scope.owner,
        Grant.actor_id == scope.actor, Grant.source_ref == ref,
    ).execution_options(populate_existing=True))
    fields = (await project(session, scope, only=ref)).fields if grant else ()
    return {
        "source_revision": source.revision, "summary": source.summary, "detail": source.detail,
        "grant_revision": grant.revision if grant else 0,
        "level": grant.level if grant and fields else "none",
        "expires_at": grant.expires_at if grant and fields else None,
    }
