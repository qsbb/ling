"""直播事件的接入时限，供采集端与接收端共同判断。"""

from datetime import datetime

EVENT_MAX_AGE = 30.0


def within_event_window(occurred_at: datetime, now: datetime, *, max_age: float = EVENT_MAX_AGE) -> bool:
    return -5 <= (now - occurred_at).total_seconds() <= max_age
