"""One invitation to read a reviewed private edition in the owner's own Web chat.

The work stays private. Its event holds permission, the contact owns deliberation
and dispatch, and an actual message in the bound chat is the receipt for reading.
Neither the outbox nor the permission stores a copy of the manuscript.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from pydantic import AwareDatetime, Field, StrictInt
from sqlalchemy import delete, or_, select, update

from ling.domains.agenda.observation_sources import agenda_contact_paused
from ling.domains.agenda.original_expression import (
    WORK_INVITATION,
    invitation_need,
    opportunity_source,
)
from ling.domains.delivery_keys import digest
from ling.domains.relationship.preferences import share_pause
from ling.domains.work import grants, service
from ling.domains.work.contracts import Strict
from ling.domains.work.service import ensure
from ling.infra.memory_privacy import active_message
from ling.infra.models import (
    Message,
    OutboxEvent,
    ProactiveDraftBinding,
    ProactiveOpportunity,
    WorkEvent,
    WorkRow,
)
from ling.infra.security import SecretBox, new_id
from ling.infra.work_trial import WorkTrial
from ling.kernel import life_creation, solitude
from ling.kernel.scheduled_contact import (
    invitation_windows,
    original_expression_recipient,
    planned_target,
    register_independent_contact,
)
from ling.settings.service import ConfigService, published_dialogue_policy
from ling.settings.window_policy import locked_window_policy


class Approval(Strict):
    confirm: Literal["invite_to_this_private_edition"]
    window_id: str = Field(min_length=1, max_length=64)
    revision: int = Field(ge=1, strict=True)
    version: int = Field(ge=1, strict=True)
    ref: int = Field(ge=1, strict=True)
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    # Same maximum as a single approved original expression.
    excerpt: str = Field(default="", max_length=220)
    expires_at: AwareDatetime


class BookmarkChange(Strict):
    """Two code point offsets in the exact authorized edition, never a copy of the text."""

    expected: tuple[StrictInt, StrictInt] | None
    bookmark: tuple[StrictInt, StrictInt] | None


@dataclass(frozen=True)
class Edition:
    work: WorkRow
    event: WorkEvent
    draft: WorkEvent
    excerpt: str
    grant: str

    @property
    def bookmark(self) -> tuple[int, int] | None:
        record = self.work.source.get("bookmark")
        if record and record["grant"] == self.event.seq:
            return record["start"], record["end"]
        return None


async def set_bookmark(db, edition: Edition, change: BookmarkChange) -> None:
    """The caller holds the work lock. A second reader may have moved the bookmark."""
    work, current = edition.work, edition.bookmark
    if current == change.bookmark:
        return
    ensure(current == change.expected, "书签已在别处更新，请重新打开作品")
    source = dict(work.source)
    if change.bookmark is None:
        source.pop("bookmark", None)
    else:
        start, end = change.bookmark
        body = edition.draft.data["body"]
        if not (0 <= start < end <= len(body) and body[start:end].strip()):
            raise ValueError("请在这一稿中选一段文字")
        source["bookmark"] = {"grant": edition.event.seq, "start": start, "end": end}
    # A reader's place is not an author activity. Preserve the work cursor,
    # timestamp and order in the author's next selection of recent works.
    await db.execute(update(WorkRow).where(WorkRow.id == work.id).values(
        source=source, updated_at=WorkRow.updated_at,
    ))


def eligible(work) -> bool:
    ref = work.progress.get("verified")
    return bool(
        "inspiration" in work.source and work.state == "completed"
        and work.delivery.get("state") == "none" and work.progress.get("verification")
        and ref and work.progress.get("latest") == ref
    )


async def _reader(db, subject, uid=None):
    reader = await grants.reader(db, subject, uid)
    return reader if reader and await grants.principal(db, subject) else None


async def _same_role(db, settings, work, window):
    if window.channel != "web" or window.visibility != "subject_private" or window.recovery_owner_subject_id:
        return False
    config = ConfigService(db, SecretBox(settings), test_mode_default=settings.test_mode,
                           persona_id=settings.persona_id)
    policy = await locked_window_policy(db, config, window.id)
    return policy.resolved.persona_id.value == work.source["inspiration"]["persona"]


def _basis(work, draft, event, row, reader):
    return digest([
        work.actor_id, work.id, work.revision, work.fingerprint, work.source["inspiration"],
        draft.seq, draft.data["digest"], work.progress["verification"],
        event.seq, event.data["excerpt"], reader, row.id, row.subject_id, row.target_window_id,
        row.source_consent_revision, row.source_target_fingerprint, row.expires_at.astimezone(UTC).isoformat(),
    ])


async def _unavailable(db, settings, work, user, now):
    """The form and the approval must agree, even if settings changed mid-preview."""
    if not settings.autonomous_life_enabled:
        return "自主生活尚未启用"
    if not settings.agenda_observation_enabled:
        return "日程观察尚未启用"
    policy = await published_dialogue_policy(db)
    if not policy.proactive_delivery_enabled or policy.proactive_daily_limit <= 0:
        return "主动投递已关闭或每日额度为零"
    if (await agenda_contact_paused(db, work.actor_id)
            or (await share_pause(db, user.subject_id, now=now)).paused):
        return "主动分享或日程联系已暂停"
    # Withdrawing the reader's grant leaves the original dispatch intact.
    # A fresh event must not become a second way to send an unresolved invitation.
    pending = await db.scalar(select(ProactiveOpportunity.id).join(
        WorkEvent, WorkEvent.data["opportunity"].astext == ProactiveOpportunity.id,
    ).where(
        WorkEvent.work_id == work.id, WorkEvent.kind == "invitation_withdrawn",
        WorkEvent.revision == work.revision, ProactiveOpportunity.actor_id == work.actor_id,
        or_(ProactiveOpportunity.state.in_(("dispatching", "uncertain")),
            ProactiveOpportunity.delivery_state == "uncertain"),
    ).limit(1))
    if pending:
        return "上一次邀请的发送结果仍待核实"
    return None


async def allow(db, settings, work, user, request: Approval, key: str, now: datetime) -> WorkEvent:
    """Serialize on the work. The client must have the exact version it previewed."""
    command = digest(["owner", key])
    fingerprint = digest([user.id, request.model_dump(mode="json")])
    prior = await db.scalar(select(WorkEvent).where(WorkEvent.work_id == work.id, WorkEvent.command == command))
    if prior:
        ensure(prior.kind == "invitation_allowed" and prior.data["fingerprint"] == fingerprint, "重复命令参数不同")
        return prior
    ensure(request.expires_at > now, "请设置将来的截止时间")
    ensure(eligible(work) and request.version == work.cursor and request.revision == work.revision
           and request.ref == work.progress["verified"], "请重新打开并核对定稿")
    ensure(not work.source.get("invitation"), "本稿已有邀请许可，请先撤回")
    if reason := await _unavailable(db, settings, work, user, now):
        raise service.Conflict(reason)
    ensure(await life_creation.work_current(db, settings, work, now, lock=True)
           and await service.current(db, work), "本稿的来源或核对记录已变化")
    draft = await service.artifact(db, work, request.ref)
    ensure(draft and draft.data["digest"] == request.digest, "请重新打开并核对定稿")
    offset = draft.data["body"].find(request.excerpt)
    ensure(offset >= 0 and (not request.excerpt or request.excerpt.strip()), "摘录必须是这一稿中的连续原文")
    reader = await _reader(db, user.subject_id, user.id)
    window = await service.private(db, work.actor_id, user.subject_id, request.window_id)
    route = await original_expression_recipient(
        db, actor=work.actor_id, window_id=request.window_id, subject_id=user.subject_id, now=now,
    )
    if not reader or not window or not route or not await _same_role(db, settings, work, window):
        raise service.Conflict("请选择同一角色、已允许主动联系的本人 Web 私聊")
    event = service.record(db, work, "invitation_allowed", {
        "fingerprint": fingerprint, "ref": draft.seq, "excerpt": [offset, len(request.excerpt)],
    }, command=command)
    oid = await register_independent_contact(
        db, work.actor_id, route, f"{WORK_INVITATION}{work.id}:{event.seq}", now, request.expires_at,
    )
    ensure(oid, "本次邀请已登记")
    row = await db.get_one(ProactiveOpportunity, oid)
    # The event sequence orders local history. Two restores of the same backup
    # can reuse it. Preserve the original grant identifier even on a later retry.
    event.data = {**event.data, "opportunity": oid, "basis": _basis(work, draft, event, row, reader)}
    work.source = {**work.source, "invitation": {"event": event.seq, "opportunity": oid}}
    db.add(OutboxEvent(id=new_id("outbox"), topic="proactive.scheduled", payload={}, available_at=now))
    return event


async def authorized(db, settings, row, now, *, lock=False, uid=None) -> Edition | None:
    """Check the original event at each use, even after a contact has been sent."""
    ref = opportunity_source(row)
    if (not ref or not invitation_need(ref) or row.actor_id != settings.actor_id or row.expires_at <= now
            or row.not_before is None or row.output_modality != "text"):
        return None
    wid, _, seq = ref.removeprefix(WORK_INVITATION).partition(":")
    work = await db.get(WorkRow, wid, populate_existing=True, with_for_update={"read": True} if lock else None)
    if (
        not work or not eligible(work) or work.actor_id != row.actor_id
        or work.source.get("invitation") != {"event": int(seq), "opportunity": row.id}
    ):
        return None
    event = await db.get(WorkEvent, (wid, int(seq)), populate_existing=True)
    if (not event or event.kind != "invitation_allowed" or event.revision != work.revision
            or event.data.get("opportunity", row.id) != row.id
            or event.data.get("ref") != work.progress["verified"]):
        return None
    reader = await _reader(db, row.subject_id, uid)
    target = await planned_target(db, row, now)
    if (not reader or not target or not await life_creation.work_current(db, settings, work, now, lock=lock)
            or not await _same_role(db, settings, work, target[0]) or not await service.current(db, work)):
        return None
    draft = await service.artifact(db, work, event.data["ref"])
    if not draft or event.data.get("basis") != _basis(work, draft, event, row, reader):
        return None
    offset, size = event.data["excerpt"]
    return Edition(work, event, draft, draft.data["body"][offset:offset + size], grant=row.id)


def _legacy_grant(event: WorkEvent, grant: str) -> bool:
    """Only permissions created before the separate identifier accepted a sequence."""
    return event.kind == "invitation_allowed" and "opportunity" not in event.data and grant == str(event.seq)


async def withdraw(db, work, grant: str):
    """The event pointer is authoritative even when a worker already holds its claim."""
    item = work.source.get("invitation")
    if not item:
        return False
    if item["opportunity"] != grant:
        event = await db.get(WorkEvent, (work.id, item["event"]))
        if not event or not _legacy_grant(event, grant):
            return False
    work.source = {**work.source, "invitation": None}
    work.source.pop("bookmark", None)
    if work.source.pop("trial_nonce", None):
        # Older backup images predate the independent trial table.
        await db.execute(delete(WorkTrial).where(WorkTrial.work_id == work.id))
    service.record(db, work, "invitation_withdrawn", dict(item))
    # An in-flight claim belongs to the dispatcher. It must settle its own quota
    # after checking the event pointer in the transaction that writes to Web.
    row = await db.scalar(select(ProactiveOpportunity).where(
        ProactiveOpportunity.id == item["opportunity"], ProactiveOpportunity.actor_id == work.actor_id,
        ProactiveOpportunity.state.in_(("candidate", "drafting", "bound_candidate")),
        ProactiveOpportunity.delivery_operation_id.is_(None), ProactiveOpportunity.delivery_state.is_(None),
    ).with_for_update(skip_locked=True).execution_options(populate_existing=True))
    if row:
        row.state, row.rejected_reason, row.draft_text = "rejected", "作品邀请许可已撤回", None
        binding = await db.get(ProactiveDraftBinding, row.id)
        if binding and binding.state in {"preparing", "generating", "ready"}:
            await db.delete(binding)
    return True


async def receipt(db, row):
    """A proposed turn, a matching phrase or a 'sent' flag alone is not a receipt."""
    if row.state != "sent" or not row.sent_at or row.rejected_reason != "web" or not row.draft_text:
        return None
    binding = await db.get(ProactiveDraftBinding, row.id, populate_existing=True)
    if not binding or binding.state != "ready" or binding.target_window_id != row.target_window_id:
        return None
    meta = binding.snapshot or {}
    if not meta.get("turn_id") or not meta.get("message_id") or (meta.get("activity_context") or {}).get("action") != row.id:
        return None
    return await db.scalar(select(Message).where(
        Message.id == meta["message_id"], Message.window_id == row.target_window_id,
        Message.turn_id == meta["turn_id"], Message.attempt == meta.get("turn_attempt"),
        Message.role == "actor", Message.text == row.draft_text, Message.delivery_confirmed_at.is_not(None),
        Message.origin == "simulated", Message.recovery_record_only.is_(False), active_message(),
    ).execution_options(populate_existing=True))


async def quoted_invitation(db, window, subject_id, persona_id, quoted) -> bool:
    """Identify a sent invitation in this chat without reopening the manuscript.

    Closing a grant ends access to the work. The message itself can still
    be quoted until it is removed, just like other delivered messages.
    """
    if not quoted or quoted.role != "actor" or quoted.origin != "simulated" or not quoted.turn_id:
        return False
    original = await sent_invitation(db, window, subject_id, persona_id, quoted.message_id)
    return bool(original and original.turn_id == quoted.turn_id
                and original.attempt == quoted.attempt and original.text == quoted.text)


async def sent_invitation(db, window, subject_id, persona_id, message_id: str) -> Message | None:
    """Find just the confirmed message. This does not grant access to the work."""
    if (
        not persona_id or window.channel != "web" or window.visibility != "subject_private"
        or window.subject_id != subject_id or window.recovery_owner_subject_id
    ):
        return None
    meta = ProactiveDraftBinding.snapshot
    row = await db.scalar(select(ProactiveOpportunity).join(
        ProactiveDraftBinding, ProactiveDraftBinding.opportunity_id == ProactiveOpportunity.id,
    ).where(
        ProactiveOpportunity.actor_id == window.actor_id, ProactiveOpportunity.subject_id == subject_id,
        ProactiveOpportunity.target_window_id == window.id, ProactiveOpportunity.state == "sent",
        meta["persona_id"].as_string() == persona_id, meta["message_id"].as_string() == message_id,
    ))
    if not row or not invitation_need(opportunity_source(row)):
        return None
    original = await receipt(db, row)
    return original if original and original.id == message_id else None


async def options(db, settings, work, user, now):
    """Do not disclose the name of a window controlled by a different account."""
    item = work.source.get("invitation")
    if item:
        status = {"event": item["event"], "grant": item["opportunity"], "state": "unavailable"}
        row = await db.get(ProactiveOpportunity, item["opportunity"])
        if row and row.actor_id == work.actor_id and row.subject_id == user.subject_id:
            status.update(expires_at=row.expires_at, sent_at=row.sent_at)
            if row.expires_at <= now:
                status["state"] = "expired"
            elif await authorized(db, settings, row, now, uid=user.id):
                window = await service.private(db, work.actor_id, user.subject_id, row.target_window_id)
                if not window:
                    return {"current": status}
                status.update(window_id=window.id, title=window.display_name_override or window.title,
                              state=row.state, not_before=row.not_before)
                binding = await db.get(ProactiveDraftBinding, row.id)
                if row.state == "sent":
                    status["state"] = "available" if await receipt(db, row) else "unavailable"
                elif row.state in {"candidate", "bound_candidate"} and not settings.agenda_observation_enabled:
                    status["state"] = "observation_paused"
                elif row.state == "drafting" and binding and binding.state == "uncertain":
                    status["state"] = "interrupted"
                elif row.state == "rejected" and row.rejected_reason == "角色选择这次不联系":
                    status["state"] = "passed"
        return {"current": status}
    if reason := await _unavailable(db, settings, work, user, now):
        return {"unavailable": reason}
    if not await _reader(db, user.subject_id, user.id):
        return {"unavailable": "无法确认唯一的本人所有者账号"}
    windows = await invitation_windows(
        db, actor=work.actor_id, subject=user.subject_id, now=now, config=await solitude.config(db, settings),
        persona=work.source["inspiration"]["persona"],
    )
    choices = [{"window_id": w.id, "title": w.display_name_override or w.title} for w in windows]
    return {"choices": choices} if choices else {"unavailable": "没有同一角色且允许主动联系的本人 Web 私聊"}


async def readings(db, settings, user, sid, now, *, target=None, write=False):
    """A new grant cannot satisfy an old link, even for the same text and chat."""
    if user.role != "owner":
        return
    query = select(WorkRow, ProactiveOpportunity).join(
        ProactiveOpportunity, ProactiveOpportunity.id == WorkRow.source["invitation"]["opportunity"].astext,
    ).where(
        WorkRow.actor_id == settings.actor_id, WorkRow.state == "completed",
        ProactiveOpportunity.subject_id == user.subject_id, ProactiveOpportunity.target_window_id == sid,
        ProactiveOpportunity.state == "sent", ProactiveOpportunity.expires_at > now,
    ).order_by(ProactiveOpportunity.sent_at.desc())
    if target:
        wid, revision, ref, grant = target
        query = query.where(WorkRow.id == wid, WorkRow.revision == revision).with_for_update(
            of=WorkRow, read=not write,
        )
    for work, row in await db.execute(query):
        edition = await authorized(db, settings, row, now, lock=bool(target), uid=user.id)
        if not edition or edition.work.id != work.id:
            continue
        if target and edition.draft.seq != ref:
            continue
        if target and edition.grant != grant and not _legacy_grant(edition.event, grant):
            continue
        message = await receipt(db, row)
        if message:
            yield edition, message, row.expires_at
