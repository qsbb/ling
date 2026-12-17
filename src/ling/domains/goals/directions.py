"""A thought about a direction is separate from a work request or a commitment."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ling.domains.goals.service import GoalConflict, GoalsService


class WorkChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    action: Literal["work"]
    goal: str = Field(min_length=1, max_length=800)
    goal_id: str | None = Field(default=None, min_length=1, max_length=64)
    direction: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def one_direction(self):
        if self.goal_id and self.direction:
            raise ValueError("请选择已有方向或留下新方向")
        return self


class DirectionChange(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str | None = Field(default=None, min_length=1, max_length=200)
    note: str | None = Field(default=None, max_length=800)
    state: Literal["active", "done", "dropped"] | None = None

    @model_validator(mode="after")
    def has_change(self):
        if self.title is None and self.note is None and self.state is None:
            raise ValueError("请填写方向或现在的想法")
        return self


class DirectionChoice(DirectionChange):
    action: Literal["direction"]
    goal_id: str | None = Field(default=None, min_length=1, max_length=64)


async def consider_direction(db, actor, choice, available):
    try:
        edit = DirectionChoice.model_validate(choice)
    except ValidationError:
        return False
    service = GoalsService(db, actor_id=actor)
    if not edit.goal_id:
        if not edit.title or edit.state not in {None, "active"}:
            return False
        await service.create_goal(title=edit.title, horizon="long", note=edit.note or None)
        return True
    previous = next((g for g in available if g["id"] == edit.goal_id), None)
    if not previous:
        return False
    try:
        await service.update_goal(
            edit.goal_id,
            expected=previous["revision"],
            title=edit.title,
            note=edit.note,
            state=edit.state,
        )
    except (GoalConflict, KeyError):
        return False
    return True
