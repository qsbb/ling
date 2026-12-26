"""意图队列域：她自己产生的跨轮念头。"""


def followup_fields(minutes: object, goal: object) -> tuple[int, str] | None:
    """保留完整的等待时间和来意，不能提前联系或截掉句尾的条件。"""
    if isinstance(minutes, str) and minutes.strip().isdecimal():
        try:
            minutes = int(minutes)
        except ValueError:
            return None
    elif isinstance(minutes, float) and minutes.is_integer():
        minutes = int(minutes)
    if type(minutes) is not int or not 1 <= minutes <= 1440:
        return None
    if not isinstance(goal, str) or not 1 <= len(goal.strip()) <= 500 or "\x00" in goal:
        return None
    return minutes, goal.strip()
