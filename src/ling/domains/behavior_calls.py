"""Per-purpose behavior call reservations in the caller's PostgreSQL transaction.

The caller supplies the accounting day, limits, lease and recovery policy.
A reservation does not imply that a provider executed or billed a request.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import BehaviorModelCallRow, utcnow
from ling.infra.security import new_id


@dataclass(frozen=True)
class Reservation:
    call_id: str
    attempt: int
    provider_id: str | None = None


async def day_totals(
    session: AsyncSession, *, actor_id: str, plan_day: date, kind: str,
) -> tuple[int, int]:
    """Keep at least the reservation, including failed calls and outstanding leases."""
    row = BehaviorModelCallRow
    cost = func.greatest(row.reserved_input_tokens + row.reserved_output_tokens, row.actual_tokens)
    calls, tokens = (await session.execute(
        select(func.count(), func.sum(cost)).where(
            row.actor_id == actor_id, row.plan_day == plan_day, row.kind == kind,
            row.state.in_(("reserved", "committed", "failed")),
        )
    )).one()
    return calls, int(tokens or 0)


def has_budget(
    calls: int, tokens: int, *, reserved: int, max_calls: int | None, daily_token_budget: int | None,
) -> bool:
    return (max_calls is None or calls < max_calls) and (
        daily_token_budget is None or tokens + reserved <= daily_token_budget
    )


async def reserve(
    session: AsyncSession, *, actor_id: str, plan_day: date, kind: str,
    idempotency_key: str, now: datetime, lease_owner: str, max_calls: int | None,
    daily_token_budget: int | None, reserved_input_tokens: int, reserved_output_tokens: int,
    lease_seconds: float, attempt: int | None = None, window_id: str = "",
) -> Reservation | None:
    """Take one share. A concurrent copy must not turn into a new automatic attempt."""
    request = json.dumps(["behavior-request", actor_id, kind, idempotency_key])
    if not await session.scalar(select(func.pg_try_advisory_xact_lock(func.hashtextextended(request, 0)))):
        return None

    if max_calls is not None or daily_token_budget is not None:
        # Competing keys can take the last share even on an empty day.
        day = json.dumps(["behavior-budget", actor_id, kind, plan_day.isoformat()])
        await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(day, 0))))
        calls, tokens = await day_totals(session, actor_id=actor_id, plan_day=plan_day, kind=kind)
        if not has_budget(
            calls, tokens, reserved=reserved_input_tokens + reserved_output_tokens,
            max_calls=max_calls, daily_token_budget=daily_token_budget,
        ):
            return None
        if attempt is None:
            attempt = calls + 1
    elif attempt is None:
        # The request lock protects this sequence. Include expired and pre-upgrade
        # attempts, whose numbers may have gaps or used a day-wide counter.
        row = BehaviorModelCallRow
        previous = await session.scalar(select(func.max(row.attempt)).where(
            row.actor_id == actor_id, row.kind == kind, row.idempotency_key == idempotency_key,
        ))
        attempt = (previous or 0) + 1
    call_id = await session.scalar(
        insert(BehaviorModelCallRow).values(
            id=new_id("bcall"), actor_id=actor_id, plan_day=plan_day, kind=kind,
            window_id=window_id, idempotency_key=idempotency_key, attempt=attempt,
            state="reserved", reserved_input_tokens=reserved_input_tokens,
            reserved_output_tokens=reserved_output_tokens, lease_owner=lease_owner,
            lease_until=now + timedelta(seconds=lease_seconds), created_at=now, updated_at=now,
        ).on_conflict_do_nothing(constraint="uq_behavior_model_calls_attempt")
        .returning(BehaviorModelCallRow.id)
    )
    return Reservation(call_id, attempt) if call_id is not None else None


async def finish(
    session: AsyncSession, *, call_id: str, state: str, actual_tokens: int | None = None,
    provider_id: str | None = None, error_code: str | None = None,
) -> None:
    """A late settlement must not replace a final result or release spent tokens."""
    await session.execute(
        update(BehaviorModelCallRow)
        .where(BehaviorModelCallRow.id == call_id, BehaviorModelCallRow.state == "reserved")
        .values(
            state=state, actual_tokens=actual_tokens, provider_id=provider_id,
            error_code=error_code, lease_until=None, updated_at=utcnow(),
        )
    )
