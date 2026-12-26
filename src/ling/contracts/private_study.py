"""An explicit grant for one study. No material, pending draft or answer key in views."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import (
    UUID4,
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StringConstraints,
    model_validator,
)


def _plain(text: str) -> str:
    if any((ord(c) < 32 and c not in "\n\r\t") or 0xD800 <= ord(c) <= 0xDFFF for c in text):
        raise ValueError("须为纯文本")
    return text


# Each persisted piece follows the existing 900-character private-note format.
Piece = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=900), AfterValidator(_plain),
]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StudyReference(Strict):
    id: UUID4
    artifact_sha256: Digest


class StudyOptions(Strict):
    # At most eight versions in a single private receipt. Owners choose their own budget.
    round_limit: StrictInt = Field(ge=1, le=8)
    previous: StudyReference | None = None
    problem: Piece | None = None
    expected: Piece | None = None

    @model_validator(mode="after")
    def require_problem(self) -> Self:
        if self.expected and not self.problem:
            raise ValueError("填写标准答案时请一并提供新题")
        return self


Stage = Literal["choose", "trial", "review", "blind", "apply", "compare", "done"]


class Attempt(Strict):
    question: str
    tried_at: datetime
    hypothesis: str
    work: str
    opened: list[str]
    # Each range is a zero-based, half-open interval in the approved source.
    ranges: dict[str, tuple[int, int]]
    reviewed_at: datetime | None = None
    work_quote: str = ""
    finding: str = ""
    method: str = ""


class StudyChallenge(Strict):
    problem: str
    blind: str
    applied: str | None
    blind_matches: bool | None
    applied_matches: bool | None
    finding: str | None
    blind_quote: str | None
    applied_quote: str | None


class StudyView(Strict):
    round_limit: int
    previous: StudyReference | None
    problem_sha256: str | None
    has_expected: bool
    model: str | None
    stage: Stage | None
    rounds_checked: int
    next_at: datetime | None
    retry_step: int | None
    attempts: list[Attempt]
    challenge: StudyChallenge | None


class StudyRetry(Strict):
    step: StrictInt = Field(ge=0)
