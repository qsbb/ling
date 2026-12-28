"""Relative timestamps on the server only. This is not a microphone-to-speaker clock."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from time import monotonic
from typing import Literal

from ling.contracts.voice_calls import EndState, Kind
from ling.logging_setup import emit_event

log = logging.getLogger(__name__)


@dataclass(slots=True)
class Timing:
    """One timeline per output. Absent milestones stay absent on silence or interruption."""

    origin: float = field(default_factory=monotonic)
    source: Literal["asr", "text"] | None = None
    decided: float | None = None
    submitted: float | None = None
    playable: float | None = None
    synthesis: float | None = None
    pcm: float | None = None
    sent: float | None = None
    reported: float | None = None

    def emit(
        self,
        *,
        device: bool,
        kind: Kind,
        state: EndState,
        turn_id: str | None,
    ) -> None:
        # No voice, transcript, role label, device ID, ticket or vendor diagnostics.
        marks = {
            "decision_ms": self.decided,
            "submit_ms": self.submitted,
            "playable_ms": self.playable,
            "synthesis_ms": self.synthesis,
            "first_pcm_ms": self.pcm,
            "first_send_ms": self.sent,
            "first_progress_ms": self.reported,
            "duration_ms": monotonic(),
        }
        emit_event(
            log,
            logging.INFO,
            event_name="voice_call_output",
            message="通话输出结算",
            attributes={
                "source": self.source or kind,
                "endpoint": "device" if device else "web",
                "outcome": state,
                **({"turn_id": turn_id} if turn_id else {}),
                **{
                    name: round((value - self.origin) * 1000, 1)
                    for name, value in marks.items()
                    if value is not None
                },
            },
        )
