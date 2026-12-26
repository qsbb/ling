"""Computer control. IDs are opaque. Only the companion knows window handles and screen offsets."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import (
    UUID4,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StringConstraints,
    model_validator,
)

# Bound both the wire allocation and decoded image (one 4K display). Larger
# desktops are sampled locally and retain the inverse coordinate transform.
MAX_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 4096 * 2304
MAX_TEXT_FRAME = 512 * 1024
MAX_TARGETS = 256
Ref = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
Label = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=80, pattern=r"^[^\p{Cc}]+$"),
]
Count = Annotated[StrictInt, Field(ge=1)]
Index = Annotated[StrictInt, Field(ge=0)]
Text = Annotated[str, StringConstraints(min_length=1, max_length=12000, pattern=r"^[^\x00]+$")]
Goal = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=1024, pattern=r"^[^\x00]+$"),
]
Source = Literal["manual", "life", "work"]
Mode = Literal["read", "field", "operate"]
Effect = Literal["not_called", "observed", "unchanged", "verified", "partial", "unknown"]
Check = Literal["explore", "value", "copy", "review", "artifact"]
OutputFormat = Literal["png", "json", "text"]
RegionResult = Literal["matches", "unchanged", "outside", "resized", "unsupported"]
V2_PROTOCOL = "ling.computer.v2"
V2_FRAMES = "ling.computer.v2.frames"
# At 1 MiB/s this keeps the serialized part of a frame near one local handover poll.
FRAME_BLOCK = 64 * 1024
V2_MEDIA = "application/vnd.ling.computer.v2+json"
InputKind = Literal[
    "invoke", "set_value", "click", "drag", "scroll", "key", "type_text", "switch", "launch"
]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class ProjectBase(Strict):
    project_ref: Ref
    base: Count


class SavedVersion(ProjectBase):
    number: Count
    separate: StrictBool

    @model_validator(mode="after")
    def newer(self) -> Self:
        if self.number <= self.base:
            raise ValueError("保存时需要新的本机版本号")
        return self


class ArtifactRead(Strict):
    """Only the facts known on the selected device, never the name or a content hash."""

    original: Literal["same", "changed", "unavailable"]
    output: Literal["missing", "occupied", "unavailable", "incomplete", "limit", "removed", "ready"]
    version_ref: Ref | None = None
    region: RegionResult | None = None
    saved: SavedVersion | None = None

    @model_validator(mode="after")
    def bound(self) -> Self:
        if (self.output == "ready") != bool(self.version_ref):
            raise ValueError("可读成果必须绑定具体版本")
        if self.region and (not self.version_ref or self.original != "same"):
            raise ValueError("改动区域核对需要相符的原件和可读版本")
        if self.saved and self.region not in (None, "matches"):
            raise ValueError("改动区域未通过核对")
        if self.saved and (not self.version_ref or self.original != "same"):
            raise ValueError("本机留存需要相符的原件和可读版本")
        return self


class ArtifactView(Strict):
    format: OutputFormat
    original: Literal["pending", "same", "changed", "unavailable"]
    output: Literal[
        "pending", "missing", "occupied", "unavailable", "incomplete", "limit", "removed", "ready"
    ]
    version: Index
    region: RegionResult | None = None
    review: Literal["pending", "waiting", "rechecking", "accepted"]
    saved: SavedVersion | None = None


class Scope(Strict):
    scope_ref: Ref
    label: Label
    kind: Literal["window", "field", "desktop"]
    actions: list[InputKind]
    pixels: StrictBool = False
    verify_copy: StrictBool = False
    artifact: OutputFormat | None = None
    project: ProjectBase | None = None
    guarded_copy: StrictBool | None = None
    check_region: StrictBool | None = None

    @model_validator(mode="after")
    def supported(self) -> Self:
        actions = set(self.actions)
        if self.check_region is not None and (
            not self.check_region or not self.guarded_copy or self.artifact != "png"
        ):
            raise ValueError("改动区域核对需要 PNG 副本引导")
        if self.guarded_copy is not None and (not self.guarded_copy or not self.artifact):
            raise ValueError("原件保护需要指定导出文件格式")
        if self.project and not self.artifact:
            raise ValueError("本机版本库需要原件与导出核对")
        if self.artifact and (self.kind == "field" or self.verify_copy):
            raise ValueError("成果核对需为窗口或桌面单独指定原件与输出")
        if self.kind == "field" and (actions - {"set_value"} or self.pixels or self.verify_copy):
            raise ValueError("固定编辑区只支持本地控件读写")
        if self.kind != "desktop" and actions.intersection({"launch", "switch"}):
            raise ValueError("跨应用操作需要专用桌面")
        if not self.pixels and actions.intersection({"click", "drag", "scroll"}):
            raise ValueError("像素操作需要画面")
        return self


class Destination(Strict):
    key: Ref
    label: str


class GrantRequest(Strict):
    expected_revision: Index
    scope_ref: Ref
    purposes: Annotated[list[Source], Field(min_length=1, max_length=3)]
    mode: Mode
    action_model: Ref
    vision_model: Ref | None = None
    confirm_input: StrictBool = False
    expires_at: AwareDatetime | None = None
    remember_until: AwareDatetime | None = None

    @model_validator(mode="after")
    def distinct_purposes(self) -> Self:
        if self.remember_until and (
            "life" not in self.purposes
            or self.mode == "field"
            or (self.expires_at and self.remember_until > self.expires_at)
        ):
            raise ValueError("仅自用窗口可保留所选观察，且不超过本次授权")
        if len(set(self.purposes)) != len(self.purposes):
            raise ValueError("用途不应重复")
        return self


class NewRun(Strict):
    request_id: UUID4
    grant_id: Ref
    grant_revision: Count
    goal: Goal
    check: Check
    value: Text | None = None
    review_sources: StrictBool = False

    @model_validator(mode="after")
    def has_value(self) -> Self:
        if (self.check == "value") != (self.value is not None):
            raise ValueError("只有核对编辑区时需提供目标正文")
        return self


class Change(Strict):
    command_id: UUID4
    expected_revision: Count
    expected_goal_rev: Count


class Revise(Change):
    goal: Goal
    # Omission keeps the original verification and exact manuscript.
    value: Text | None = None


class Answer(Change):
    decision_id: Ref
    answer: Goal


class Command(Strict):
    command_id: UUID4
    kind: Literal["pause", "resume", "stop", "approve", "reject"]
    expected_revision: Count
    decision_id: Ref | None = None

    @model_validator(mode="after")
    def confirmation(self) -> Self:
        if (self.kind in {"approve", "reject"}) != (self.decision_id is not None):
            raise ValueError("确认操作必须对应当前决定")
        return self


class GrantView(Strict):
    id: str
    revision: int
    scope: Scope
    purposes: list[Source]
    mode: Mode
    confirm_input: bool
    pixels: bool
    expires_at: AwareDatetime | None
    remember_until: AwareDatetime | None = None
    available: bool
    reason: str


class ReadingView(Strict):
    id: Ref
    recorded_at: AwareDatetime
    expires_at: AwareDatetime


class ReadingRemoval(Strict):
    removed: Index
    stopped: Index
    awaiting_receipt: bool


class Point(Strict):
    x: Index
    y: Index


class Crop(Point):
    width: Count
    height: Count

    def window_point(self, point: Point, width: int, height: int) -> Point:
        """The centre of the sampled pixel, relative to the selected window only."""
        if point.x >= width or point.y >= height:
            raise ValueError("落点超出观察画面")
        return Point(
            x=self.x + (2 * point.x + 1) * self.width // (2 * width),
            y=self.y + (2 * point.y + 1) * self.height // (2 * height),
        )


class WindowRegion(Strict):
    width: Count
    height: Count
    area: Crop

    @model_validator(mode="after")
    def bounded(self) -> Self:
        if (
            self.width * self.height > 4 * MAX_PIXELS
            or self.area.x + self.area.width > self.width
            or self.area.y + self.area.height > self.height
        ):
            raise ValueError("裁剪区域超出共享窗口")
        return self


class PointerPreview(Strict):
    width: Count
    height: Count
    points: Annotated[list[Point], Field(min_length=1, max_length=256)]


class ControlExcerpt(Strict):
    step: Literal["previous", "current"]
    received_at: AwareDatetime
    truncated: StrictBool
    field: Literal["name", "value"]
    text: str


class ReviewReport(Strict):
    """Only the interpretation is model-written. Excerpts are selected by the server."""

    conclusion: Goal
    sources: Annotated[list[ControlExcerpt], Field(min_length=1)]


class DecisionView(Strict):
    id: str
    kind: Literal["input", "review", "uncertain", "question"]
    action: str
    detail: str = ""
    target: str
    text: str | None = None
    pointer: PointerPreview | None = None
    report: ReviewReport | None = None


class PriorAction(Strict):
    goal_rev: Count
    seq: Count
    action: InputKind
    dispatch: Literal["not_called", "returned", "partial", "unknown"]
    effect: Effect
    pending: bool


class RunView(Strict):
    id: str
    grant_id: str
    source: Source
    goal: str
    scope: str
    check: Check
    state: Literal["queued", "running", "waiting", "paused", "stopping", "ended"]
    reason: str
    outcome: str
    revision: int
    goal_rev: Count = 1
    previous_action: PriorAction | None = None
    review_sources: bool = False
    release: Literal["pending", "unconfirmed"] | None = None
    artifact: ArtifactView | None = None
    seq: int
    summary: str
    decision: DecisionView | None
    created_at: AwareDatetime
    updated_at: AwareDatetime


class Status(Strict):
    reading_days: Index | None = None
    connected: bool
    ready: bool
    paused: bool
    taken: bool
    scope: Scope | None
    action_model: Destination | None
    vision_model: Destination | None
    grants: list[GrantView]
    runs: list[RunView]


class Read(Strict):
    kind: Literal["observe", "controls", "wait", "finish", "yield", "ask"]
    crop: Crop | None = None
    question: Goal | None = None

    @model_validator(mode="after")
    def region(self) -> Self:
        if self.crop and self.kind != "observe":
            raise ValueError("只有观察可选择局部")
        if self.question and self.kind != "ask":
            raise ValueError("只能在询问时提出问题")
        return self


class Reflect(Strict):
    """Select one observed string. A model interpretation is never a witnessed fact."""

    kind: Literal["reflect"]
    target_ref: Ref
    field: Literal["name", "value"]
    with_thought: StrictBool = False


class Invoke(Strict):
    kind: Literal["invoke", "launch", "switch"]
    target_ref: Ref


class Edit(Strict):
    kind: Literal["set_value", "type_text"]
    target_ref: Ref
    text: Text | None = None
    material: Literal["selected"] | None = None

    @model_validator(mode="after")
    def one_content(self) -> Self:
        if (self.text is None) == (self.material is None):
            raise ValueError("指定正文或使用已选稿件")
        return self


class Key(Strict):
    kind: Literal["key"]
    target_ref: Ref
    key: Literal[
        "Enter",
        "Escape",
        "Tab",
        "Space",
        "Backspace",
        "Delete",
        "Home",
        "End",
        "Left",
        "Right",
        "Up",
        "Down",
        "PageUp",
        "PageDown",
        "Ctrl+A",
        "Ctrl+Z",
        "Ctrl+Y",
        "Ctrl+S",
        "Ctrl+Shift+S",
        "Shift+Tab",
    ]


class Click(Strict):
    kind: Literal["click"]
    point: Point
    button: Literal["left", "right"] = "left"


class Drag(Strict):
    kind: Literal["drag"]
    points: Annotated[list[Point], Field(min_length=2, max_length=256)]


class Scroll(Strict):
    kind: Literal["scroll"]
    point: Point
    # Signed Windows wheel detents, not raw WHEEL_DELTA units.
    ticks: Annotated[StrictInt, Field(ge=-120, le=120)]

    @model_validator(mode="after")
    def moving(self) -> Self:
        if not self.ticks:
            raise ValueError("滚动量不能为零")
        return self


Action = Annotated[Invoke | Edit | Key | Click | Drag | Scroll, Field(discriminator="kind")]
Choice = Annotated[
    Read | Reflect | Invoke | Edit | Key | Click | Drag | Scroll, Field(discriminator="kind")
]


# An explicit document role is required to cite its value after navigation.
# A plain Document with no offered actions might still be a writable editor.
READ_ONLY_DOCUMENT = "ReadOnlyDocument"


class Target(Strict):
    target_ref: Ref
    state_ref: Ref
    role: Annotated[str, Field(max_length=48)]
    name: Annotated[str, Field(max_length=160)]
    value: Annotated[str, Field(max_length=1024)] = ""
    actions: list[InputKind]
    focused: StrictBool = False


class Hello(Strict):
    type: Literal["hello"]
    version: Literal["computer.v1", "computer.v2"]
    scope: Scope
    arbitration: Literal["desktop.v1"]
    wake: StrictBool = False
    max_image_bytes: Annotated[Count, Field(le=MAX_BYTES)] = MAX_BYTES

    @model_validator(mode="after")
    def versioned(self) -> Self:
        if self.version == "computer.v1" and self.scope.artifact:
            raise ValueError("成果核对需要新版连接")
        return self


class Connected(Strict):
    epoch: Count


class Welcome(Connected):
    type: Literal["welcome"]
    version: Literal["computer.v1", "computer.v2"]
    pairing_rev: Index


class FrameReady(Connected):
    """The service has received this specific PNG. It still needs a fresh observation."""

    type: Literal["frame_ready"]
    watch_id: Ref
    frame_id: Ref


class Wake(Connected):
    # An optional hint to send a fresh pulse, never an instruction to capture or act.
    type: Literal["wake"]


class Pulse(Connected):
    type: Literal["pulse"]
    request_ref: Ref
    ready: StrictBool
    taken: StrictBool
    idle: StrictBool
    released_watch: Ref | None = None


class Bound(Connected):
    run_id: Ref
    run_revision: Count


class Watch(Bound):
    type: Literal["watch"]
    request_ref: Ref
    watch_id: Ref
    goal_rev: Count | None = None
    grant_revision: Count
    scope_ref: Ref
    mode: Mode
    pixels: StrictBool
    crop: Crop | None = None
    # Re-observe the previous crop after confirmation without caching the image.
    viewport: Ref | None = None
    local_frame: Literal[True] | None = None
    compare_previous: Literal[True] | None = None
    remaining_ms: Count
    check: Check
    # Issued only after explicit review, for one device-generated version reference.
    keep_version: Ref | None = None
    # Only the confirmed version. Never sent on read-only requests.
    value: Text | None = None


class Renew(Bound):
    type: Literal["renew"]
    watch_id: Ref
    goal_rev: Count
    request_ref: Ref
    remaining_ms: Count


class Inspect(Bound):
    type: Literal["inspect"]
    watch_id: Ref
    obs_id: Ref
    action: Annotated[Click | Drag | Scroll, Field(discriminator="kind")]


class Inspected(Bound):
    type: Literal["inspected"]
    watch_id: Ref
    obs_id: Ref
    dependency_ref: Ref | None


class Unwatch(Bound):
    type: Literal["unwatch"]
    wait_change: StrictBool = False
    settled_op: Ref | None = None


class Frame(Strict):
    frame_id: Ref
    width: Count
    height: Count
    byte_length: Annotated[Index, Field(le=MAX_BYTES)]
    local: Literal[True] | None = None
    format: Literal["png"]
    window: WindowRegion | None = None

    @model_validator(mode="after")
    def allocation(self) -> Self:
        if (self.byte_length == 0) != bool(self.local) or (self.local and not self.window):
            raise ValueError("纯本机复核必须有几何信息且不传图像")
        if self.width * self.height > MAX_PIXELS:
            raise ValueError("画面超出约定尺寸")
        return self


class Observation(Bound):
    type: Literal["observation"]
    watch_id: Ref
    obs_id: Ref
    scope_ref: Ref
    capture_seq: Count
    scene_ref: Ref
    unchanged: Literal[True] | None = None
    # Opaque local identities for an unresolved input, independent of a new sharing session.
    surface_ref: Ref | None = None
    output_ref: Ref | None = None
    artifact: ArtifactRead | None = None
    targets: Annotated[list[Target], Field(max_length=MAX_TARGETS)]
    frame: Frame | None = None
    truncated: StrictBool = False
    issue: Literal[
        "", "unavailable", "private", "composing", "capture_failed", "target_changed", "timeout"
    ] = ""
    # Local comparisons only. No original file, path or private sibling fields.
    check_result: Literal["", "value_matches", "copy_created", "copy_exists"] = ""

    @model_validator(mode="after")
    def unique_targets(self) -> Self:
        if len({t.target_ref for t in self.targets}) != len(self.targets):
            raise ValueError("控件引用不能重复")
        return self


class Operation(Bound):
    op_id: Ref
    seq: Count


class Prepare(Operation):
    type: Literal["prepare"]
    watch_id: Ref
    obs_id: Ref
    action: Action


class Ready(Operation):
    type: Literal["ready"]
    ready_id: Ref
    problem: Literal["", "taken", "busy", "stale", "unsupported", "unavailable", "composing"] = ""


class Permit(Operation):
    type: Literal["permit"]
    ready_id: Ref
    remaining_ms: Count


class Receipt(Operation):
    type: Literal["receipt"]
    dispatch: Literal["not_called", "returned", "partial", "unknown"]
    effect: Effect
    proof: Literal["", "value_matches", "copy_created", "control_changed", "scene_changed"] = ""

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.dispatch != "returned" and (self.effect != self.dispatch or self.proof):
            raise ValueError("执行状态与结果不一致")
        if self.dispatch == "returned" and self.effect == "not_called":
            raise ValueError("已调用不能报告未调用")
        if (self.effect in {"verified", "observed"}) != bool(self.proof):
            raise ValueError("已观察的变化要有对应依据")
        if (self.effect == "verified") != (self.proof in {"value_matches", "copy_created"}):
            raise ValueError("界面变化和核对结果需要各自的证据")
        return self


class Query(Operation):
    type: Literal["status"]
    original_epoch: Count


class Report(Query):
    type: Literal["status"] = "status"
    receipt: Receipt | None


class Ack(Connected):
    type: Literal["ack"]
    settled_op: Ref
