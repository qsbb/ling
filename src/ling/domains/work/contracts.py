"""Validated decisions. Authority, target, usage and outcomes never come from a model."""

from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    field_validator,
    model_validator,
)

Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=800)]
Body = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16000)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Options(Strict):
    enabled: bool = True
    internal: bool = False
    background_tools: list[Literal["http", "mcp", "desktop", "video", "computer"]] = Field(
        default_factory=list, max_length=5
    )
    runners: list[Literal["codex", "dsh", "pi"]] = Field(default_factory=list, max_length=3)
    budget: int = Field(default=32, ge=1, le=512, strict=True)


class TextCheck(Strict):
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=180)]
    present: bool = Field(default=True, strict=True)

    @field_validator("text")
    @classmethod
    def single_line(cls, value):
        if len(value.splitlines()) != 1:
            raise ValueError("每项需为单行原文")
        return value


def consistent(checks):
    for check in checks or []:
        if check.present and any(
            not other.present and other.text in check.text for other in checks
        ):
            raise ValueError("必含原文与禁止原文冲突")
    return checks


class Request(Strict):
    require_job: bool = Field(default=False, strict=True)
    checks: list[TextCheck] = Field(default_factory=list, max_length=12)
    _check_text = field_validator("checks")(consistent)
    objective: Short
    job: str | None = Field(
        default=None, pattern=r"^(media|desktop|notepad|video|computer):[a-zA-Z0-9_-]{1,64}$"
    )
    job_revision: int | None = Field(default=None, ge=1, strict=True)
    requirements: str = Field(default="", max_length=3000)
    material: str = Field(default="", max_length=16000)
    goal_id: str | None = Field(default=None, min_length=1, max_length=64)
    goal_revision: str | None = Field(default=None, min_length=1, max_length=80)
    due: AwareDatetime | None = None
    deadline: AwareDatetime | None = None
    delivery: Literal["none", "notify", "deliver"] = "none"
    window_id: str | None = Field(default=None, max_length=64)
    interval_days: int | None = Field(default=None, ge=1, le=365, strict=True)
    missed: Literal["skip", "once"] = "once"

    @model_validator(mode="after")
    def coherent(self):
        if self.goal_revision is not None and not self.goal_id:
            raise ValueError("请先选择一个方向")
        if (self.job or "").startswith("computer:") != (self.job_revision is not None):
            raise ValueError("选定编辑区需同时指定授权版本")
        if self.require_job and not self.job:
            raise ValueError("请先选择需要核对的作业")
        if self.delivery != "none" and not self.window_id:
            raise ValueError("请选择原会话")
        if self.interval_days and not self.due:
            raise ValueError("请选择首次时间")
        if self.deadline and self.due and self.deadline <= self.due:
            raise ValueError("截止时间过早")
        return self


class FieldSelection(Strict):
    grant_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    revision: int = Field(ge=1, strict=True)


class Command(Strict):
    computer: FieldSelection | None = None
    require_job: bool | None = Field(default=None, strict=True)
    checks: list[TextCheck] | None = Field(default=None, max_length=12)
    _check_text = field_validator("checks")(consistent)
    action: Literal[
        "pause",
        "resume",
        "cancel",
        "reschedule",
        "revise",
        "answer",
        "forget",
        "withdraw",
        "cancel_notice",
        "revoke_delivery",
        "approve",
        "decline",
        "stop_child",
        "approve_tool",
        "approve_rewrite",
        "stop_tool",
        "extend",
        "reconcile",
        "refresh",
        "allow_delivery",
        "change_delivery",
    ]
    expected: int = Field(ge=0, strict=True)
    delivery: Literal["none", "notify", "deliver"] | None = None
    series: bool = Field(default=False, strict=True)
    text: Body | None = None
    due: AwareDatetime | None = None
    target: str | None = Field(default=None, max_length=64)


class Step(Strict):
    name: Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,32}$")]
    task: Short
    requires: list[str] = Field(default_factory=list, max_length=16)
    any_of: list[str] = Field(default_factory=list, max_length=16)
    optional: list[str] = Field(default_factory=list, max_length=16)
    required: bool = True


class Decision(Strict):
    action: Literal[
        "read",
        "write",
        "check",
        "wait",
        "ask",
        "submit",
        "stop",
        "plan",
        "search",
        "invoke",
        "read_tool",
        "delegate",
        "dismiss",
        "review",
        "reply",
        "follow_up",
        "read_report",
        "switch",
    ]
    note: str = Field(default="", max_length=800)
    text: Body | None = None
    ref: int | None = Field(default=None, ge=1, strict=True)
    step: str | None = Field(default=None, max_length=32)
    steps: list[Step] = Field(default_factory=list, max_length=16)
    until: AwareDatetime | None = None
    runner: Literal["internal", "codex", "dsh", "pi"] | None = None
    target: str | None = Field(default=None, max_length=64)
    condition: Literal["input", "children", "goal_changed", "knowledge_changed"] | None = None
    accept: bool | None = Field(default=None, strict=True)
    tool: str | None = Field(default=None, min_length=1, max_length=96)
    args: dict[str, JsonValue] = Field(default_factory=dict, max_length=48)
    check_for: Literal["present", "absent", "inspect"] = "present"
    explanation: Short | None = None


class PrivateWrite(Decision):
    """Here the target is a literal excerpt of a draft, not an identifier."""

    action: Literal["write"]
    target: str | None = Field(default=None, max_length=16000)
    occurrence: int | None = Field(default=None, ge=1, strict=True)
