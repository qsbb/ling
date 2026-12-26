"""One transaction per study checkpoint. No connection held during a model call."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from ling.config import Settings
from ling.domains.private_study import Notebook, canonical, previous_method, sha256
from ling.infra.db import session_scope
from ling.infra.private_practice import PrivatePracticeRow
from ling.kernel import private_practice as practice
from ling.kernel.behavior import request_behavior
from ling.models.router import ModelRouter
from ling.ports.config import EffectiveConfig
from ling.ports.model import ModelError, ModelErrorKind, ModelTarget

PROFILE = "life.action"
PLAN = "study_plan"


@dataclass(frozen=True)
class Route:
    target: ModelTarget
    key: str
    label: str


def route_for(cfg: EffectiveConfig) -> Route | None:
    resolved = cfg.resolve_profile(PROFILE)
    if not (resolved.usable and resolved.provider_id and resolved.model_id):
        return None
    provider = cfg.providers[resolved.provider_id]
    target = ModelTarget(provider.provider_id, resolved.model_id, PROFILE, cfg.revision)
    # Pin the endpoint, without disclosing paths or query parameters in the approval UI.
    key = sha256(canonical([PROFILE, provider.kind, provider.base_url, target.provider_id, target.model_id]))
    host = urlsplit(provider.base_url or "").hostname
    return Route(target, key, target.label + (f" · {host}" if host else ""))


def schedule(db: AsyncSession, row: PrivatePracticeRow, book: Notebook, now: datetime) -> None:
    assert book.due is not None
    book.step += 1
    row.study = book.model_dump(mode="json", exclude_none=True)
    row.error_code = None
    row.lease_until = row.lease_token = None
    practice.enqueue(db, row, phase=f"study_{book.step}", available_at=book.due, now=now)


async def _materials(
    db: AsyncSession, row: PrivatePracticeRow, book: Notebook, persona: tuple[str, int],
) -> dict[str, str] | None:
    if (
        row.fingerprint != practice.request_digest(
            row.title, row.timezone, row.begins_at, row.ends_at, row.sources, book,
        )
        or (sha256(book.problem) if book.problem else None) != book.problem_sha256
    ):
        return None
    texts = {}
    if book.previous:
        prior = await previous_method(
            db, book.previous, actor=row.actor_id, owner=row.owner_id, subject=row.subject_id,
        )
        if not prior or (prior[0].persona_id, prior[0].persona_revision) != persona:
            return None
        texts["P1"] = prior[1]
    for item in row.sources:
        if item["id"] != "P1":
            texts[item["id"]] = item.get("excerpt", "")
        text = texts.get(item["id"])
        if not text or sha256(text) != item["sha256"]:
            return None
    return texts


def _plan(
    result: dict, row: PrivatePracticeRow, now: datetime, cfg: EffectiveConfig,
    persona: dict, route: Route, book: Notebook,
) -> None:
    if result == {"action": "skip"}:
        practice.finish(row, "skipped", now)
        return
    minutes = result.get("after_minutes")
    if (
        set(result) != {"action", "after_minutes"} or result["action"] != "schedule"
        or type(minutes) is not int or not 0 <= minutes < (row.ends_at-row.begins_at).total_seconds()/60
    ):
        practice.finish(row, "failed", now, code="invalid_model_output" if result else "model_unavailable")
        return
    book.model_key, book.model = route.key, route.label
    row.study = book.model_dump(mode="json", exclude_none=True)
    row.state, row.scheduled_at = "proposed", row.begins_at + timedelta(minutes=minutes)
    row.persona_id, row.persona_revision = cfg.persona_id, persona["revision"]
    row.lease_token = row.lease_until = None


async def perform_study(
    settings: Settings, router: ModelRouter | None, *, task_id: str, phase: str,
    clock: Callable[[], datetime],
) -> None:
    planning = phase == PLAN
    token = str(uuid4())

    async def current(db: AsyncSession, *, initial: bool = False):
        row = await db.get(PrivatePracticeRow, task_id, with_for_update=True)
        if (
            not row or row.actor_id != settings.actor_id or not row.study or row.error_code
            or row.state != ("proposing" if planning else "scheduled")
            or (not initial and row.lease_token != token)
        ):
            return None
        book = Notebook.model_validate(row.study)
        now = clock()
        if not planning and (
            phase != f"study_{book.step}" or not row.scheduled_at or not book.due
            or now < row.scheduled_at or now < book.due
        ):
            return None
        if initial and row.lease_until and row.lease_until > now:
            raise RuntimeError("private_practice_lease_busy")
        deadline = row.begins_at if planning else row.ends_at
        if now >= deadline:
            practice.finish(row, "expired", now)
            return None
        if (practice.emergency_stopped(settings) or await practice._load_owner(db, row) is None
                or not planning and (not row.granted_at or book.grant != practice.approval_digest(row))):
            practice.finish(row, "cancelled", now, code="authorization_withdrawn")
            return None

        cfg, persona = await practice._snapshot(db, settings, for_study=True)
        route = route_for(cfg)
        identity = (cfg.persona_id, int(persona["revision"]))
        if not planning and identity != (row.persona_id, row.persona_revision):
            practice.finish(row, "cancelled", now, code="persona_changed")
            return None
        if route is None or (not planning and route.key != book.model_key):
            practice.finish(row, "cancelled", now, code="model_changed")
            return None
        if not initial and (
            route.key != original_route.key or identity != original_identity or row.study != original_book
        ):
            practice.finish(row, "cancelled", now, code="proposal_changed")
            return None
        texts = await _materials(db, row, book, identity)
        if not texts:
            practice.finish(row, "failed", now, code="source_changed")
            return None
        if clock() >= deadline:
            practice.finish(row, "expired", clock())
            return None
        return row, book, cfg, persona, route, texts, deadline

    async with session_scope() as db:
        first = await current(db, initial=True)
        if not first:
            return
        row, book, cfg, persona, route, texts, deadline = first
        original_route, original_identity, original_book = route, (cfg.persona_id, persona["revision"]), row.study
        now = clock()
        timeout = min(cfg.providers[route.target.provider_id].timeout_seconds, (deadline - now).total_seconds())
        row.lease_token = token
        row.lease_until = now + max(practice.LEASE_TTL, timedelta(seconds=timeout + 1))
        if planning:
            zone = ZoneInfo(row.timezone)
            prompt = practice.PLAN_PROMPT
            data = {
                "研习方向": row.title, "角色": persona, "时区": row.timezone,
                "当前时间": now.astimezone(zone).isoformat(),
                "可用窗口": [dt.astimezone(zone).isoformat() for dt in (row.begins_at, row.ends_at)],
            }
        else:
            prompt, data = book.request(row, now, persona, texts)

    async def recheck() -> None:
        async with session_scope() as db:
            valid = await current(db) is not None
        if not valid:
            raise ModelError(ModelErrorKind.unavailable, "本次练习授权已失效", retriable=False)

    result: dict = {}
    failure: list[str] = []
    if router:
        try:
            await recheck()
        except ModelError:
            return
        result = await request_behavior(
            router, cfg, prompt=prompt, observation=data, profile=PROFILE, timeout=timeout,
            limit=8192, require_stop=True, pinned_target=route.target, recheck_authorization=recheck,
            on_failure=failure.append,
        )

    async with session_scope() as db:
        checked = await current(db)
        if not checked:
            return
        row, book, cfg, persona, route, texts, _ = checked
        now = clock()
        if planning:
            _plan(result, row, now, cfg, persona, route, book)
            return
        try:
            state = book.advance(result, texts, now, row.ends_at)
        except ValueError:
            # Preserve the last committed stage. Only a new explicit retry re-enqueues it.
            row.lease_token = row.lease_until = None
            row.error_code = (
                "model_unavailable" if router is None or failure in (["timeout"], ["error"])
                else "invalid_model_output"
            )
            return
        if state == "scheduled":
            schedule(db, row, book, now)
            return
        if state == "verified":
            row.artifact = book.artifact(row)
            row.artifact_sha256 = sha256(row.artifact)
        row.study = book.model_dump(mode="json", exclude_none=True)
        practice.finish(row, state, now)
