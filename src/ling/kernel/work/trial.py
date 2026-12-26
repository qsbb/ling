"""One author's answer to one direct reply, within its existing invitation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import Field
from sqlalchemy import delete, update

from ling.domains.agenda.observation_sources import autonomous_life_epoch
from ling.domains.delivery_keys import digest
from ling.domains.work import service
from ling.domains.work.contracts import Strict
from ling.domains.work.service import ensure
from ling.infra.memory_privacy import has_open_purge
from ling.infra.models import Message, Subject, Window, WorkRow
from ling.infra.security import SecretBox, new_id
from ling.infra.work_trial import WorkTrial
from ling.kernel import solitude
from ling.kernel.work import boundaries, invitation, invitation_context, trial_text
from ling.ports.config import EffectiveConfig

ACTIVE = {"pending", "writing"}


class Approval(Strict):
    confirm: Literal["one_trial_of_this_edition"]
    reply_id: str = Field(min_length=1, max_length=64)
    expected: str = Field(pattern=r"^[a-f0-9]{64}$")


@dataclass(frozen=True)
class Exchange:
    edition: invitation.Edition
    parent: Message
    cfg: EffectiveConfig
    persona: dict
    stamp: str
    replies: list[Message]
    blocked: str | None

    @property
    def body(self) -> str:
        return self.edition.draft.data["body"]

    @property
    def model(self) -> str:
        route = self.cfg.resolve_profile("life.action")
        return f"{route.provider_id} / {route.model_id}"

    def parts(self, msg: Message) -> dict[str, str]:
        return invitation_context.reply_parts(msg.text, self.body)

    def source(self, msg: Message) -> str:
        return digest([
            self.edition.event.data["basis"], self.parent.id, self.parent.text, self.parent.turn_id,
            self.parent.attempt, msg.id, msg.sequence, msg.turn_id, msg.attempt, msg.sender_subject_id,
            msg.window_id, msg.created_at.astimezone(UTC).isoformat(), msg.text,
        ])

    def token(self, msg: Message) -> str:
        return digest([self.source(msg), self.stamp, self.edition.work.source.get("trial_nonce")])

    def selected(self, row: WorkTrial, now: datetime) -> Message | None:
        if (row.expires_at <= now or row.invitation_id != self.parent.id
                or row.invitation_seq != self.edition.event.seq
                or row.id != self.edition.work.source.get("trial_nonce")):
            return None
        msg = next((r for r in self.replies if r.id == row.reply_id), None)
        if not msg or row.source != self.source(msg):
            return None
        if row.state in ACTIVE and (self.blocked or row.authorization != self.token(msg)):
            return None
        return msg


async def exchange(db, settings, user, edition, parent, now, *, chosen=None) -> Exchange:
    cfg = await solitude.config(db, settings)
    window = await db.get(Window, parent.window_id)
    person = await db.get(Subject, user.subject_id)
    blocked = None
    latest = None
    replies = []
    policy = cfg.memory
    if (not window or not person or person.trust_level == "stranger" or policy.max_injected_memories <= 0
            or policy.records_on_request or await has_open_purge(db, subject_id=user.subject_id)):
        blocked = "当前会话或记忆设置不允许使用回复。"
    else:
        latest, messages = await invitation_context.trial_replies(
            db, window, person, cfg.persona_id, parent, now, policy, chosen=chosen,
        )
        body = edition.draft.data["body"]
        replies = [msg for msg in messages if invitation_context.reply_parts(msg.text, body)["comment"].strip()]
    epoch = await autonomous_life_epoch(db, settings.actor_id)
    revision, options = await service.policy(db, settings.actor_id)
    permit = boundaries.permit(settings, parent)
    route = cfg.resolve_profile("life.action")
    if epoch is None or not options.enabled:
        blocked = "自主生活或持续事项已暂停。"
    elif permit is None:
        blocked = "已急停，暂时不能试改。"
    elif not route.usable:
        blocked = "当前没有可用的自主行动模型。"
    persona, author = await boundaries.persona_view(db, cfg)
    stamp = digest([
        user.id, user.subject_id, latest, epoch, revision, permit, author,
        cfg.revision, await solitude.generation(db), route.provider_id, route.model_id,
    ])
    return Exchange(edition, parent, cfg, persona, stamp, replies, blocked)


def _reply(view: Exchange, msg: Message) -> dict:
    return {"id": msg.id, "at": msg.created_at, **view.parts(msg)}


async def inspect(db, settings, user, edition, parent, now):
    row = await db.get(WorkTrial, edition.work.id)
    view = await exchange(db, settings, user, edition, parent, now, chosen=row.reply_id if row else None)
    if not row:
        return {
            "blocked": view.blocked, "model": None if view.blocked else view.model,
            "choices": [] if view.blocked else [
                {**_reply(view, msg), "expected": view.token(msg)} for msg in view.replies
            ],
        }
    ensure(row.owner_id == user.id and row.subject_id == user.subject_id)
    status = dict(id=row.id, state=row.state, created_at=row.created_at,
                  expires_at=row.expires_at, finished_at=row.finished_at)
    msg = view.selected(row, now)
    if not msg:
        return {"trial": {**status, "state": "changed"}}
    result = {}
    if row.state in {"keep", "skip", "revise"}:
        checked = trial_text.review(SecretBox(settings), row, view.body)
        if not checked:
            return {"trial": {**status, "state": "invalid"}}
        result = checked
    return {"trial": {**status, "reply": _reply(view, msg), **result}}


async def allow(db, settings, user, edition, parent, expires, now, command: Approval):
    """The edition is already locked for writing, including across devices."""
    work = edition.work
    ensure(not await db.get(WorkTrial, work.id), "已允许过一次试改，请先核对结果。")
    view = await exchange(db, settings, user, edition, parent, now, chosen=command.reply_id)
    if view.blocked:
        raise service.Conflict(view.blocked)
    chosen = next(iter(view.replies), None)
    if not chosen or view.token(chosen) != command.expected:
        raise service.Conflict("回复或许可已变化，请重新选择。")
    # Consume the preview even if the source is later deleted. Leave the
    # author's cursor, activity order and last-modified time untouched.
    trial_id = new_id("trial")
    await db.execute(update(WorkRow).where(WorkRow.id == work.id).values(
        source={**work.source, "trial_nonce": trial_id}, updated_at=WorkRow.updated_at,
    ).execution_options(synchronize_session="fetch"))
    db.add(WorkTrial(
        id=trial_id, work_id=work.id, invitation_seq=edition.event.seq, invitation_id=parent.id,
        actor_id=work.actor_id, subject_id=user.subject_id, owner_id=user.id, reply_id=chosen.id,
        source=view.source(chosen), authorization=view.token(chosen), state="pending", created_at=now,
        expires_at=min(expires, chosen.created_at + timedelta(days=view.cfg.memory.max_retention_days)),
    ))
    return {"id": trial_id, "state": "pending"}


async def withdraw(db, user, edition, trial_id):
    removed = await db.scalar(delete(WorkTrial).where(
        WorkTrial.work_id == edition.work.id, WorkTrial.invitation_seq == edition.event.seq,
        WorkTrial.owner_id == user.id, WorkTrial.subject_id == user.subject_id,
        WorkTrial.id == trial_id,
    ).returning(WorkTrial.id))
    ensure(removed, "试改已变化，请刷新核对。")
    return {"withdrawn": True}
