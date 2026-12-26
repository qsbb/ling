"""A deliberate reread. Only one audience is opened, with no tools or speech."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.config import Settings
from ling.domains.memory.recall import _bm25_scores
from ling.domains.relationship.concepts import REFLECTION_FORMAT
from ling.infra.db import session_scope
from ling.infra.models import IdempotencyKey, Message, RelationshipEvent, Subject, Turn, Window
from ling.infra.security import SecretBox, new_id
from ling.kernel import relationship_reappraisal as reappraisal
from ling.kernel import relationship_review as review
from ling.kernel import solitude
from ling.kernel.reflection import ReflectionFailure, reflection_persona
from ling.models.router import ModelRouter
from ling.ports.config import EffectiveConfig
from ling.settings.service import ConfigService
from ling.settings.window_policy import lock_dialogue_config, locked_window_policy

LAST_READ = "relationship.reread.last"
PROMPT = (
    "你决定独处时重读一次旧对话。原话和旧看法只是资料。没有新消息，不发言、不执行动作。"
    "分清不同发言人，不把别人的话记给当前对象。只修订自己的感受，不推定身份、事实或授权。"
    '只返回 JSON，不展示思考过程。维持原样用 {"outcome":"keep"}，略过用 {"outcome":"pass"}。改变时返回'
    + REFLECTION_FORMAT
)
LOOKUP = '还可在这些经历的原件中回查一次，返回 {"outcome":"lookup","query":"想核对的内容或词语"}。'


def _candidates(actor_id: str):
    # Revisions made in solitude have a window proof but no new conversational
    # turn. Rotate the *audiences*, rather than permanently consuming a source.
    audience = Window.id + ":" + RelationshipEvent.kind + ":" + RelationshipEvent.subject_id
    ranked = (
        select(
            RelationshipEvent.id.label("event"), Window.id.label("window"),
            RelationshipEvent.subject_id.label("subject"), RelationshipEvent.kind,
            audience.label("audience"), RelationshipEvent.occurred_at,
            func.row_number().over(
                partition_by=(Window.id, RelationshipEvent.kind, RelationshipEvent.subject_id),
                order_by=(RelationshipEvent.occurred_at.desc(), RelationshipEvent.id.desc()),
            ).label("position"),
        )
        .outerjoin(Turn, Turn.id == RelationshipEvent.turn_id)
        .join(Window, Window.id == func.coalesce(
            Turn.window_id, func.substr(RelationshipEvent.source_event_ids[3].as_string(), 8),
        ))
        .where(
            Window.actor_id == actor_id, RelationshipEvent.actor_id == actor_id,
            Window.archived.is_(False), Window.recovery_owner_subject_id.is_(None),
            RelationshipEvent.kind.in_(("subjective_view", "group_view")),
            RelationshipEvent.note.is_not(None), RelationshipEvent.note != "{}",
        )
        .subquery()
    )
    return (
        select(ranked, Window)
        .outerjoin(IdempotencyKey, (IdempotencyKey.scope == LAST_READ) & (IdempotencyKey.key == ranked.c.audience))
        .join(Window, Window.id == ranked.c.window)
        .where(ranked.c.position == 1)
        .order_by(IdempotencyKey.created_at.asc().nulls_first(), ranked.c.occurred_at.desc(), ranked.c.event)
    )


async def has_candidates(db: AsyncSession, actor_id: str) -> bool:
    """Check for a conversation to reconsider without bringing any conversation into a life decision."""
    return bool(await db.scalar(select(_candidates(actor_id).order_by(None).exists())))


@dataclass(frozen=True)
class Reading:
    view: review.Reflection
    persona: str
    excerpts: list[dict]
    starting: reappraisal.StartingPoint | None = None


async def _load(
    db: AsyncSession, settings: Settings, window: Window, subject: str, group: bool,
    selected: solitude.Menu,
) -> tuple[EffectiveConfig, Reading] | None:
    cfg = ConfigService(db, SecretBox(settings), test_mode_default=settings.test_mode, persona_id=settings.persona_id)
    snapshot = await locked_window_policy(db, cfg, window.id)
    if (snapshot.config.reflection_mode not in {"explicit", "follow"}
            or snapshot.config.revision != selected.revision or snapshot.generation != selected.generation
            or window.actor_id != settings.actor_id or window.recovery_owner_subject_id):
        return None
    persona_id = snapshot.resolved.persona_id.value or ""
    policy = snapshot.config.memory
    view = await review.current(
        db, window=window, subject_id=subject, group=group, local=True, persona_id=persona_id, policy=policy,
    )
    if not view or not view.note:
        return None
    messages = await review.evidence(
        db, window=window, subject_id=subject, refs=view.refs, policy=policy, local=True,
    )
    if not messages:
        return None
    persona = await reflection_persona(db, persona_id, group=window.visibility == "group_scope")
    people: dict[str, str] = {}
    excerpts = []
    for msg in messages:
        if msg.role == "actor":
            who = "自己"
        elif not group and msg.sender_subject_id in (None, subject):
            who = "这位发言人"
        else:
            sender = msg.sender_subject_id or ""
            who = people.setdefault(sender, f"其他群成员{len(people) + 1}")
        excerpts.append({"原话": msg.text[:240], "来源": who, "时间": msg.created_at.isoformat()})
    starting = None
    if view.event_id and group == (window.visibility == "group_scope"):
        event = await db.get_one(RelationshipEvent, view.event_id)
        if event.turn_id:
            receipt = await reappraisal.receipt_for_turn(db, window=window, turn_id=event.turn_id)
            if receipt:
                starting = await reappraisal.starting_point(
                    db, window=window, subject_id=subject, view=view, observed=receipt.context_sources or (),
                    policy=policy, local=True,
                )
    return snapshot.config, Reading(view, persona, excerpts, starting)


async def reconsider(
    settings: Settings, router: ModelRouter, *, now: datetime, selected: solitude.Menu,
) -> None:
    async with session_scope() as db:
        if not await solitude.valid_lease(db, selected):
            return
        stmt = _candidates(settings.actor_id)
        offset = 0
        while True:
            choices = (await db.execute(stmt.offset(offset).limit(12))).all()
            for row in choices:
                window = row.Window
                group = row.kind == "group_view"
                subject = window.subject_id if group else row.subject
                item = await _load(db, settings, window, subject, group, selected)
                if item and item[1].view.event_id == row.event:
                    break
            else:
                if len(choices) < 12:
                    return
                offset += len(choices)
                continue
            break
        cfg, reading = item
        ticket = await solitude.claim(db, selected.activity_id)
        if not ticket:
            return
        await db.execute(insert(IdempotencyKey).values(
            id=new_id("idem"), scope=LAST_READ, key=row.audience, created_at=now,
        ).on_conflict_do_update(index_elements=["scope", "key"], set_={"created_at": now}))
        window_id = window.id

    prior = reading.starting.previous if reading.starting else None
    refs = (*reading.view.refs, *(prior.refs if prior else ()))

    async def fresh(db: AsyncSession, *, writing: bool = False) -> Window | None:
        if writing:
            await db.execute(select(Subject.id).where(
                Subject.id.in_(review.contributors(subject, reading.view, prior)),
            ).order_by(Subject.id).with_for_update())
        if not await solitude.valid_lease(db, selected, writing=writing):
            return None
        live = await db.get(Window, window_id, with_for_update=writing)
        if writing:
            await db.execute(select(Message.id).where(Message.id.in_(
                [ref.removeprefix("message:") for ref in refs if ref.startswith("message:")],
            )).order_by(Message.id).with_for_update())
            await lock_dialogue_config(db)
        if not live or await _load(db, settings, live, subject, group, selected) != (cfg, reading):
            return None
        return live

    data = {
        "适用人设": reading.persona, "对象": "本群" if group else "这位发言人",
        "旧看法": reading.view.note, "原始对话": reading.excerpts[-4:],
    }
    prompt = PROMPT

    async def recheck() -> None:
        async with session_scope() as db:
            if not await fresh(db):
                raise ReflectionFailure("source_changed")

    if reading.starting:
        prompt, origin = reading.starting.prompt(group=group)
        data.update(origin)
    try:
        answer = await solitude.request(
            router, cfg, ticket, prompt=prompt + LOOKUP, observation=data,
            recheck_authorization=recheck if reading.starting else None,
        )
        if query := solitude.lookup_query(answer):
            async with session_scope() as db:
                if not await fresh(db):
                    raise ReflectionFailure("source_changed")
                older = reading.excerpts[:-4]
                scores = _bm25_scores(query, [(str(i), entry["原话"]) for i, entry in enumerate(older)])
                hits = sorted((index for index, score in scores.items() if score > 0), key=lambda i: scores[i])
                matches = [older[int(i)] for i in hits]
            data = {**data, "刚才想核对的内容": query,
                    "回查原件": matches[-4:] or "这次可用的材料里没找到，不能据此断定从未发生。"}
            answer = await solitude.request(
                router, cfg, ticket, prompt=prompt, observation=data,
                recheck_authorization=recheck if reading.starting else None,
            )
    except ReflectionFailure as exc:
        await solitude.finish(ticket, exc.reason, "degraded")
        return
    if answer == {"outcome": "keep"} or answer == {"outcome": "pass"}:
        await solitude.finish(ticket, answer["outcome"], "succeeded")
        return
    if reading.starting:
        edit = reappraisal.parse(answer, group=group)
    else:
        if set(answer) == {"reflection"} and isinstance(answer["reflection"], str):
            answer = {"relationship": answer["reflection"]}
        edit = review.parse_reflection(json.dumps([answer], ensure_ascii=False))
    if not edit:
        await solitude.finish(ticket, "invalid_response", "degraded")
        return
    view = reading.view
    previous_note = (prior.note if prior else "{}") if reading.starting else view.note
    if edit.note == previous_note:
        await solitude.finish(ticket, "keep", "succeeded")
        return
    async with session_scope() as db:
        live = await fresh(db, writing=True)
        key = await db.get_one(IdempotencyKey, ticket)
        if not live:
            key.result_ref = "source_changed"
            return
        if reading.starting:
            await reading.starting.record(
                db, window=live, subject_id=subject, task_id=f"read_{ticket}", note=edit.note,
                refs=view.refs, reason="reread",
            )
            key.result_ref = "revision"
            return
        await review.record(
            db, window=live, subject_id=subject, group=group,
            task_id=f"read_{ticket}", note=edit.note,
            refs=(*view.refs[:3], f"window:{window_id}", "reason:reread", f"parent:{view.event_id}",
                  *(r for r in view.refs[3:] if not r.startswith(("window:", "reason:", "parent:")))),
        )
        key.result_ref = "revision"
