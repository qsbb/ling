"""普通群聊接话上限。旧整数保持原五分钟语义，时长与轮数原子继承。"""

from typing import Annotated, Any, Literal, TypeGuard, cast

from pydantic import ConfigDict, Field, StrictInt, TypeAdapter, ValidationError, with_config
from typing_extensions import TypedDict

RECENT_MINUTES = 5
MAX_MINUTES = 24 * 60


@with_config(ConfigDict(extra="forbid"))
class TimedLimit(TypedDict):
    minutes: Annotated[StrictInt, Field(ge=1, le=MAX_MINUTES)]
    turns: Annotated[StrictInt, Field(ge=1, le=10000)]


GroupLimit = Literal["unlimited"] | Annotated[StrictInt, Field(ge=1, le=20)] | TimedLimit
_adapter = TypeAdapter[GroupLimit](cast(Any, GroupLimit))


def valid_limit(value: object) -> TypeGuard[GroupLimit]:
    try:
        _adapter.validate_python(value, strict=True)
    except ValidationError:
        return False
    return True


def period(limit: GroupLimit) -> int:
    return limit["minutes"] if isinstance(limit, dict) else RECENT_MINUTES


def maximum(limit: GroupLimit) -> int | None:
    if isinstance(limit, dict):
        return limit["turns"]
    return limit if isinstance(limit, int) else None


def exhausted(limit: GroupLimit, occupied: int) -> bool:
    cap = maximum(limit)
    return cap is not None and occupied >= cap
