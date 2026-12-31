"""私聊与群内点名共用一个通知入口。选中会话后再按原件、权限及投递状态续跑。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from datetime import datetime, timedelta

from sqlalchemy import select

from ling.domains.attention.availability import FREE, Availability
from ling.domains.attention.tickets import (
    LEASE,
    ClaimedTicket,
    finish,
    postpone_ticket,
    retry_later,
    saved_ordinary_kind,
)
from ling.infra.db import independent_session_scope, session_scope
from ling.infra.models import AttentionTicketRow, Message, utcnow
from ling.kernel.notification_tickets import Admission, next_admission
from ling.kernel.phone_attention import situation
from ling.kernel.ticket_availability import current_ticket_availability as _current_availability

__all__ = [
    "POLL_SECONDS",
    "attention_note_for",
    "process_due_tickets",
    "stop_loop",
    "ticket_loop",
]

logger = logging.getLogger("ling.kernel.attention_tickets")

#: 空转时多久查一次到期票据。连发合并只等 1 秒，轮询不能比它粗太多。
POLL_SECONDS = 0.5
#: 同时处理几张票据（每张可能是一整轮生成 + 分段投递）。
MAX_CONCURRENT = 4
# 给短暂的数据库故障预留第二次续约机会。睡眠、休息和待认领阶段不续租。
_RENEW_INTERVAL = LEASE.total_seconds() / 3
#: 晚于这个时长才看到，才在处境里写"最早一条是多久前发来的"。
LATE_NOTE_AFTER = timedelta(minutes=2)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        from datetime import UTC

        return value.replace(tzinfo=UTC)
    return value


def _ago(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    if minutes < 60:
        return f"{max(1, minutes)} 分钟前"
    hours, rest = divmod(minutes, 60)
    return f"{hours} 小时前" if rest < 10 else f"{hours} 小时 {rest} 分钟前"


def attention_note_for(
    *,
    availability: Availability,
    waited_kind: str | None,
    first_at: datetime,
    now: datetime,
    count: int,
) -> str:
    """她看到这段消息时的处境说明。**只陈述事实，不规定语气**（ATTENTION-DESIGN §0）。

    - 仍在忙（瞄一眼）："你此刻在外面办事，看到这 3 条消息
      （最早一条是 12 分钟前发来的）。"
    - 忙完了才看到："你现在看到这 2 条消息（最早一条是 40 分钟前
      发来的，之前你在睡觉）。"
    - 只是连发合并、没耽搁："对方连着发了 3 条，你一起看到了。"；单条且没
      耽搁返回空串（不往提示词里塞废话）。
    """
    waited = max(timedelta(0), now - first_at)
    late = waited >= LATE_NOTE_AFTER
    many = f"这 {count} 条消息" if count > 1 else "这条消息"
    if availability.asleep:
        # 到期复查不能证明她已经醒来或看过手机。即时处理会在真正开放输入前另行唤醒。
        return ""
    if availability.busy:
        when = f"（最早一条是 {_ago(waited)}发来的）" if late else ""
        return f"你此刻{availability.label}，看到{many}{when}。"
    if late:
        before = ""
        if waited_kind:
            label = Availability(waited_kind).label
            before = f"，之前你{label}"
        return f"你现在看到{many}（最早一条是 {_ago(waited)}发来的{before}）。"
    if count > 1:
        return f"对方连着发了 {count} 条，你一起看到了。"
    return ""


async def _dialogue_flags(app, window_id: str) -> tuple[bool, bool, str, str]:  # noqa: ANN001
    """(reply_when_available, rest_may_skip)，按窗口的运行配置读。读不到按默认。"""
    from ling.settings.service import ConfigService
    from ling.settings.window_policy import runtime_window_snapshot_in_session

    settings = app.state.settings
    try:
        async with session_scope() as session:
            snapshot = await runtime_window_snapshot_in_session(
                session,
                ConfigService(
                    session, app.state.secret_box, test_mode_default=settings.test_mode
                ),
                window_id,
            )
            dialogue = snapshot.config.dialogue
            return (bool(dialogue.reply_when_available), bool(dialogue.rest_may_skip),
                    "global", snapshot.resolved.rest_may_skip.source)
    except Exception as exc:  # noqa: BLE001 - 配置读不到不能卡住票据
        logger.info("票据处理读配置失败，按默认: %s", type(exc).__name__)
        return True, True, "fallback", "fallback"


def _connector_for(app, row: AttentionTicketRow):  # noqa: ANN001, ANN202
    from ling.capabilities.channels import connector_for_instance, connector_for_namespace

    namespace = str((row.envelope or {}).get("connector_instance") or "")
    trusted = row.trusted_instance
    if isinstance(trusted, dict) and trusted.get("scope") and trusted.get("instance_id"):
        key = (str(trusted["scope"]), str(trusted["instance_id"]))
        connector = connector_for_instance(app, *key)
        return connector, key
    connector = connector_for_namespace(app, row.channel, namespace)
    if connector is not None and getattr(connector, "instance_id", None) != namespace:
        connector = None
    return connector, None


async def _renew_while_processing(claim: ClaimedTicket) -> None:
    while True:
        await asyncio.sleep(_RENEW_INTERVAL)
        try:
            async with independent_session_scope() as session:
                if not await claim.renew(session):
                    return
        except Exception as exc:  # noqa: BLE001 - 发送与落库仍分别检查有效期
            logger.warning("待看票据续租失败 ticket=%s error=%s", claim.ticket_id, type(exc).__name__)


async def _flush(app, claim: ClaimedTicket, *, now: datetime | None = None) -> str:  # noqa: ANN001
    """处理一张已认领的票据，返回结局（done / merged / postponed / retry / cancelled / lost）。"""
    from ling.contracts.v1 import InteractionEnvelope
    from ling.domains.conversation.service import visible_to_model
    from ling.kernel.autonomy import _looks_urgent
    from ling.kernel.bridge import TicketResume
    from ling.kernel.inbound_intake import process_inbound_payload

    moment = now or utcnow()
    async with session_scope() as session:
        row = await session.get(AttentionTicketRow, claim.ticket_id, populate_existing=True)
        if row is None or not claim.owns(row, now=moment):
            return "lost"
        ids = list(row.message_ids or [])
        base_filter = (
            Message.id.in_(ids),
            Message.window_id == row.window_id,
            Message.role == "user",
            Message.retracted_at.is_(None),
            Message.recalled_at.is_(None),
            visible_to_model(),
        )
        # 同批可能同时有已读与未读的原件。只取处置状态，正文仍由桥接层按权限读取。
        candidates = (await session.execute(
            select(Message.id, Message.attention_state, Message.handled_as, Message.turn_id)
            .where(*base_filter).order_by(Message.sequence)
        )).all()
        retrying = int(row.attempts or 0) > 1
        if retrying and candidates and all(
            handled in {"ignored", "stopped", "recall"} or (handled == "deferred" and turn_id)
            for _, _, handled, turn_id in candidates
        ):
            # 已经选择沉默、停止或交给独立延后任务，只剩下收尾，不再问一次。
            done = await finish(session, claim.ticket_id, claim.generation, now=moment)
            return "done" if done else "lost"
        visible = [
            mid for mid, attention, handled, _ in candidates
            if attention == "unseen" or (attention == "seen" and (retrying or handled == "deferred"))
        ]
        resuming_seen = retrying and any(
            attention == "seen" and handled != "deferred" for _, attention, handled, _ in candidates
        )
        changed = False
        if visible and claim.generation > 1 and (missing := set(ids) - set(visible)):
            # 已参与这份原稿的任意一条被撤回或屏蔽，就不能把旧稿当作剩余消息的回答。
            # 首次处理之前已经撤回的消息未参与生成，仍可按可见原件继续。
            untouched = await session.scalars(select(Message.id).where(
                Message.id.in_(missing), Message.window_id == row.window_id, Message.role == "user",
                Message.handled_as.is_(None), Message.turn_id.is_(None), Message.retracted_at.is_not(None),
            ))
            changed = set(untouched) != missing
        if not visible or changed or (row.group_address and visible != ids):
            cancelled = await finish(
                session, claim.ticket_id, claim.generation, state="cancelled",
                error="ticket_source_changed" if changed else "no_visible_messages", now=moment,
            )
            return "cancelled" if cancelled else "lost"
        window_id = str(row.window_id)
        actor_id = str(row.actor_id)
        first_at = _utc(row.first_at)
        wait_reason = str(row.wait_reason or "")
        waited_kind = saved_ordinary_kind(row.busy_kind)
        availability = await _current_availability(session, actor_id, now=moment)
        calling = availability.kind == "call"
        if wait_reason == "urgent" and (availability.asleep or calling):
            # 旧票据合并保留优先级，真正越过睡眠等待前只认当前可用的来源。
            originals = await session.scalars(select(Message.text).where(
                *base_filter, Message.sender_subject_id == row.subject_id, Message.id.in_(visible),
            ))
            if not any(_looks_urgent(text) for text in originals):
                wait_reason = "busy"

    reply_when_available, rest_may_skip, delay_source, rest_source = await _dialogue_flags(app, window_id)
    if (
        not resuming_seen
        and wait_reason != "urgent"
        and reply_when_available
        and availability.busy
        and (availability.asleep or calling or (
            availability.kind == "rest" and rest_may_skip
        ))
    ):
        async with session_scope() as session:
            active = await postpone_ticket(
                session, claim.ticket_id, claim.generation, due_at=moment, now=moment,
                wait_context=(await situation(session, actor_id, moment)).turn.key,
                asleep=availability.asleep,
            )
        if active is not None:
            from ling.inbound_diagnostics import publish_inbound

            flags = [{"key": "dialogue.reply_when_available", "source": delay_source, "value": True}]
            if availability.kind == "rest":
                flags.append({"key": "dialogue.rest_may_skip", "source": rest_source, "value": True})
            reason = {"asleep": "ticket_sleeping", "rest": "ticket_resting"}.get(
                availability.ordinary.kind, "ticket_busy")
            await publish_inbound(
                channel=row.channel, is_group=bool(row.group_address), message_ids=tuple(visible),
                status="waiting", reason=reason,
                ticket_id=active.id, settings=flags,
            )
            logger.info("待看票据推迟 ticket=%s", claim.ticket_id)
            return "postponed" if active.id == claim.ticket_id else "merged"
        return "lost"

    note = attention_note_for(
        availability=availability.ordinary if reply_when_available else FREE,
        waited_kind=waited_kind,
        first_at=first_at,
        now=moment,
        count=len(visible),
    )
    async with session_scope() as session:
        row = await session.get(AttentionTicketRow, claim.ticket_id, populate_existing=True)
        if row is None or not claim.owns(row, now=now or utcnow()):
            return "lost"
        connector, trusted_key = _connector_for(app, row)
        envelope_data = dict(row.envelope or {})
        latest_message_id = row.latest_message_id
    if connector is None:
        async with session_scope() as session:
            return await retry_later(
                session, claim.ticket_id, claim.generation, error="connector_unavailable", now=moment,
            ) or "lost"

    envelope = InteractionEnvelope.model_validate(envelope_data)
    if latest_message_id and visible[-1] != latest_message_id:
        envelope = envelope.model_copy(update={"reply_to": None})
    # 合并票据只保存最后一封信。撤回后仅剩一条可见也不一定对应那封信。
    resume = TicketResume(
        message_ids=tuple(visible), note=note, claim=claim, group_address=row.group_address,
        single_received_at=envelope.received_at if ids == visible == [latest_message_id] else None,
    )
    started = time.monotonic()
    renewal = asyncio.create_task(_renew_while_processing(claim), name=f"ticket-renew:{claim.ticket_id}")
    try:
        outcome = await process_inbound_payload(
            app,
            connector,
            {},
            trusted_instance_key=trusted_key,
            _ticket_resume=(envelope, visible[-1], window_id, resume),
        )
    finally:
        renewal.cancel()
        await asyncio.gather(renewal, return_exceptions=True)
    logger.info(
        "私聊处理 ticket=%s turn=%s count=%d wait_ms=%d overdue_ms=%d processing_ms=%d "
        "decision=%s followup=%s parts=%d/%d",
        claim.ticket_id, outcome.get("turn_id"), len(visible),
        max(0, int((moment - first_at).total_seconds() * 1000)),
        max(0, int((moment - _utc(row.due_at)).total_seconds() * 1000)),
        int((time.monotonic() - started) * 1000), outcome.get("decision"), resume.followup_id,
        outcome.get("parts_sent", 0), outcome.get("parts_total", 0),
    )
    if outcome.get("claim_lost"):
        return "lost"
    if resume.sleep_deferred:
        async with session_scope() as session:
            active = await postpone_ticket(
                session, claim.ticket_id, claim.generation, due_at=moment, now=moment, asleep=True,
                wait_context=(await situation(session, actor_id, moment)).turn.key,
            )
        if not active:
            return "lost"
        return "postponed" if active.id == claim.ticket_id else "merged"
    if resume.followup_id and not outcome.get("parts_sent") and outcome.get("accepted"):
        return "merged"
    async with session_scope() as session:
        retry_provider = resume.retry_outage and outcome.get("accepted") and outcome.get("handled_as") == "failed"
        if outcome.get("retry") or retry_provider:
            return await retry_later(
                session, claim.ticket_id, claim.generation,
                error="provider_unavailable" if retry_provider else str(outcome.get("reason") or "retry")[:200],
                now=utcnow(),
            ) or "lost"
        done = await finish(
            session, claim.ticket_id, claim.generation, state="done",
            error=None if outcome.get("accepted") else str(outcome.get("reason") or ""), now=utcnow(),
        )
    return "done" if done else "lost"


async def _run_admission(app, admission: Admission, *, now: datetime | None = None) -> str:  # noqa: ANN001
    claim = admission.claim
    try:
        return await _flush(app, claim, now=now)
    except Exception as exc:  # noqa: BLE001 - one failed channel must not strand other conversations
        logger.exception("待看票据处理异常 ticket=%s", claim.ticket_id)
        async with session_scope() as session:
            result = await retry_later(
                session, claim.ticket_id, claim.generation, error=type(exc).__name__, now=now or utcnow(),
            )
            return result or "lost"
    finally:
        await admission.finish(now or utcnow())


async def process_due_tickets(app, *, now: datetime | None = None, limit: int = 5) -> list[str]:  # noqa: ANN001
    """使用与后台相同的顺序，每次切换前读一遍最新处境。"""
    results: list[str] = []
    for _ in range(limit):
        admission = await next_admission(app, now=now)
        if admission is None:
            break
        if isinstance(admission, str):
            results.append(admission)
            if admission == "skipped":
                continue
            break
        result = await _run_admission(app, admission, now=now)
        results.append(result)
        if result not in {"done", "cancelled"}:
            break
    return results


async def ticket_loop(app) -> None:  # noqa: ANN001
    """常驻循环：到期就处理（并发上限 `MAX_CONCURRENT`），空转时短暂休眠。"""
    running: set[asyncio.Task] = set()
    try:
        while True:
            try:
                admission = await next_admission(app) if len(running) < MAX_CONCURRENT else None
                if isinstance(admission, Admission):
                    task = asyncio.create_task(_run_admission(app, admission), name=f"ticket:{admission.claim.ticket_id}")
                    running.add(task)
                    task.add_done_callback(running.discard)
                elif admission != "skipped":
                    await asyncio.sleep(POLL_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 循环本身不能死
                logger.exception("待看票据循环失败")
                await asyncio.sleep(2)
    finally:
        for task in list(running):
            task.cancel()
        for task in list(running):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


async def stop_loop(task: asyncio.Task) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
