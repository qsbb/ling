"""Resolve a local wall-clock minute without adding a fixed 24 hours in UTC."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo


def resolve_local_minute(day: date, minute: int, zone: ZoneInfo) -> datetime:
    """Take the first occurrence on a fold or the first valid minute after a gap."""
    naive = datetime.combine(day, time.min) + timedelta(minutes=int(minute))
    # A date-line change can skip an entire local date, including midnight.
    for _ in range(24 * 60 + 1):
        candidate = naive.replace(tzinfo=zone, fold=0).astimezone(UTC)
        if candidate.astimezone(zone).replace(tzinfo=None) == naive:
            return candidate
        naive += timedelta(minutes=1)
    raise ValueError(f"无法解析 {zone.key} 的本地时间 {day} + {minute} 分钟")
