"""Existing v1 chat wire format. SSE data and stop receipts have no version field."""

from __future__ import annotations

from typing import Annotated, Any, ClassVar, Literal

from pydantic import Field, StrictBool, StrictInt

from ling.contracts.v1 import ErrorBody, IdStr, OutboundRecallState, StrictModel, TurnState

Positive = Annotated[StrictInt, Field(gt=0)]
Terminal = Literal[TurnState.completed, TurnState.failed, TurnState.stopped]


class TurnAttempt(StrictModel):
    turn_id: IdStr
    attempt: Positive


class StopReceipt(TurnAttempt):
    """停止请求返回时的状态。was_running 只说明是否通知到本进程的任务。"""

    state: Terminal | Literal[TurnState.stopping]
    was_running: StrictBool


class ResumeData(TurnAttempt):
    event: ClassVar[str]


class TurnResumed(ResumeData):
    """complete 仅表示能从此游标接续，不能据此判定轮次已结束。"""

    event = "turn.resumed"
    cursor: Annotated[StrictInt, Field(ge=0, alias="from")]
    complete: StrictBool
    state: TurnState
    retriable: StrictBool


class TurnSnapshot(ResumeData):
    event = "turn.snapshot"
    text: str
    reason: str


class ResumeDelta(ResumeData):
    event = "delta"
    sequence: Positive
    text: str


class TurnDeferred(ResumeData):
    """旧记录可能只有一部分安排。延后没有发送回执。"""

    event = "turn.deferred"
    delay_id: IdStr | None = None
    requested_seconds: StrictInt | None = None
    applied_seconds: StrictInt | None = None
    clamped: StrictBool | None = None
    due_at: str | None = None
    hard_deadline_at: str | None = None
    note: str | None = None


class ReplayRecall(StrictModel):
    state: OutboundRecallState | Literal["rejected"]
    message_id: IdStr | None = None
    recalled_at: str | None = None
    note: str | None = None


class TurnFinished(ResumeData):
    event = "turn.finished"
    state: Terminal
    retriable: StrictBool
    error: ErrorBody | None = None
    decision: Literal["recall", "silence"] | None = None
    recall_result: ReplayRecall | None = None


def _data_schema(model: type[ResumeData]) -> dict[str, Any]:
    # The models are acyclic. Resolve local Pydantic references before embedding
    # them in an OpenAPI document, where #/$defs would point at the wrong root.
    schema = model.model_json_schema(mode="serialization", by_alias=True)
    definitions = schema.pop("$defs", {})

    def inline(value: Any) -> Any:
        if isinstance(value, list):
            return [inline(item) for item in value]
        if isinstance(value, dict):
            if "$ref" in value:
                return inline(definitions[value["$ref"].split("/")[-1]])
            return {key: inline(item) for key, item in value.items()}
        return value

    return inline(schema)


# Keep the response a stream. Each event's data line carries one JSON document.
RESUME_STREAM = {
    "schema": {"type": "string"},
    # OpenAPI 3.1 Media Type Objects only allow extensions for per-event
    # schemas. Keep the body a string for generators that do not read these.
    "x-itemSchema": {
        "oneOf": [
            {
                "type": "object",
                "required": ["event", "data"],
                "properties": {
                    "event": {"type": "string", "const": model.event},
                    "data": {
                        "type": "string",
                        "contentMediaType": "application/json",
                        "contentSchema": _data_schema(model),
                    },
                },
            }
            for model in (TurnResumed, TurnSnapshot, ResumeDelta, TurnDeferred, TurnFinished)
        ]
    },
}
