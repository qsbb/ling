"""Owner controls, restricted to personal work and this owner's own private requests."""

from typing import Literal

from fastapi import APIRouter, Depends, Header, Response
from pydantic import AwareDatetime, Field
from sqlalchemy import or_, select, update

from ling.api.deps import DbSession, SettingsDep
from ling.api.errors import LingError, not_found
from ling.api.guards import OwnerAuth, OwnerWrite, OwnerWriteAction
from ling.capabilities import agent_runners
from ling.contracts.v1 import ErrorCode
from ling.domains.agenda.timeline import resolve_plan_timezone
from ling.domains.desktop.local_workshop import INVENTORY_LIMIT
from ling.domains.memory.service import remember_completed_activity
from ling.domains.work import grants, jobs, plan, service
from ling.domains.work.contracts import Command, Options, Request, Strict
from ling.domains.work.observations import observed_drafts
from ling.infra.models import Window, WorkEvent, WorkPolicy, WorkRow, WorkRunnerProbe, utcnow
from ling.kernel.life_creation import local_time, owner_drafts, work_current
from ling.kernel.work import boundaries, calls, children, domain_tools, external, invitation, probes


def no_cache(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(tags=["work"], dependencies=[Depends(no_cache)])


def key(value: str = Header(alias="Idempotency-Key", min_length=1, max_length=128)):
    return value


def conflict(exc):
    return LingError(ErrorCode.conflict, str(exc), status_code=409)


async def access(db, auth, settings, wid, *, lock=False, forgetting=False):
    w = await db.get(WorkRow, wid, with_for_update=lock)
    if (
        not w
        or w.actor_id != settings.actor_id
        or not await service.manageable(db, w, auth.user.subject_id)
        or (not forgetting and not await work_current(db, settings, w, utcnow()))
    ):
        raise not_found("事项不可用")
    return w


async def summary(db, w, *, stale=False):
    p = {} if stale else await service.progress_view(db, w)
    watch = p.get("watch")
    last_cycle = (p.get("cycle") or {}).get("ref")
    if last_cycle and not await service.artifact(db, w, last_cycle, historical=True):
        last_cycle = None
    approval = None
    if not stale and (
        w.source.get("series_delivery") in {"deliver", "notify"}
        or w.delivery.get("state") in {"pending", "queued", "sending"}
    ):
        approval = await grants.permission(db, w)
    return dict(
        waiting=(
            {k: watch.get(k) for k in ("condition", "query", "until")}
            if watch and w.state in {"paused", "goal_changed", "knowledge_changed"}
            else None
        ),
        id=w.id,
        objective="引用资料已变动" if stale else w.objective,
        sources_changed=stale,
        revision=w.revision,
        version=w.cursor,
        state=w.state,
        source=w.source.get("kind"),
        private_creation="inspiration" in w.source,
        wake_at=w.wake_at,
        deadline=w.deadline,
        interval_days=w.source.get("interval"),
        can_deliver=bool(w.window_id),
        delivery_authorization=approval,
        series_authorized=bool(approval and approval["series"]),
        latest=p.get("latest"),
        last_cycle=last_cycle,
        question=p.get("question"),
        question_id=p.get("question_id"),
        delivery={k: w.delivery[k] for k in ("state", "mode")} if stale else w.delivery,
        spent=w.spent,
        budget=w.budget,
        note=p.get("note"),
        external_blocked=w.progress.get("external_blocked", False),
    )


class Manuscript(Strict):
    kind: Literal["draft", "work"]
    id: str
    version: int
    at: AwareDatetime | None
    sealed: bool


class Desk(Strict):
    clock: AwareDatetime
    pages: list[Manuscript]


@router.get("/life/manuscripts")
async def manuscripts(db: DbSession, auth: OwnerAuth, settings: SettingsDep) -> Desk:
    """The room needs paper and dates, never briefs, titles, excerpts or invitation details."""
    now = utcnow()
    clock = await local_time(db, now)
    if not settings.autonomous_life_enabled:
        return Desk(clock=clock, pages=[])
    pages = [
        Manuscript(
            kind="draft", id=row.id, version=row.checkpoint["step"], sealed=False,
            at=row.started_at.astimezone(clock.tzinfo) if row.started_at else None,
        )
        for row, _ in await owner_drafts(db, settings, now)
    ]
    # Match the private workshop's shelf size. Never pull ordinary assignments
    # or their notes into the room just to discard them in the browser.
    recent = select(WorkRow).where(
        WorkRow.actor_id == settings.actor_id, WorkRow.state != "forgotten",
        WorkRow.subject_id.is_(None), WorkRow.window_id.is_(None),
        WorkRow.source.bool_op("?")("inspiration"), WorkRow.progress["latest"].as_string().is_not(None),
    ).order_by(WorkRow.updated_at.desc(), WorkRow.id).limit(INVENTORY_LIMIT)
    for w in await db.scalars(recent):
        if (not await service.manageable(db, w, auth.user.subject_id)
                or not await work_current(db, settings, w, now)
                or not await service.sources_current(db, w)):
            continue
        progress = await service.progress_view(db, w)
        ref = progress.get("latest")
        if not (event := await service.artifact(db, w, ref)):
            continue
        # sources_current checks the verification event and its exact saved version.
        pages.append(Manuscript(
            kind="work", id=w.id, version=event.seq, at=event.at.astimezone(clock.tzinfo),
            sealed=w.state == "completed" and progress.get("verified") == ref and bool(progress.get("verification")),
        ))
    pages.sort(key=lambda page: (page.at is not None, page.at, page.id), reverse=True)
    return Desk(clock=clock, pages=pages[:INVENTORY_LIMIT])


@router.get("/work")
async def listing(db: DbSession, auth: OwnerAuth, settings: SettingsDep):
    q = (
        select(WorkRow)
        .where(
            WorkRow.actor_id == settings.actor_id,
            WorkRow.state != "forgotten",
            or_(WorkRow.subject_id.is_(None), WorkRow.subject_id == auth.user.subject_id),
        )
        .order_by(WorkRow.updated_at.desc())
    )
    return [
        await summary(db, w, stale=not await service.sources_current(db, w))
        for w in await db.scalars(q)
        if await service.origin_current(db, w) and await work_current(db, settings, w, utcnow())
    ]


def window_view(window):
    return {
        "window_id": window.id,
        "title": window.display_name_override or window.title,
        "channel": window.channel,
    }


@router.get("/work-windows")
async def windows(db: DbSession, auth: OwnerAuth, settings: SettingsDep):
    choices = await service.private_choices(db, settings.actor_id, auth.user.subject_id)
    return [window_view(win) for win in choices]


@router.get("/work-sources")
async def sources(db: DbSession, auth: OwnerAuth, settings: SettingsDep):
    _, options = await service.policy(db, settings.actor_id)
    video_ready = (
        options.enabled
        and "video" in options.background_tools
        and bool(await domain_tools.video_route(db, settings))
    )
    return await jobs.menu(
        db, settings.actor_id, auth.user.subject_id, video_ready=video_ready, owner=auth.user.id,
    )


@router.post("/work", status_code=202)
async def start(
    data: Request,
    db: DbSession,
    auth: OwnerWrite,
    settings: SettingsDep,
    request_key: str = Depends(key),
):
    try:
        tz, _ = await resolve_plan_timezone(db)
        return await summary(
            db,
            await service.create(
                db,
                settings.actor_id,
                auth.user.subject_id,
                ["owner", request_key],
                data,
                timezone=tz,
                controller=auth.user.id,
            ),
        )
    except service.Conflict as exc:
        raise conflict(exc) from exc


@router.get("/work/{wid}")
async def detail(wid: str, db: DbSession, auth: OwnerAuth, settings: SettingsDep):
    w = await access(db, auth, settings, wid)
    audience = window_view(await db.get(Window, w.window_id)) if w.window_id else None
    if not await service.sources_current(db, w):
        return dict(
            **await summary(db, w, stale=True),
            audience=audience,
            requirements="",
            plan=[],
            step_results=[],
            plan_required=False,
            attempts=[],
        )
    item = await summary(db, w)
    if invitation.eligible(w):
        item["invitation"] = await invitation.options(db, settings, w, auth.user, utcnow())
    if w.source.get("input_job", "").startswith("computer:"):
        ref = w.source["input_job"][9:]
        field = (await jobs.work_fields(db, w.actor_id, w.subject_id, owner=auth.user.id)).get(ref)
        item["computer_field"] = (
            dict(name=field.label, revision=field.revision, ready=field.ready, **field.requirements())
            if field and field.stamp == w.source["input_grant"] else None
        )
    ev = await service.artifact(db, w, item["latest"])
    return dict(
        **item,
        audience=audience,
        direction=await plan.goal(db, w),
        job_result=await jobs.inspect(db, w),
        job_check=await jobs.check(db, w, ev),
        checks=w.source.get("checks", []),
        check_results=service.text_evidence(w, ev.data["body"]) if ev else [],
        discrepancies=w.progress.get("discrepancies", []),
        requirements=w.requirements,
        plan=w.progress.get("plan", []),
        step_results=plan.step_results(w.progress),
        plan_required=w.progress.get("plan_required", False),
        attempts=[
            await attempt_view(db, w, a, settings, auth.user.id)
            for a in await service.attempts(db, w)
        ],
    )


async def attempt_view(db, w, a, settings, owner):
    view = dict(
        id=a.id,
        runner=a.runner,
        state=a.state,
        revision=a.revision,
        expires_at=a.expires_at,
        receipt={},
        proposal=None,
    )
    if a.runner in agent_runners.NAMES and type(a.receipt.get("local_stopped")) is bool:
        view["local_stopped"] = a.receipt["local_stopped"]
    if a.runner in agent_runners.NAMES and a.receipt.get("input_withheld") is True:
        view["input_withheld"] = True
    if a.runner == "tool":
        if a.package.get("domain") == "computer":
            if a.package["computer"]["owner"] != owner:
                return view
            if a.state == "waiting_job":
                view["computer_run"] = a.package.get("run_id")
        view.update(tool=a.package.get("tool"), receipt=await calls.visible(db, w, a, settings))
        if a.state == "approval":
            view["tool_proposal"] = await calls.proposal(db, w, a, settings, utcnow())
    elif a.runner in {"self", "delivery"}:
        view["receipt"] = a.receipt
    elif (
        await children.can_approve(db, w, a, settings, utcnow())
        if a.state == "approval"
        else await external.authorized(db, w, a, require_runtime=False)
    ):
        p = a.package
        view.update(
            step=p.get("step"), task=p.get("task"), input_ref=p.get("ref"), receipt=a.receipt
        )
        if a.runner == "internal":
            view.update(
                calls=p.get("calls", 0),
                follow_ups=sum(x["kind"] == "follow_up" for x in p.get("exchanges", [])),
            )
        if a.state == "approval":
            view["proposal"] = {
                "task": p["task"],
                "input": p["input"],
                "ticket": {k: v for k, v in p["ticket"].items() if k != "authority"},
            }
    else:
        view["superseded"] = True
    return view


@router.get("/work/{wid}/events")
async def events(wid: str, db: DbSession, auth: OwnerAuth, settings: SettingsDep, after: int = 0):
    w = await access(db, auth, settings, wid)
    if not await service.sources_current(db, w):
        return []
    q = (
        select(WorkEvent)
        .where(WorkEvent.work_id == w.id, WorkEvent.seq > after)
        .order_by(WorkEvent.seq)
        .limit(200)
    )
    items = list(await db.scalars(q))
    readable = await observed_drafts(db, w, [e for e in items if service.live_artifact(w, e)])
    return [
        dict(
            seq=e.seq,
            kind=e.kind,
            revision=e.revision,
            at=e.at,
            activity=e.activity_id,
            digest=e.data.get("digest"),
            readable=e.seq in readable,
            reason=e.data.get("reason"),
            terms=e.data.get("terms"),
            explanation=e.data.get("explanation") if e.revision == w.revision else None,
        )
        for e in items
    ]


@router.get("/work/{wid}/artifacts/{ref}")
async def read(
    wid: str, ref: int, db: DbSession, auth: OwnerAuth, settings: SettingsDep, current_creation: bool = False,
):
    w = await access(db, auth, settings, wid, lock=current_creation)
    if current_creation and (
        "inspiration" not in w.source or (await service.progress_view(db, w)).get("latest") != ref
    ):
        raise not_found("版本不可用")
    if not await service.sources_current(db, w):
        raise not_found("版本不可用")
    ev = await service.artifact(db, w, ref, historical=not current_creation)
    if not ev:
        raise not_found("版本不可用")
    if current_creation:
        return {"body": ev.data["body"]}
    return service.draft_data(ev)


@router.post("/work/{wid}/invitation")
async def allow_invitation(
    wid: str, data: invitation.Approval, db: DbSession, auth: OwnerWrite, settings: SettingsDep,
    request_key: str = Depends(key),
):
    w = await access(db, auth, settings, wid, lock=True)
    try:
        event = await invitation.allow(db, settings, w, auth.user, data, request_key, utcnow())
        return {"event": event.seq, "grant": event.data.get("opportunity", str(event.seq))}
    except service.Conflict as exc:
        raise conflict(exc) from exc


@router.delete("/work/{wid}/invitation/{grant}")
async def revoke_invitation(wid: str, grant: str, db: DbSession, auth: OwnerWriteAction, settings: SettingsDep):
    w = await access(db, auth, settings, wid, lock=True, forgetting=True)
    if not await invitation.withdraw(db, w, grant):
        raise not_found("这份邀请许可已失效或已更换")
    return {"withdrawn": True}


@router.post("/work/{wid}/commands")
async def change(
    wid: str,
    data: Command,
    db: DbSession,
    auth: OwnerWrite,
    settings: SettingsDep,
    request_key: str = Depends(key),
):
    w = await access(db, auth, settings, wid, lock=True, forgetting=data.action == "forget")
    try:
        await service.control(
            db,
            w,
            data,
            ["owner", request_key],
            controller=auth.user.id,
            on_completed=remember_completed_activity,
            tool_check=lambda target, now: calls.proposal(db, w, target, settings, now),
            child_check=lambda target, now: children.can_approve(db, w, target, settings, now),
            delivery_permit=boundaries.permit(settings, w)
            if data.action == "allow_delivery"
            else None,
        )
        return await summary(db, w, stale=not await service.sources_current(db, w))
    except service.Conflict as exc:
        raise conflict(exc) from exc


@router.get("/agent-runners")
async def options(db: DbSession, auth: OwnerAuth, settings: SettingsDep):
    revision, saved = await service.policy(db, settings.actor_id)
    return dict(
        revision=revision, options=saved, **await probes.overview(db, settings.actor_id, revision)
    )


class ProbeRequest(Strict):
    via: Literal["api", "worker"] = "api"
    expected: int | None = Field(default=None, ge=0, strict=True)


@router.post("/agent-runners/{name}/probe")
async def probe(
    name: str,
    auth: OwnerWrite,
    db: DbSession,
    settings: SettingsDep,
    response: Response,
    data: ProbeRequest | None = None,
    request_key: str | None = Header(None, alias="Idempotency-Key", min_length=1, max_length=128),
):
    if name not in agent_runners.NAMES:
        raise not_found("执行器未绑定")
    if data is not None and data.via == "worker":
        try:
            service.ensure(request_key and data.expected is not None, "缺少请求标识或设置版本")
            item = await probes.enqueue(db, settings.actor_id, name, data.expected, request_key)
        except service.Conflict as exc:
            raise conflict(exc) from exc
        response.status_code = 202
        return item
    return {"via": "api", **await agent_runners.probe(name), "checked_at": utcnow()}


@router.put("/agent-runners")
async def configure(
    data: Options, expected: int, db: DbSession, auth: OwnerWrite, settings: SettingsDep
):
    await service.serialize(db, settings.actor_id)
    revision, _ = await service.policy(db, settings.actor_id)
    if revision != expected:
        raise conflict("设置已更新")
    await db.merge(
        WorkPolicy(actor_id=settings.actor_id, revision=revision + 1, options=data.model_dump())
    )
    # A settings save must never turn a failed check back into "never probed".
    await db.execute(
        update(WorkRunnerProbe)
        .where(WorkRunnerProbe.actor_id == settings.actor_id)
        .values(state="expired", result={}, checked_at=None)
    )
    return dict(
        revision=revision + 1,
        options=data,
        **await probes.overview(db, settings.actor_id, revision + 1),
    )
