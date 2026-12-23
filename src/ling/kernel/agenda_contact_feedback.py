"""Evidence from a native private reply to one specific sent agenda action."""

from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.proactive.sources import REASON_SCHEDULE_CONTACT
from ling.infra.models import DeliveryReceiptRow, Message, Operation, ProactiveOpportunity, Window
from ling.kernel.scheduled_contact import planned_target, readable_contact_text


class ContactFeedback(StrEnum):
    UNRELATED = "unrelated"
    PROMISED = "promised"
    DECLINED = "declined"
    FULFILLED = "fulfilled"  # An explicit report, not independent proof of physical delivery.


# Full, explicit statements only. No quotations, questions, conditional offers,
# keyword matching to discover an action, or inference from attachments.
# Capture the entire variable phrase, including any qualifier. The quoted
# request must independently support it before it can change the ledger.
_WITNESS = (
    (ContactFeedback.FULFILLED, re.compile(
        r"(?:我(?:已经|刚刚|刚才)?(?:把([^，。！？?！\s]{1,32}))?(?:交给|递给|拿给)你了|"
        r"你(?:已经|刚刚|刚才)(?:拿到|收到)([^，。！？?！\s]{1,32})了)"
    )),
    (ContactFeedback.DECLINED, re.compile(
        r"我(?:不答应|拒绝|不借给你|不借了|不能借给你|没法借给你|不能帮你|没法帮你)"
    )),
    (ContactFeedback.PROMISED, re.compile(
        r"(?:我答应(?:借给你|帮你)?|我(?:可以|会|愿意)(?:借给你|帮你|(?:把([^，。！？?！\s]{1,32}))?带给你)|"
        r"我(?:今天|今晚|明天|明早|明晚|后天|稍后|等下|一会儿)(?:可以|会|愿意)?给你(?:带|留|准备)([^，。！？?！\s]{1,20}))"
    )),
)


def classify_contact_feedback(text: str, *, request_text: str = "") -> ContactFeedback:
    value = text.strip().removesuffix("。")
    # Block lower-scope exceptions even if they were part of a noun span.
    if re.search(r'[「」“”"：:；;！!?？]|如果|假如|要是|但是|不过|并没有|没能|才怪|开玩笑|骗你', value):
        return ContactFeedback.UNRELATED
    for outcome, witness in _WITNESS:
        match = witness.fullmatch(value)
        if match and all(phrase in request_text for phrase in match.groups() if phrase):
            return outcome
    return ContactFeedback.UNRELATED


def _feedback_for(row: ProactiveOpportunity, source: Message) -> ContactFeedback:
    # Prefer what the recipient was actually sent. Legacy rows can retain
    # only a plain request. A structured planner payload is never evidence
    # that a private thought or a routing token was part of the question.
    request = row.draft_text
    if request is None and not row.reason.lstrip().startswith(("{", "[")):
        request = row.reason
    return classify_contact_feedback(source.text, request_text=request or "")


async def _active_source(
    db: AsyncSession, *, message_id: str, window_id: str, subject_id: str, for_update: bool = False,
) -> Message | None:
    stmt = select(Message).where(
        Message.id == message_id, Message.window_id == window_id, Message.role == "user",
        Message.sender_subject_id == subject_id, readable_contact_text(),
    ).execution_options(populate_existing=True)
    return await db.scalar(stmt.with_for_update() if for_update else stmt)


async def verified_contact_feedback(
    db: AsyncSession, row: ProactiveOpportunity, *, now: datetime,
) -> ContactFeedback:
    """Redact a forgotten, recalled or no-longer-authorized witness on read."""
    if (row.reason_code != REASON_SCHEDULE_CONTACT or not row.target_window_id
            or not row.subject_id or not row.acknowledged_message_id
            or row.acknowledgement not in {"promised", "declined", "fulfilled"}
            or not row.sent_at or not await planned_target(db, row, now)):
        return ContactFeedback.UNRELATED
    source = await _active_source(
        db, message_id=row.acknowledged_message_id, window_id=row.target_window_id,
        subject_id=row.subject_id,
    )
    if (not source or not row.sent_at <= source.created_at <= now
            or _feedback_for(row, source) != row.acknowledgement):
        return ContactFeedback.UNRELATED
    return ContactFeedback(row.acknowledgement)


async def record_native_contact_feedback(
    db: AsyncSession, *, window: Window, subject_id: str, source: Message,
    quoted_platform_id: str | None, now: datetime,
) -> ContactFeedback:
    """Bind only an exact native quote to the originating action, in ingress's transaction."""
    if (window.channel not in {"onebot", "qqbot"} or window.visibility != "subject_private"
            or window.archived or window.subject_id != subject_id
            or not isinstance(quoted_platform_id, str)
            or not quoted_platform_id or len(quoted_platform_id) > 128):
        return ContactFeedback.UNRELATED
    inbound = await _active_source(
        db, message_id=source.id, window_id=window.id, subject_id=subject_id, for_update=True,
    )
    if inbound is None or inbound.created_at > now:
        return ContactFeedback.UNRELATED

    # A platform message ID alone is neither global nor enough. Resolve the
    # ask through the same actor, participant, window, channel and operation.
    rows = (await db.scalars(select(ProactiveOpportunity).where(
        ProactiveOpportunity.actor_id == window.actor_id,
        ProactiveOpportunity.subject_id == subject_id,
        ProactiveOpportunity.target_window_id == window.id,
        ProactiveOpportunity.reason_code == REASON_SCHEDULE_CONTACT,
        ProactiveOpportunity.state == "sent",
        ProactiveOpportunity.sent_at <= inbound.created_at,
        select(Operation.id).join(DeliveryReceiptRow, DeliveryReceiptRow.operation_id == Operation.id).where(
            (Operation.id == ProactiveOpportunity.delivery_operation_id) | (
                Operation.payload["contact_turn"].as_string().is_not(None) & (Operation.state == "succeeded")
            ),
            Operation.kind == "delivery", Operation.actor_id == window.actor_id, Operation.subject_id == subject_id,
            Operation.payload["source"].as_string() == "proactive",
            Operation.payload["opportunity_id"].as_string() == ProactiveOpportunity.id,
            Operation.payload["target_window_id"].as_string() == window.id,
            DeliveryReceiptRow.channel == window.channel,
            DeliveryReceiptRow.state.in_(("sent", "delivered")),
            DeliveryReceiptRow.platform_message_id == quoted_platform_id,
            DeliveryReceiptRow.observed_at <= inbound.created_at,
        ).correlate(ProactiveOpportunity).exists(),
    ).limit(2).with_for_update().execution_options(populate_existing=True))).all()
    if len(rows) != 1:
        return ContactFeedback.UNRELATED
    row = rows[0]
    outcome = _feedback_for(row, inbound)
    if outcome is ContactFeedback.UNRELATED or not await planned_target(db, row, now):
        return ContactFeedback.UNRELATED

    if row.acknowledged_message_id:
        prior = await _active_source(
            db, message_id=row.acknowledged_message_id, window_id=window.id, subject_id=subject_id,
        )
        if prior is not None and (
            prior.sequence >= inbound.sequence
            or (row.acknowledgement == ContactFeedback.FULFILLED and outcome != ContactFeedback.FULFILLED)
        ):
            return ContactFeedback.UNRELATED
    row.acknowledged_message_id = inbound.id
    row.acknowledgement = outcome.value
    await db.flush()
    return outcome
