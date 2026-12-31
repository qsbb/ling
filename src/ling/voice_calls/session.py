"""Own one private call. Listening does not borrow the role's speaking lease."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from time import monotonic
from typing import Literal

from fastapi import WebSocket

from ling.contracts.errors import LingError
from ling.contracts.v1 import ErrorCode, Origin
from ling.contracts.voice_calls import (
    UP_HZ,
    AudioPacket,
    ClientError,
    Control,
    CueReceipt,
    Hold,
    InputText,
    Mute,
    Ready,
)
from ling.domains.conversation.service import ConversationService
from ling.domains.presence.availability import rest
from ling.domains.relationship.continuity import respect_boundaries
from ling.infra.db import session_scope
from ling.infra.models import utcnow
from ling.infra.voice_calls import VoiceCall
from ling.kernel.call_delivery import SpokenContext
from ling.kernel.mcp_execution import digest
from ling.kernel.sleep_interrupt import gentle_wake
from ling.kernel.turn_settlement import TurnSourceChanged
from ling.ports.speech import AsrEvent
from ling.voice_calls import evidence
from ling.voice_calls.access import Target
from ling.voice_calls.cues import CueBook
from ling.voice_calls.decisions import (
    Decision,
    Occasion,
    boundaries,
    choose,
    forget_generation,
    recent,
)
from ling.voice_calls.listening import Microphone
from ling.voice_calls.media import Media, ProtocolError
from ling.voice_calls.playback import Output
from ling.voice_calls.recovery import check_sources
from ling.voice_calls.reply import CallReply, phrasing
from ling.voice_calls.tickets import renew, revalidate
from ling.voice_calls.timing import Timing

# Recover a local false start when the recognizer never detected speech.
# Covers the configured ASR endpoint silence plus one further second for delivery.
NO_SPEECH_WAIT = 1.5


@dataclass
class Listening:
    id: str
    mic: int
    finals: list[str] = field(default_factory=list)
    hints: list[str] = field(default_factory=list)
    overlap: int | None = None
    partial: str | None = None

    @property
    def text(self) -> str:
        return "".join(self.finals).strip()


@dataclass(frozen=True)
class Statement:
    text: str
    source: Literal["asr", "text"]
    input_id: str
    event_id: str | None = None
    listen_id: str | None = None
    hint: str = ""
    timing: Timing = field(default_factory=Timing)


class LiveCall(Media):
    def __init__(self, ws: WebSocket, row: VoiceCall, target: Target) -> None:
        super().__init__(ws, row, target)
        self.mic: Microphone | None = None
        self._streams = 0
        self._listens = 0
        self._epoch = 0
        self._accepted = 0
        self._listening: Listening | None = None
        self._speaking = asyncio.Lock()
        self._speaker: asyncio.Task[None] | None = None
        self._planning: asyncio.Task[None] | None = None
        self._recognizers: set[asyncio.Task[None]] = set()
        self.cues = CueBook(self)

    async def _check(self) -> None:
        if self.closing.is_set():
            raise ProtocolError("disconnected")
        await renew(self.ws, self.call.id)

    def _new_epoch(self) -> int:
        self._epoch += 1
        if self._planning and self._planning is not asyncio.current_task():
            self._planning.cancel()
        self._planning = None
        return self._epoch

    def _stale(self, epoch: int) -> bool:
        return self.closing.is_set() or epoch != self._epoch

    async def _decide(self, occasion: Occasion, epoch: int, facts: dict) -> Decision | None:
        return await choose(
            occasion,
            target=self.target,
            router=self.state.router,
            gestures=self.cues.labels(activity=occasion in ("open", "quiet")),
            check=self._check,
            cancelled=lambda: self._stale(epoch),
            facts=facts,
        )

    async def _ring(self, epoch: int) -> bool:
        """The bound call has a ready listener. No microphone or private history before waking."""
        async with session_scope() as db:
            body = await rest(db, self.call.actor_id, utcnow())
        if body.mode != "sleep":
            return True

        async def active(db):
            row = await db.get(VoiceCall, self.call.id, with_for_update=True)
            if not row or row.status != "bound" or self._stale(epoch):
                raise ProtocolError("disconnected")
            await revalidate(db, self.ws, row)
            if self._stale(epoch):
                raise ProtocolError("disconnected")

        reaction = await gentle_wake(
            self.state.settings, self.state.router, actor=self.call.actor_id, generation=body.generation,
            reason="call", stimulus="手机正在响，有人打来语音电话。", stimulus_id=self.call.id, recheck=active,
        )
        if reaction == "awake":
            return True
        if reaction == "stale":
            # Another stimulus or a natural end may have woken her during the observation.
            async with session_scope() as db:
                if (await rest(db, self.call.actor_id, utcnow())).mode != "sleep":
                    return True
        self.terminate("missed" if reaction in ("asleep", "stirred") else "decision_unavailable")
        return False

    async def begin(self, ready: Ready) -> None:
        await self.cues.prepare(ready.resources)
        await self.state.chat_runtime(self.state.settings, self.state.router).refresh()
        epoch = self._epoch
        if not await self._ring(epoch) or self._stale(epoch):
            return
        answer = await self._decide("open", epoch, {"麦克风": self.call.mic})
        if self._stale(epoch):
            return
        if not answer or answer.choice.act == "decline":
            self.terminate("declined" if answer else "decision_unavailable")
            return
        if self.call.mic or answer.phrase.text:
            self.prepare_synthesis()
        mic = await self._start_mic() if self.call.mic else None
        ready_to_listen = await self.connect(mic)
        if not ready_to_listen and self.call.mic:
            await self._input_error("asr_unavailable")
        if self._stale(epoch):
            return
        await self._independent(answer, epoch)
        if answer.choice.after_seconds and not self._stale(epoch):
            self._planning = self.fork(self._quiet(epoch, answer.choice.after_seconds))

    async def _quiet(self, epoch: int, delay: float) -> None:
        await asyncio.sleep(delay)
        if self._stale(epoch) or self.current or self._listening:
            return
        answer = await self._decide("quiet", epoch, {"双方安静了约多少秒": delay})
        if answer and answer.choice.act == "initiative" and not self._stale(epoch):
            self._planning = None
            await self._independent(answer, epoch)

    async def _input_error(self, code: str) -> None:
        await self.send("error", scope="input", code=code, retryable=True)

    async def _start_mic(self) -> Microphone | None:
        generation = self._streams
        await self._check()
        if self.closing.is_set() or self.mic or generation != self._streams:
            return self.mic
        self._streams += 1
        mic = self.mic = Microphone(self._streams)

        async def heard(event: AsrEvent, hint: str) -> None:
            if self.connected and self.mic is mic and not self.closing.is_set():
                await self._heard(mic, event, hint)

        async def failed() -> None:
            if self.mic is mic:
                if self.connected:
                    await self._mute("asr_unavailable")
                else:
                    self.mic = None

        worker = self.fork(mic.run(self.audio, self.speech_call(mic=mic.id), heard, failed))
        self._recognizers.add(worker)
        worker.add_done_callback(self._recognizers.discard)
        await mic.started.wait()
        return mic if self.mic is mic and not mic.stopped else None

    def halt_input(self) -> None:
        self._new_epoch()
        self._streams += 1  # invalidate unmute requests waiting on an authorization check
        if self.mic:
            self.mic.stop()
            self.mic = None

    async def _end_listen(self) -> Listening | None:
        entry, self._listening = self._listening, None
        if entry:
            await self.send("listen.end", listen_id=entry.id, mic_id=entry.mic)
            await self.cues.end_listen(entry.id)
        return entry

    async def _mute(self, error: str = "") -> None:
        self.halt_input()
        await self._end_listen()
        await self.send("mic.state", muted=True, mic_id=None)
        await self._resume(self.current, "muted")
        if error:
            await self._input_error(error)

    async def _unmute(self, generation: int) -> None:
        # New speech or a typed message supersedes the listening decision,
        # but only a later mic control or hangup can cancel an unmute request.
        if generation == self._streams and not self.closing.is_set() and not self.mic:
            mic = await self._start_mic()
            if mic and self.mic is mic:
                await self.send("mic.state", muted=False, mic_id=mic.id)

    async def uplink(self, raw: bytes) -> None:
        try:
            packet = AudioPacket.decode(raw, uplink=True)
            if not self.mic or packet.stream_id != self.mic.id:
                if packet.stream_id > self._streams:
                    raise ProtocolError("invalid_stream")
                return
            out = self.current
            mic = self.mic
            previous = mic.cursor.position
            mic.put(packet, overlap=bool(out and out.active and not out.hold_id and out.sent))
            # Five watermarks per second, tied to accepted audio, not ASR hypotheses.
            # Clients can revoke capture on a stalled socket even without bufferedAmount.
            if previous // (UP_HZ // 5) != mic.cursor.position // (UP_HZ // 5):
                await self.send("mic.ack", mic_id=mic.id, received_until=mic.cursor.position)
        except (ValueError, asyncio.QueueFull):
            await self._mute("audio_gap")

    async def _resume(
        self, out: Output | None, reason: str, *, expected: str | None = None
    ) -> None:
        if out and self.current is out and not self._listening and not expected:
            out.defer_start(False)
        if (
            out
            and self.current is out
            and (hold := out.hold_id)
            and (not expected or hold == expected)
            and out.resume(hold)
        ):
            await self.send("resume", output_id=out.id, hold_id=hold, reason=reason)

    async def held(self, output: Output, hold: Hold) -> None:
        if not self.mic or (
            hold.listen_id and (not self._listening or self._listening.id != hold.listen_id)
        ):
            await self._resume(output, "inactive_input", expected=hold.event_id)
            return

        async def check_silence() -> None:
            await asyncio.sleep(NO_SPEECH_WAIT)
            if not self._listening:
                await self._resume(output, "no_speech", expected=hold.event_id)

        self.fork(check_silence())

    async def cue(self, output: Output, action: str, start: int, *, silent: bool = False) -> None:
        await self.cues.issue(output, action, start, silent=silent)

    async def close_output(self, output: Output) -> None:
        if output.state not in ("completed", "silent"):
            await self.cues.stop(output)
        await super().close_output(output)

    async def renewed(self) -> None:
        await self.cues.watch()

    async def control(self, event: Control) -> None:
        if isinstance(event, CueReceipt):
            await self.cues.receive(event)
        elif isinstance(event, ClientError) and event.scope == "cue":
            await self.cues.stop()
        elif isinstance(event, InputText):
            timing = Timing()
            self._new_epoch()
            await self._end_listen()
            self._submit(
                Statement(
                    event.text,
                    "text",
                    digest(["text", event.event_id])[:32],
                    event_id=event.event_id,
                    timing=timing,
                )
            )
        elif isinstance(event, ClientError) and event.scope == "input" and self.call.mic:
            await self._mute()
        elif isinstance(event, Mute) and self.call.mic:
            if event.muted:
                await self._mute()
            elif not self.mic:
                self.fork(self._unmute(self._streams))
            elif self.mic.started.is_set():
                await self.send("mic.state", muted=False, mic_id=self.mic.id)
        else:
            raise ProtocolError("input_forbidden")

    async def _heard(self, mic: Microphone, event: AsrEvent, hint: str) -> None:
        received = monotonic()
        if not self._listening and not event.text.strip():
            return
        epoch = self._new_epoch()
        entry = self._listening
        if not entry:
            self._listens += 1
            entry = self._listening = Listening(f"l{self._listens}", mic.id)
            await self.send("listen.start", listen_id=entry.id, mic_id=entry.mic)
        if self._stale(epoch) or self.mic is not mic:
            return
        out = self.current
        if out and out.active:
            entry.overlap = out.id
            out.defer_start(True)
            if out.kind == "listener":
                self.fork(out.stop(self, "new_speech"))
        entry.partial = None if event.is_final else event.utterance_id
        if self.call.captions:
            await self.send(
                "transcript",
                listen_id=entry.id,
                utterance_id=event.utterance_id,
                revision=event.revision,
                text=event.text,
                final=event.is_final,
            )
        if not event.is_final or self._stale(epoch):
            return
        if event.text.strip():
            entry.finals.append(event.text)
            if hint:
                entry.hints.append(hint)
        if not entry.text:
            await self._end_listen()
            await self._resume(out, "no_speech")
            return
        self._planning = self.fork(self._take_turn(entry, epoch, Timing(origin=received)))

    async def _take_turn(self, entry: Listening, epoch: int, timing: Timing) -> None:
        out = self.current
        speaking = bool(out and out.active and out.id == entry.overlap and out.sent)
        decision = await self._decide(
            "listen",
            epoch,
            {
                "已听清的原话": entry.finals,
                "声音线索": entry.hints,
                "你有尚未说完的话": speaking,
                "你刚才已说出的部分": out.text if out and out.id == entry.overlap else "",
                "本机已为对方停住": bool(speaking and out and out.hold_id),
            },
        )
        if self._stale(epoch) or self._listening is not entry:
            return
        timing.decided = monotonic()
        # A failed small-model decision may not lose an otherwise valid user statement.
        if decision and decision.choice.act == "backchannel" and speaking:
            await self._end_listen()
            await self._resume(out, "backchannel")
            return
        if decision and decision.choice.act == "wait":
            if out and (speaking or out.waiting_for_input):
                await out.stop(self, "listening")
            if self._stale(epoch):
                return
            if decision.phrase.text or decision.phrase.action:
                self.fork(self._independent(decision, epoch, entry))
            if not decision.choice.after_seconds:
                return
            await asyncio.sleep(decision.choice.after_seconds)
        if self._stale(epoch) or self._listening is not entry or entry.partial:
            return
        self._planning = None
        await self._end_listen()
        self._submit(
            Statement(
                entry.text,
                "asr",
                digest(["asr", entry.mic, entry.id])[:32],
                timing=timing,
                listen_id=entry.id,
                hint="\n这次通话的声音线索（估算，可能受设备、噪声和声调影响）："
                + "。".join(entry.hints)
                if entry.hints
                else "",
            )
        )

    def _submit(self, item: Statement) -> None:
        item.timing.source = item.source
        item.timing.submitted = monotonic()
        self._accepted += 1
        self.fork(self._reply(item, self._accepted, self._epoch))

    async def _reply(self, item: Statement, number: int, epoch: int) -> None:
        previous = self.current
        if previous and previous.active:
            await previous.stop(self, "new_input")
        async with self._speaking:
            if self.closing.is_set():
                return
            self._speaker = asyncio.current_task()
            out = await self.open_output("reply", input_id=item.input_id, listen_id=item.listen_id)
            out.timing = item.timing
            if self._listening:
                out.defer_start(True)
            try:
                if number < self._accepted:
                    out.seal("interrupted")
                reply = CallReply(self, out, item.source, item.hint, self.cues.labels())
                try:
                    turn = await reply.receive(item.text)
                except LingError as exc:
                    # Reject the command, keeping actual access revocations terminal.
                    if exc.code != ErrorCode.forbidden or exc.detail != "private_chat_required":
                        raise
                    out.seal("failed")
                    await self.send(
                        "error",
                        scope="output",
                        output_id=out.id,
                        code=exc.detail,
                        retryable=False,
                        **({"event_id": item.event_id} if item.event_id else {}),
                    )
                    return
                await self.send(
                    "input.accepted",
                    input_id=item.input_id,
                    source=item.source,
                    listen_id=item.listen_id,
                    event_id=item.event_id,
                )
                failed = False
                async for update in turn.events():
                    if update.event in ("turn.failed", "turn.error"):
                        failed = True
                await turn.wait_finished()
                if failed and out.state is None:
                    out.seal("failed")
                    await self.send(
                        "error",
                        scope="output",
                        code="output_failed",
                        output_id=out.id,
                        retryable=False,
                    )
                if out.state is None:
                    await self.render(out, [])
            finally:
                await self.close_output(out)
                self._speaker = None
            # The role may leave room for a response. Never arm this from a draft,
            # an interrupted phrase, a newer utterance or a non-call channel.
            if (
                reply.reconsider_after
                and not failed
                and out.state == "completed"
                and not self._stale(epoch)
                and not self._listening
            ):
                self._planning = self.fork(self._quiet(epoch, reply.reconsider_after))

    async def _independent(
        self, decision: Decision, epoch: int, entry: Listening | None = None
    ) -> None:
        """A greeting or a listening response can speak without creating a user message."""
        phrase = decision.phrase
        if not phrase.text and not phrase.action:
            return
        wid = self.target.window_id
        assert wid
        lease = self.state.speak_lease
        owner = dict(actor_id=self.call.actor_id, window_id=wid, turn_id=f"{self.call.id}:e{epoch}")

        async def valid() -> None:
            # Once the greeting is audible, a backchannel can resume it on the same cursor.
            audible = self.current and self.current.kind == "initiative" and self.current.sent
            if (
                self.closing.is_set()
                or (not audible and self._stale(epoch))
                or (entry and self._listening is not entry)
            ):
                raise TurnSourceChanged
            if not await lease.extend(**owner):
                raise TurnSourceChanged
            async with session_scope() as db:
                if await forget_generation(db, self.target) != decision.generation:
                    raise TurnSourceChanged
                live = await recent(db, self.target)
                rules = await boundaries(db, self.target, proactive=entry is None)
                if (
                    tuple(m[0] for m in live) != decision.sources
                    or respect_boundaries(phrase.text, rules) != phrase.text
                    or respect_boundaries(phrase.instruction, rules) != phrase.instruction
                ):
                    raise TurnSourceChanged

        async with self._speaking:
            if self._stale(epoch) or self._listening is not entry:
                return
            self._speaker = asyncio.current_task()
            try:
                if not (await lease.acquire(**owner)).acquired:
                    await lease.leave(**owner)
                    return
                await valid()
                out = await self.open_output(
                    "listener" if entry else "initiative", listen_id=entry.id if entry else None
                )
                out.context = SpokenContext(
                    source_ids=decision.sources, generation=decision.generation
                )
                out.verify_attempt = valid
                try:
                    if phrase.action and not phrase.text:
                        await self.check(out)
                        await self.cue(out, phrase.action, 0, silent=True)
                    played = await self.render(out, phrasing(phrase))
                    if played.text:
                        async with session_scope() as db:
                            conversation = ConversationService(
                                db, actor_id=self.call.actor_id, persona_id=self.target.persona_id
                            )
                            await check_sources(
                                db,
                                self.call,
                                subject_id=self.target.subject_id,
                                window_scope=self.target.window_scope,
                                context=out.context,
                                turn_id=None,
                            )
                            message = await conversation.add_message(
                                wid,
                                role="actor",
                                text=played.text,
                                origin=Origin.model_inference,
                            )
                            await evidence.settle(
                                db, self.call.id, out, message_id=message.message_id
                            )
                finally:
                    out.verify_attempt = None
                    await self.close_output(out)
            except TurnSourceChanged:
                return
            finally:
                await lease.release(**owner)
                self._speaker = None

    async def drain(self) -> None:
        await self.cues.stop()
        if self._speaker and self._speaker is not asyncio.current_task():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(self._speaker), 8)
        if self._recognizers:
            await asyncio.wait(tuple(self._recognizers), timeout=1)
