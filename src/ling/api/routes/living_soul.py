"""活人演化的鉴权读侧与运维写入口。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ling.api.deps import CurrentAuth, DbSession, SettingsDep
from ling.api.errors import LingError, not_found
from ling.contracts.v1 import ErrorCode
from ling.domains.memory.purge import has_open_purge
from ling.domains.persona.living_state import (
    LIVING_STATE_FILENAME,
    CurrentObsession,
    LivingPersonaState,
    LivingStateStore,
)
from ling.domains.proactive.unsent_drafts import UNSENT_DRAFTS_FILENAME, UnsentDraftStore
from ling.domains.relationship.strata import (
    STRATA_FILENAME,
    RelationalStance,
    StrataStore,
    stance_for_subject,
)
from ling.domains.world.open_loops import (
    OPEN_LOOPS_FILENAME,
    LoopOwner,
    LoopState,
    LoopVisibility,
    OpenLoop,
    OpenLoopStore,
)
from ling.infra.json_store import as_utc
from ling.infra.security import new_id

router = APIRouter(tags=["living_soul"])

_PUBLIC_RECORD = ConfigDict(from_attributes=True)
_OPERATION_BODY = ConfigDict(extra="forbid", str_strip_whitespace=True)


class OpenLoopRecord(BaseModel):
    model_config = _PUBLIC_RECORD

    loop_id: str
    owner: LoopOwner
    subject_id: str | None
    visibility: LoopVisibility
    title: str
    context_note: str
    expected_at: datetime | None
    expires_at: datetime
    state: LoopState
    progress_steps: list[str]
    mention_count: int
    created_at: datetime


class OpenLoopsResponse(BaseModel):
    loops: list[OpenLoopRecord]


class SymbolRecord(BaseModel):
    model_config = _PUBLIC_RECORD

    symbol_id: str
    phrase: str
    meaning: str
    hit_count: int
    last_used_at: datetime | None


class MilestoneRecord(BaseModel):
    model_config = _PUBLIC_RECORD

    milestone_id: str
    date: str
    title: str
    summary: str


class StrataResponse(BaseModel):
    stance: RelationalStance
    shared_symbols: list[SymbolRecord]
    milestones: list[MilestoneRecord]


class DraftRecord(BaseModel):
    model_config = _PUBLIC_RECORD

    draft_id: str
    text: str
    reason_unsent: str
    created_at: datetime
    expires_at: datetime
    mentioned: bool
    selected_for_prompt: bool


class DraftsResponse(BaseModel):
    drafts: list[DraftRecord]


class OpenLoopCreate(BaseModel):
    model_config = _OPERATION_BODY

    owner: LoopOwner = "user"
    subject_id: str | None = Field(default=None, min_length=1, max_length=64)
    visibility: LoopVisibility | None = None
    title: str = Field(min_length=1, max_length=80)
    context_note: str = Field(default="", max_length=300)
    expected_at: datetime | None = None
    expires_at: datetime
    progress_steps: list[str] = Field(default_factory=list)
    source_event_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_visibility(self) -> OpenLoopCreate:
        if self.owner == "actor" and (self.subject_id is not None or self.visibility not in (None, "actor_private")):
            raise ValueError("角色弧线只使用角色受众")
        if self.owner == "user" and (self.visibility == "actor_private" or self.progress_steps):
            raise ValueError("用户线头只使用用户受众，且不记录角色弧线进度")
        return self


class OpenLoopResolve(BaseModel):
    model_config = _OPERATION_BODY

    outcome_note: str = Field(default="", max_length=300)


class ObsessionInput(BaseModel):
    model_config = _OPERATION_BODY

    topic: str = Field(min_length=1, max_length=80)
    started_at: datetime
    expires_at: datetime
    enthusiasm: float = Field(ge=0.3, le=1.0)

    @model_validator(mode="after")
    def check_dates(self) -> ObsessionInput:
        if as_utc(self.expires_at) <= as_utc(self.started_at):
            raise ValueError("沉迷结束时间须晚于开始时间")
        return self


class LivingStatePatch(BaseModel):
    model_config = _OPERATION_BODY

    valence: float | None = Field(default=None, ge=-1.0, le=1.0)
    arousal: float | None = Field(default=None, ge=0.0, le=1.0)
    mood_label: str | None = Field(default=None, min_length=1, max_length=32)
    social_battery: float | None = Field(default=None, ge=0.0, le=1.0)
    current_obsessions: list[ObsessionInput] | None = None
    soft_catchphrases: list[str] | None = Field(default=None, max_length=3)


def _require_owner(auth: CurrentAuth) -> None:
    if auth.user.role != "owner":
        raise LingError(ErrorCode.forbidden, "此操作仅限 owner 执行", status_code=403)


@router.get("/living/open-loops", response_model=OpenLoopsResponse)
async def get_open_loops(auth: CurrentAuth, session: DbSession, settings: SettingsDep) -> dict:
    subject_id = auth.user.subject_id
    if await has_open_purge(session, subject_id=subject_id):
        return {"loops": []}
    store = OpenLoopStore(settings.data_dir / OPEN_LOOPS_FILENAME)
    return {"loops": [
        loop for loop in store.list_loops()
        if loop.state != "retracted" and (loop.owner == "actor" or loop.subject_id == subject_id)
    ]}


@router.post("/living/open-loops", response_model=OpenLoopRecord, status_code=201)
async def create_open_loop(
    body: OpenLoopCreate, auth: CurrentAuth, session: DbSession, settings: SettingsDep,
) -> OpenLoop:
    _require_owner(auth)
    subject_id = (body.subject_id or auth.user.subject_id) if body.owner == "user" else None
    if await has_open_purge(session, subject_id=subject_id or auth.user.subject_id):
        raise LingError(ErrorCode.forbidden, "记忆清理期间无法新增线头", status_code=403)
    default_visibility: LoopVisibility = "subject_private" if body.owner == "user" else "actor_private"
    loop = OpenLoop(
        loop_id=new_id("loop"), owner=body.owner, subject_id=subject_id,
        visibility=body.visibility or default_visibility, title=body.title,
        context_note=body.context_note, expected_at=body.expected_at, expires_at=body.expires_at,
        progress_steps=body.progress_steps, source_event_ids=body.source_event_ids,
    )
    return OpenLoopStore(settings.data_dir / OPEN_LOOPS_FILENAME).add_loop(loop)


@router.post("/living/open-loops/{loop_id}/resolve", response_model=OpenLoopRecord)
async def resolve_open_loop(
    loop_id: str, body: OpenLoopResolve, auth: CurrentAuth, session: DbSession, settings: SettingsDep,
) -> OpenLoop:
    subject_id = auth.user.subject_id
    if await has_open_purge(session, subject_id=subject_id):
        raise not_found()
    store = OpenLoopStore(settings.data_dir / OPEN_LOOPS_FILENAME)
    loop = next((item for item in store.list_loops() if item.loop_id == loop_id), None)
    if loop is None or (auth.user.role != "owner" and loop.subject_id != subject_id):
        raise not_found()
    if loop.subject_id and loop.subject_id != subject_id and await has_open_purge(session, subject_id=loop.subject_id):
        raise not_found()
    resolved = store.resolve_loop(loop_id, body.outcome_note)
    if resolved is None:
        raise not_found("没有可闭合的线头")
    return resolved


@router.get("/living/strata", response_model=StrataResponse)
async def get_strata(auth: CurrentAuth, session: DbSession, settings: SettingsDep) -> dict:
    subject_id = auth.user.subject_id
    if await has_open_purge(session, subject_id=subject_id):
        return {"stance": "new", "shared_symbols": [], "milestones": []}
    store = StrataStore(settings.data_dir / STRATA_FILENAME)
    milestones = store.list_milestones(subject_id)
    stance = await stance_for_subject(
        session, actor_id=settings.actor_id, subject_id=subject_id, milestone_count=len(milestones),
    )
    return {
        "stance": stance,
        "shared_symbols": [symbol for symbol in store.list_symbols(subject_id) if symbol.hit_count >= 2],
        "milestones": milestones,
    }


@router.get("/living/state", response_model=LivingPersonaState | None)
async def get_state(auth: CurrentAuth, session: DbSession, settings: SettingsDep) -> LivingPersonaState | None:
    if await has_open_purge(session, subject_id=auth.user.subject_id):
        return None
    store = LivingStateStore(settings.data_dir / LIVING_STATE_FILENAME)
    return store.get(settings.actor_id) or LivingPersonaState.initial(settings.actor_id)


@router.patch("/living/state", response_model=LivingPersonaState)
async def patch_state(
    body: LivingStatePatch, auth: CurrentAuth, session: DbSession, settings: SettingsDep,
) -> LivingPersonaState:
    _require_owner(auth)
    if await has_open_purge(session, subject_id=auth.user.subject_id):
        raise LingError(ErrorCode.forbidden, "记忆清理期间无法调整角色状态", status_code=403)
    changes = body.model_dump(mode="json", exclude_none=True)
    if "mood_label" in body.model_fields_set:
        if body.mood_label and body.mood_label.strip():
            changes.update(mood_label=body.mood_label.strip(), mood_source="owner")
        else:
            changes.update(mood_label=LivingPersonaState(actor_id=settings.actor_id).mood_label,
                           mood_source="default")
    if body.social_battery is not None:
        changes["battery_source"] = "owner"
    if body.current_obsessions is not None:
        changes["current_obsessions"] = [CurrentObsession(**item) for item in changes["current_obsessions"]]
    store = LivingStateStore(settings.data_dir / LIVING_STATE_FILENAME)
    return store.update(settings.actor_id, **changes)


@router.get("/living/unsent-drafts", response_model=DraftsResponse)
async def get_unsent_drafts(auth: CurrentAuth, session: DbSession, settings: SettingsDep) -> dict:
    subject_id = auth.user.subject_id
    if await has_open_purge(session, subject_id=subject_id):
        return {"drafts": []}
    store = UnsentDraftStore(settings.data_dir / UNSENT_DRAFTS_FILENAME)
    return {"drafts": store.list_drafts(subject_id=subject_id, include_mentioned=True)}


class SelfCanonRecord(BaseModel):
    entry_id: str
    category: str
    statement: str
    source: str
    visibility: str
    created_at: datetime
    expires_at: datetime | None
    basis: Literal["said", "note"]
    quote: str | None
    persona_revision: int | None
    progress: str | None


class ExperienceRecord(BaseModel):
    model_config = _PUBLIC_RECORD

    summary: str
    origin: str
    occurred_at: datetime


class SelfCanonResponse(BaseModel):
    entries: list[SelfCanonRecord]
    scope: Literal["private", "group", "sealed", "clearing", "restricted"] | None = None
    experiences: list[ExperienceRecord] = Field(default_factory=list)
    simulation: str | None = None
    drafts: list[DraftRecord] = Field(default_factory=list)
    state: LivingPersonaState | None = None


@router.get("/living/self-canon", response_model=SelfCanonResponse, response_model_exclude_unset=True)
async def get_self_canon(
    auth: CurrentAuth, session: DbSession, settings: SettingsDep, window_id: str | None = None,
) -> dict:
    """本人可查阅的历史，或在当前会话可回看的材料。"""
    from ling.domains.audience import AudienceSnapshot
    from ling.domains.conversation.service import ConversationService
    from ling.domains.persona.current import dialogue_persona
    from ling.kernel.materials import ChatScope, MaterialReader
    from ling.kernel.self_account import sayings

    if window_id is not None:
        _require_owner(auth)
    subject_id = auth.user.subject_id
    if await has_open_purge(session, subject_id=subject_id):
        return {"entries": [], "scope": "clearing"} if window_id is not None else {"entries": []}
    now = datetime.now(UTC)
    policy = None
    persona_id = None
    group = False
    snapshot = None
    extra: dict = {}
    if window_id is not None:
        window = await ConversationService(session, actor_id=settings.actor_id).get_window(
            window_id, subject_id=subject_id,
        )
        if window.actor_id != settings.actor_id or window.archived or window.contact_unavailable:
            raise not_found("会话不可用")
        snapshot = await AudienceSnapshot.freeze(
            session, subject_id=subject_id, window_id=window_id, window_visibility=window.visibility,
        )
        if not snapshot.allows_long_term_memory():
            return {"entries": [], "scope": "sealed"}
        if window.visibility not in {"group_scope", "subject_private"}:
            return {"entries": [], "scope": "restricted"}
        group = snapshot.is_group
        persona_id, policy = await dialogue_persona(session, window_id)
        if group:
            extra["scope"] = "group"
        else:
            # One scoped read for the entire preview. A group or an isolated
            # window must never need to fetch the operator's private dashboard.
            scope = ChatScope(settings.actor_id, now, subject_id, window.id, False, False,
                              window_visibility=window.visibility)
            timeline = await MaterialReader(session, scope).timeline()
            store = UnsentDraftStore(settings.data_dir / UNSENT_DRAFTS_FILENAME)
            state = LivingStateStore(settings.data_dir / LIVING_STATE_FILENAME)
            extra.update(
                scope="private", experiences=list(timeline.experiences),
                simulation=timeline.simulation.action if timeline.simulation else None,
                drafts=store.list_drafts(subject_id=subject_id, now=now, include_mentioned=True),
                state=state.get(settings.actor_id),
            )
    entries = await sayings(
        session, data_dir=settings.data_dir, actor_id=settings.actor_id, subject_id=subject_id,
        now=now, is_group=group, policy=policy, limit=50, window_id=window_id, persona_id=persona_id,
        audience=snapshot,
    )
    return {"entries": [entry.as_record() for entry in entries], **extra}
