"""A durable claim shared only when two scans are answering the same day-level cause."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from hashlib import sha256

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.agenda.replan import (
    REPLAN_KIND,
    REPLAN_RESERVED_INPUT_TOKENS,
    REPLAN_RESERVED_OUTPUT_TOKENS,
    claim_replan_lane,
)
from ling.domains.agenda.timeline import finish_behavior_call, reserve_behavior_call
from ling.infra.models import AgendaObservationCheckpointRow as Cursor
from ling.infra.models import BehaviorModelCallRow as Call
from ling.infra.models import DayPlanRow
from ling.infra.security import new_id


@dataclass(frozen=True)
class Cause:
    actor: str
    day: date
    stamp: str
    due_id: str | None
    job_id: str | None

    @property
    def shared(self) -> bool:
        # Ordinary page refreshes never advance the background observation cursor.
        return self.job_id is None or self.due_id is not None

    @property
    def key(self) -> tuple[str, date]:
        return self.actor, self.day

    @property
    def token(self) -> str:
        if self.due_id is None:
            return self.stamp
        return sha256(f"{self.stamp}:{self.due_id}".encode()).hexdigest()

    async def skip(self, db: AsyncSession, cursor: Cursor | None, now: datetime) -> str | None:
        if not self.shared or not cursor:
            return None
        # The same column stores a retry delay after failure. Manual intervention or
        # new evidence can bypass that delay, but cannot preempt an actual caller.
        if cursor.lease_until and cursor.lease_until > now and (
            (not self.job_id and cursor.pending_stamp == self.token) or await db.scalar(
                select(Call.id).where(
                    Call.actor_id == self.actor, Call.plan_day == self.day, Call.kind == REPLAN_KIND,
                    Call.lease_until == cursor.lease_until, Call.state == "reserved",
                ).limit(1)
            )
        ):
            return "busy"
        if not self.due_id and cursor.stamp == self.stamp:
            return "unchanged"
        if not self.job_id and cursor.pending_stamp == self.token and cursor.lease_until is None:
            return "retry_deferred"
        return None


@dataclass(frozen=True)
class Claim:
    cause: Cause
    generation: int
    call_id: str
    owner: str
    retry: bool
    until: datetime

    async def lock(self, db: AsyncSession, now: datetime) -> Cursor | None:
        """Recheck both fences. A superseded worker cannot clear the next worker's pending cause."""
        cursor = None
        if self.cause.shared:
            cursor = await db.get(Cursor, self.cause.key, with_for_update=True, populate_existing=True)
            if (not cursor or cursor.generation != self.generation or cursor.pending_stamp != self.cause.token
                    or cursor.lease_until != self.until):
                raise LostClaim
        call = await db.get(Call, self.call_id, with_for_update=True, populate_existing=True)
        if (not call or call.state != "reserved" or call.lease_owner != self.owner
                or call.lease_until != self.until or self.until <= now):
            raise LostClaim
        return cursor

    async def finish(
        self, db: AsyncSession, cursor: Cursor | None, now: datetime, *,
        failure: str | None = None, defer: bool = False, advance: bool = True,
    ) -> None:
        if cursor:
            if failure and defer:
                cursor.pending_stamp = self.cause.token
                cursor.lease_until = None if self.retry else now + timedelta(minutes=5)
            else:
                cursor.pending_stamp = cursor.lease_until = None
            if not failure and advance:
                cursor.stamp = self.cause.stamp
        await finish_behavior_call(
            db, call_id=self.call_id, state="failed" if failure else "committed", error_code=failure,
        )


class LostClaim(Exception):
    """The proposal no longer owns its reservation."""


async def claim(
    db: AsyncSession, cause: Cause, *, plan: DayPlanRow, now: datetime, seconds: float, owner: str | None,
) -> Claim | str:
    cursor = None
    generation = 0
    retry = False
    if cause.shared:
        await db.execute(insert(Cursor).values(
            actor_id=cause.actor, plan_day=cause.day, generation=0,
        ).on_conflict_do_nothing())
        cursor = await db.get(Cursor, cause.key, with_for_update=True, populate_existing=True)
        if cursor is None:
            return "stale"
        if skip := await cause.skip(db, cursor, now):
            return skip
        generation = int(cursor.generation) + 1
        retry = cursor.pending_stamp == cause.token
    if not await claim_replan_lane(db, actor_id=cause.actor, plan_day=cause.day):
        return "busy"
    # Metadata-only consumption and replacement need a fence even when the revision did not move.
    current = (await db.execute(select(DayPlanRow.revision, DayPlanRow.outline).where(
        DayPlanRow.id == plan.id, DayPlanRow.actor_id == cause.actor,
    ).with_for_update())).one_or_none()
    if not current or current.revision != plan.revision or current.outline != plan.outline:
        return "stale"
    if cursor and cursor.lease_until and cursor.lease_until <= now:
        result = await db.execute(update(Call).where(
            Call.actor_id == cause.actor, Call.plan_day == cause.day, Call.kind == REPLAN_KIND,
            Call.lease_until == cursor.lease_until, Call.state == "reserved",
        ).values(state="expired", lease_until=None, updated_at=now))
        if getattr(result, "rowcount", 0):
            retry = False  # A crash is not a model rejection.
    token = owner or new_id("lease")
    key = f"review:{cause.job_id}" if cause.job_id else f"observation:{cause.day}:{generation}"
    call = await reserve_behavior_call(
        db, actor_id=cause.actor, plan_day=cause.day, now=now, kind=REPLAN_KIND, attempt=1,
        idempotency_key=key, lease_owner=token, reserved_input_tokens=REPLAN_RESERVED_INPUT_TOKENS,
        reserved_output_tokens=REPLAN_RESERVED_OUTPUT_TOKENS, lease_seconds=seconds,
    )
    if call is None:
        return "busy"
    until = now + timedelta(seconds=seconds)
    if cursor:
        cursor.generation = generation
        cursor.pending_stamp = cause.token
        cursor.lease_until = until
    await db.commit()
    return Claim(cause, generation, call.call_id, token, retry, until)
