"""一次查看的共享进度。设备共用，选择租约与角色自己约定的复看时间分开。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import PhoneStateRow
from ling.infra.security import new_id


def _time(data: dict[str, Any], name: str) -> datetime | None:
    value = data.get(name)
    return datetime.fromisoformat(value) if value else None


def _event_key(scene: str, event: str) -> str:
    # A view or reminder can arrive while every device is unavailable. Until an
    # actual reservation consumes it, parking it applies only to that scene.
    return hashlib.sha256(f"{scene}:{event}".encode()).hexdigest()


@dataclass(frozen=True)
class Opportunity:
    """同一处境只消费一次放下决定。新直接提醒、处境变化和本人预约可再次打开。"""

    scene: str
    key: str
    busy: bool = False
    closed: bool = False
    device: str | None = None
    last_read: datetime | None = None
    retry_at: datetime | None = None

    @classmethod
    def current(cls, row: PhoneStateRow | None, scene: str, now: datetime) -> Opportunity:
        data = row.opportunity if row and row.opportunity else {}
        expiry = _time(data, "expires")
        busy = bool((row and row.state == "watching") or (expiry and expiry > now))
        # Legacy next_look_at values belonged to a cadence, not a deliberate request.
        if row and row.next_look_at and (data.get("manual") or scene == data.get("scene")):
            if row.next_look_at <= now:
                return cls(scene, _event_key(scene, row.next_look_at.isoformat()), busy)
            if data.get("manual"):
                return cls(scene, scene, busy, closed=True)
        if data.get("external"):
            return cls(scene, _event_key(scene, data["external"]), busy, last_read=_time(data, "last_read"))
        if not row or scene != data.get("scene"):
            return cls(scene, scene, busy)
        return cls(
            scene, data["key"], busy, bool(data.get("closed")), data.get("device"),
            _time(data, "last_read"), _time(data, "retry_at"),
        )

    def available(self, now: datetime, *, direct: bool) -> bool:
        return not self.busy and (direct or not self.closed) and not (self.retry_at and self.retry_at > now)

    def continuing(self, earliest: datetime) -> bool:
        return bool(self.last_read and earliest <= self.last_read and not self.closed)


@dataclass(frozen=True)
class Reservation:
    actor: str
    token: str
    turn: Opportunity
    expires: datetime
    stamp: datetime

    async def owned(self, db: AsyncSession, now: datetime) -> PhoneStateRow | None:
        row = await db.get(PhoneStateRow, self.actor, with_for_update=True, populate_existing=True)
        if not row or row.state != "idle" or (row.opportunity or {}).get("claim") != self.token:
            return None
        if "opening" not in (row.opportunity or {}) and row.updated_at != self.stamp:
            return None
        return row if self.expires > now else None

    async def release(
        self, db: AsyncSession, now: datetime, *, status: str = "stale",
        revisit: datetime | None = None, retry_after: timedelta | None = None,
        device: str | None = None, read_count: int = 0, channel: str = "",
    ) -> bool:
        row = await self.owned(db, now)
        if not row:
            return False
        data = dict(row.opportunity or {})
        for name in ("claim", "expires", "opening", "retry_at"):
            data.pop(name, None)
        if status in {"leave", "later"}:
            data["closed"] = True
            data.pop("device", None)
            data.pop("last_read", None)
            row.next_look_at = revisit
        elif read_count > 0:
            # The selected turn saw something. A notification alone never records a view.
            if self.turn.closed:
                # A fresh direct reminder was actually opened after putting the device down.
                data["key"] = self.token
            data.update(closed=False, device=device, last_device=device, last_read=now.isoformat())
            row.next_look_at = None
            if not row.last_looked_at or now >= row.last_looked_at:
                row.last_looked_at = now
                label = " QQ " if channel in {"onebot", "qqbot"} else ""
                row.last_result = f"查看了 {read_count} 条{label}消息"
        elif retry_after is not None:
            data["retry_at"] = (now + retry_after).isoformat()
        row.opportunity = data
        await db.flush()
        return True


async def reserve(
    db: AsyncSession, actor: str, turn: Opportunity, *, now: datetime, hold: timedelta, direct: bool,
) -> Reservation | None:
    """选择前原子认领。模型推理期间不占数据库连接，不阻止新消息入库。"""
    await db.execute(insert(PhoneStateRow).values(actor_id=actor, state="idle").on_conflict_do_nothing())
    row = await db.get(PhoneStateRow, actor, with_for_update=True, populate_existing=True)
    if not row or Opportunity.current(row, turn.scene, now) != turn or not turn.available(now, direct=direct):
        return None
    token = new_id("view")
    expires = now + hold
    data = dict(row.opportunity or {})
    if (data.get("scene"), data.get("key")) != (turn.scene, turn.key):
        data = {"scene": turn.scene, "key": turn.key, "last_device": data.get("last_device")}
        row.next_look_at = None
    row.opportunity = {**data, "claim": token, "expires": expires.isoformat()}
    await db.flush()
    return Reservation(actor, token, turn, expires, row.updated_at)
