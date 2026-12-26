"""ling.call.v1 — a bound socket carries exactly one call or voice preview."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, RootModel, StringConstraints, model_validator

PROTOCOL = "ling.call.v1"
MEDIA_PATH = "/v1/voice-calls/media"
UP_HZ = 16_000
DOWN_HZ = 24_000
FRAME_MS = 20
MIC_SAMPLES = UP_HZ * FRAME_MS // 1000
SPEAKER_SAMPLES = DOWN_HZ * FRAME_MS // 1000
HEADER = struct.Struct(">IIQ")
MAX_CONTROL_BYTES = 32_768
MAX_POSITION = 2**53 - 1  # JSON/JavaScript interoperable cursor
Ref = Annotated[
    str, StringConstraints(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_:.~-]+$")
]
Title = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=64, pattern=r"^[^\p{Cc}]+$"),
]
StreamId = Annotated[int, Field(ge=1, lt=2**32)]
Position = Annotated[int, Field(ge=0, le=MAX_POSITION)]
SourceKind = Literal["clone", "design", "system"]
Purpose = Literal["preview", "call"]
EndState = Literal["completed", "interrupted", "failed", "unknown", "silent"]
Kind = Literal["reply", "listener", "initiative", "preview"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class ImportVoice(Strict):
    provider_id: Title
    alias: Title
    source_kind: SourceKind
    voice_id: Annotated[str, StringConstraints(min_length=1, max_length=256, pattern=r"^[\w.-]+$")]
    authorized: bool

    @model_validator(mode="after")
    def confirm_usage(self) -> ImportVoice:
        if not self.authorized:
            raise ValueError("请确认已获得使用这副声线的授权")
        return self


class CreateCall(Strict):
    protocol: Literal["ling.call.v1"]
    request_id: Ref
    profile_ref: Ref
    input: Literal["pcm", "text"]
    captions: bool = False


class Preview(Strict):
    request_id: Ref
    sample: Literal["warm", "quiet", "long"]


class Invite(Strict):
    call_id: Ref
    media_path: str = MEDIA_PATH
    ticket: str
    expires_at: str
    purpose: Purpose


class Profile(Strict):
    available: bool
    reason: str = ""
    profile_ref: str = ""
    voice_alias: str = ""
    recipient_label: str = ""
    destinations: list[str] = Field(default_factory=list)
    captions_allowed: bool = False
    mic_allowed: bool = False
    retention: str = ""


ResourceKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:-]{1,96}$")]


class CallGrant(Strict):
    enabled: bool
    source: Ref | None = None
    resource: ResourceKey | None = None
    captions: bool = False
    revision: Position
    snapshot: Ref


class Bind(Strict):
    type: Literal["bind"]
    call_id: Ref
    ticket: Ref


class Resource(Strict):
    resource: ResourceKey
    revision: ResourceKey
    attachment: Ref


class Ready(Strict):
    type: Literal["ready"]
    capture: bool
    playback: bool
    resources: list[Resource] = Field(default_factory=list, max_length=8)


class InputText(Strict):
    type: Literal["input.text"]
    event_id: Ref
    text: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=4000, pattern=r"^[^\x00]+$"
        ),
    ]


class Playback(Strict):
    type: Literal["playback"]
    output_id: StreamId
    played_until: Position
    state: Literal["playing", "done", "failed"]


class Hold(Strict):
    type: Literal["hold"]
    event_id: Ref
    output_id: StreamId
    played_until: Position
    listen_id: Ref | None = None


class Interrupt(Strict):
    type: Literal["interrupt"]
    event_id: Ref
    output_id: StreamId
    played_until: Position
    reason: Ref


class Mute(Strict):
    type: Literal["mute"]
    event_id: Ref
    muted: bool


class Hangup(Strict):
    type: Literal["hangup"]
    event_id: Ref
    output_id: StreamId | None = None
    played_until: Position | None = None

    @model_validator(mode="after")
    def cursor_target(self) -> Hangup:
        if (self.output_id is None) != (self.played_until is None):
            raise ValueError("最后播放位置必须绑定当前输出")
        return self


class CueReceipt(Strict):
    type: Literal["cue.receipt"]
    cue_id: Ref
    operation_id: Ref
    state: Literal[
        "accepted", "started", "completed", "cancelled", "rejected", "expired", "failed", "unknown"
    ]
    evidence: Ref


class ClientError(Strict):
    type: Literal["error"]
    code: Ref
    scope: Literal["call", "input", "output", "cue"]
    retryable: bool
    output_id: StreamId | None = None


type Control = InputText | Playback | Hold | Interrupt | Mute | Hangup | CueReceipt | ClientError


class ControlFrame(RootModel[Control]):
    root: Control = Field(discriminator="type")


@dataclass(frozen=True, slots=True)
class AudioPacket:
    """Header is network order. Signed mono PCM payload stays little-endian."""

    stream_id: int
    seq: int
    start_sample: int
    pcm: bytes

    def encode(self) -> bytes:
        self._check()
        return HEADER.pack(self.stream_id, self.seq, self.start_sample) + self.pcm

    @classmethod
    def decode(cls, data: bytes, *, uplink: bool) -> AudioPacket:
        limit = MIC_SAMPLES if uplink else SPEAKER_SAMPLES
        if not HEADER.size < len(data) <= HEADER.size + limit * 2:
            raise ValueError("invalid_frame")
        stream_id, seq, start = HEADER.unpack_from(data)
        packet = cls(stream_id, seq, start, data[HEADER.size :])
        packet._check()
        return packet

    def _check(self) -> None:
        if (
            not 0 < self.stream_id < 2**32
            or not 0 <= self.seq < 2**32
            or not 0 <= self.start_sample <= MAX_POSITION
            or not self.pcm
            or len(self.pcm) % 2
            or len(self.pcm) > SPEAKER_SAMPLES * 2
        ):
            raise ValueError("invalid_frame")


@dataclass(slots=True)
class AudioCursor:
    stream_id: int
    seq: int = 0
    position: int = 0

    def accept(self, packet: AudioPacket) -> bool:
        if packet.stream_id != self.stream_id or packet.seq < self.seq:
            return False
        if (packet.seq, packet.start_sample) != (self.seq, self.position):
            raise ValueError("audio_gap")
        self.seq += 1
        self.position += len(packet.pcm) // 2
        return True

    def send(self, pcm: bytes) -> bytes:
        packet = AudioPacket(self.stream_id, self.seq, self.position, pcm)
        data = packet.encode()
        self.accept(packet)
        return data
