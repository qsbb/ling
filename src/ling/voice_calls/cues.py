"""Timed presentation on the answering endpoint, using its existing action grants."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any

from ling.contracts.voice_calls import DOWN_HZ, CueReceipt, Resource
from ling.infra.db import session_scope
from ling.infra.models import UniversalCall, UniversalRule, utcnow
from ling.infra.voice_calls import CallOutput, VoiceCall
from ling.universal import dialogue
from ling.universal import service as devices
from ling.universal.protocol import Receipt, validate
from ling.voice_calls.media import Media, ProtocolError
from ling.voice_calls.playback import Output
from ling.voice_calls.tickets import revalidate


@dataclass(frozen=True)
class Gesture:
    option: dialogue.Option
    args: dict[str, str]
    label: str
    activity: bool


def gestures(option: dialogue.Option, activity: bool) -> list[Gesture]:
    """Only one-shot model motion/face options, never arbitrary tools or control actions."""
    if option.cap.get("kind") != "action" or option.review or option.mode != "exact":
        return []
    prefix = option.cap["id"].split(".", 1)[0]
    if prefix not in ("motion", "face"):
        return []
    schema = option.schema
    props = schema.get("properties", {})
    if not isinstance(props, dict):
        return []
    key = "expression" if prefix == "face" else "motion"
    if prefix == "motion" and "name" in props and "motion" not in props:
        key = "name"
    spec = props.get(key)
    if not isinstance(spec, dict) or not isinstance(spec.get("enum"), list):
        return []
    labels = {}
    try:
        entries = json.loads(schema.get("description", "[]"))
        if isinstance(entries, list):
            for row in entries:
                if (
                    isinstance(row, list)
                    and len(row) >= 2
                    and isinstance(row[0], str)
                    and isinstance(row[1], str)
                ):
                    labels[row[0]] = row[1]
    except (TypeError, ValueError, RecursionError):
        pass
    result = []
    for code in spec["enum"]:
        if not isinstance(code, str):
            continue
        label = labels.get(code, code)
        if not re.fullmatch(r"[\w .\-·（）()、ぁ-ヿ]{1,64}", label):
            continue
        args = {key: code}
        if "mode" in props:
            args["mode"] = "once"
        try:
            validate(schema, args)
        except ValueError:
            continue
        noun = "表情" if prefix == "face" else "动作"
        result.append(Gesture(option, args, f"{noun}「{label}」", activity))
    return result


@dataclass
class Cue:
    id: str
    operation: str
    output: Output
    started: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: bool = False
    terminal: bool = False


class CueBook:
    def __init__(self, media: Media) -> None:
        self.media = media
        self.resource: Resource | None = None
        self.choices: dict[str, Gesture] = {}
        self.pending: dict[str, Cue] = {}

    async def prepare(self, resources: list[Resource]) -> None:
        if not resources:
            return
        ep = self.media.target.endpoint
        if not ep or len(resources) != 1:
            raise ProtocolError("invalid_resource")
        resource = resources[0]
        if (resource.resource, resource.revision) != (
            ep.catalog.get("resource"),
            ep.catalog.get("revision"),
        ):
            await self.media.send("error", scope="cue", code="stale_binding", retryable=False)
            return
        self.resource = resource
        async with session_scope() as db:
            settings = self.media.state.settings
            for option in await dialogue.options(db, settings, self.media.call.window_id):
                if option.endpoint != ep.id or option.snapshot[2] != resource.revision:
                    continue
                rule = await db.get(UniversalRule, option.rule)
                if not rule or rule.version != option.snapshot[3]:
                    continue
                for item in gestures(option, rule.policy == "allow_activity"):
                    self.choices[f"g{len(self.choices) + 1}"] = item

    def labels(self, *, activity: bool = False) -> dict[str, str]:
        return {code: g.label for code, g in self.choices.items() if not activity or g.activity}

    async def _claim(self, output: Output, action: Gesture, anchor: dict[str, Any]) -> Cue:
        media = self.media
        settings = media.state.settings
        opt = action.option
        assert self.resource
        cue_id = f"a{output.id}"
        async with session_scope() as db:
            ep = await devices.endpoint(db, settings.actor_id, opt.endpoint)
            call = await db.get(VoiceCall, media.call.id, populate_existing=True)
            if not call or call.endpoint != ep.id or call.status != "connected":
                raise devices.Rejected
            await revalidate(db, media.ws, call)
            part = await db.get(CallOutput, (call.id, output.id))
            rule = await db.get(UniversalRule, opt.rule)
            if (
                not part
                or part.state != "open"
                or part.turn_id != output.turn_id
                or part.attempt != output.attempt
                or not output.active
                or not rule
                or rule.policy not in ("allow", "allow_activity")
                or (output.kind == "initiative" and rule.policy != "allow_activity")
            ):
                raise devices.Rejected
            op = await devices.enqueue(
                db,
                settings,
                ep,
                rule,
                action.args,
                tid=output.turn_id or f"call:{call.id}:{output.id}",
                attempt=output.attempt or 0,
                choice=f"call.{call.id}.{output.id}",
                snapshot=opt.snapshot,
                gate=opt.gate,
            )
            if op.state != "queued" or op.context["kind"] != "action":
                raise devices.Rejected
            op.context = {
                **op.context,
                "voice_call": call.id,
                "cue_id": cue_id,
                "call_anchor": anchor,
                "attachment": self.resource.attachment,
            }
            await devices.current(db, settings, ep, op)
            op.state = "sent"
            op.sealed = ""
            return Cue(cue_id, op.id, output)

    async def issue(self, output: Output, alias: str, start: int, *, silent: bool) -> None:
        media = self.media
        resource = self.resource
        action = self.choices.get(alias)
        if not resource or not action or not output.active or output is not media.current:
            return
        opportunity = None
        anchor: dict[str, Any]
        if output.kind == "listener" and output.listen_id:
            anchor = {"listen_id": output.listen_id}
        elif silent:
            opportunity = f"p{output.id}"
            anchor = {"opportunity_id": opportunity}
        else:
            # A cue can start at the speech onset only. Late arrival isn't a new instruction.
            anchor = {
                "output_id": output.id,
                "at_sample": start,
                "until_sample": start + DOWN_HZ // 4,
            }
        try:
            cue = await self._claim(output, action, anchor)
        except (devices.Rejected, ValueError):
            await media.send("error", scope="cue", code="stale_binding", retryable=False)
            return
        self.pending[cue.id] = cue
        if not output.active or output is not media.current:
            await self.cancel(cue)
            return
        if opportunity:
            await media.send("opportunity.open", opportunity_id=opportunity)
        try:
            await media.send(
                "cue",
                cue_id=cue.id,
                operation_id=cue.operation,
                resource=resource.resource,
                revision=resource.revision,
                attachment=resource.attachment,
                capability=action.option.cap["id"],
                args=action.args,
                anchor=anchor,
            )
            if silent:
                async with asyncio.timeout(2):
                    await cue.started.wait()
        except TimeoutError:
            await self.cancel(cue)
        finally:
            if opportunity:
                await media.send("opportunity.end", opportunity_id=opportunity)

    async def receive(self, event: CueReceipt) -> None:
        media = self.media
        cue = self.pending.get(event.cue_id)
        resource = self.resource
        if not cue or cue.terminal or cue.operation != event.operation_id or not resource:
            return
        async with session_scope() as db:
            ep = await devices.endpoint(db, media.call.actor_id, media.call.endpoint)
            op = await db.get(UniversalCall, cue.operation)
            if (
                not op
                or op.context.get("voice_call") != media.call.id
                or op.generation != ep.generation
                or op.context.get("cue_id") != cue.id
                or op.context.get("attachment") != resource.attachment
                or op.state == event.state
                or op.state == "started"
                and event.state == "accepted"
                or (cue.cancelled or op.state == "unknown")
                and event.state in ("accepted", "started")
            ):
                return
            # Acknowledging a schedule or starting playback cannot confirm
            # completion. Only the corresponding native witness can do that.
            capability = op.context["name"].split(".", 1)[0]
            if event.state == "started" and (
                capability != "motion" or event.evidence != "playback_started"
            ):
                return
            if event.state == "completed" and event.evidence != {
                "motion": "playback_completed",
                "face": "expression_applied",
            }.get(capability):
                return
            result = await devices.receipt(
                db,
                media.state.settings,
                ep,
                Receipt(
                    type="receipt",
                    operation_id=op.id,
                    generation=ep.generation,
                    sequence=op.sequence + 1,
                    state="cancelled" if event.state == "expired" else event.state,
                    evidence={"code": event.evidence, "cue_id": cue.id},
                ),
                voice_call=media.call.id,
            )
            if not result["applied"]:
                return
            if event.state == "expired":
                op.state = "expired"
        if event.state != "accepted":
            cue.started.set()
        if event.state not in ("accepted", "started", "unknown"):
            cue.terminal = True
            self.pending.pop(cue.id, None)

    async def cancel(self, cue: Cue) -> None:
        if cue.terminal or cue.cancelled:
            return
        cue.cancelled = True
        cue.started.set()
        await self.media.send("cue.cancel", cue_id=cue.id, operation_id=cue.operation)
        async with session_scope() as db:
            ep = await devices.endpoint(db, self.media.call.actor_id, self.media.call.endpoint)
            op = await db.get(UniversalCall, cue.operation)
            if op and op.state in devices.SENT:
                devices.stop(op, ep)

    async def stop(self, output: Output | None = None) -> None:
        for cue in list(self.pending.values()):
            if output is None or cue.output is output:
                await self.cancel(cue)

    async def end_listen(self, listen_id: str) -> None:
        for cue in list(self.pending.values()):
            if cue.output.kind == "listener" and cue.output.listen_id == listen_id:
                await self.cancel(cue)

    async def watch(self) -> None:
        if not self.pending:
            return
        media = self.media
        async with session_scope() as db:
            stale = []
            for cue in list(self.pending.values()):
                op = await db.get(UniversalCall, cue.operation)
                if not op or op.expires <= utcnow():
                    stale.append(cue)
                    self.pending.pop(cue.id, None)
                    continue
                if cue.cancelled:
                    continue
                try:
                    ep = await devices.endpoint(
                        db, media.call.actor_id, media.call.endpoint, lock=False
                    )
                    await devices.current(db, media.state.settings, ep, op)
                except devices.Rejected:
                    stale.append(cue)
        for cue in stale:
            await self.cancel(cue)
