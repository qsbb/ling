"""Single connection driver. Durable writes finish before the caller sends any frame."""

from __future__ import annotations

import asyncio
import io
import json
from dataclasses import dataclass
from datetime import datetime
from time import monotonic

from PIL import Image
from pydantic import RootModel
from sqlalchemy import case, select

from ling.contracts import computer_use as c
from ling.domains.agenda.timeline import resolve_plan_timezone, resolve_zone
from ling.domains.desktop import computer_artifacts
from ling.domains.desktop import computer_use as cu
from ling.domains.desktop import execution as ex
from ling.domains.desktop.service import lock_device
from ling.infra.db import session_scope
from ling.infra.models import utcnow
from ling.infra.security import new_id
from ling.kernel import computer_context, computer_frames, computer_readings
from ling.kernel import computer_use as controller


class ApprovedAction(RootModel[c.Action]):
    """Only an input action can be replayed after the owner's confirmation."""


def image(frame: c.Frame, wire: bytes) -> bytes:
    """Frame IDs fence late images. Re-encode just pixels, dropping ancillary data."""
    ref, sep, data = wire.partition(b"\n")
    ex.require(sep and ref == frame.frame_id.encode() and len(data) == frame.byte_length)
    try:
        with Image.open(io.BytesIO(data), formats=("PNG",)) as source:
            ex.require(
                source.size == (frame.width, frame.height)
                and not getattr(source, "is_animated", False)
            )
            out = io.BytesIO()
            clean = source.convert("RGB")
            clean.info.clear()
            clean.save(out, format="PNG")
            ex.require(out.tell() <= c.MAX_BYTES)
            return out.getvalue()
    except (Image.DecompressionBombError, OSError, SyntaxError) as exc:
        raise ex.Stale from exc


@dataclass
class Link:
    settings: object
    router: object
    box: cu.SecretBox
    actor: str
    epoch: int
    max_bytes: int
    watch: c.Watch | None = None
    renew_after: float = 0
    inspecting: tuple[c.Observation, c.Click | c.Drag | c.Scroll] | None = None
    stage: str = ""
    last_seq: int = 0
    received_at: datetime | None = None
    crop: c.Crop | None = None
    visual: bool = False
    from_picture: bool = False
    viewport: str | None = None
    wait_scene: str = ""
    last_waited: str = ""
    wait_run: tuple[str, int] | None = None
    previous: computer_context.Previous | None = None
    inbox: computer_frames.Inbox | None = None

    async def device(self, db):
        device = await lock_device(db, self.actor)
        ex.require(device and device.computer_epoch == self.epoch and cu.online(device, utcnow()))
        return device

    async def active(self, db, device, watch: c.Watch):
        run = await db.get(cu.Run, watch.run_id)
        if (
            not run
            or run.actor_id != self.actor
            or run.state != "running"
            or run.epoch != self.epoch
            or run.revision != watch.run_revision
        ):
            return None
        checked = await controller.valid(db, self.settings, device, run)
        if checked:
            return run, *checked
        return None

    def release(self, settled_op: str | None = None) -> c.Unwatch | None:
        watch, self.watch = self.watch, None
        if self.previous and self.previous.op_id != settled_op:
            self.previous = None
        self.inspecting = None
        self.stage = ""
        if watch:
            if self.inbox:
                self.inbox.release(watch.watch_id)
            return c.Unwatch(
                type="unwatch",
                wait_change=bool(self.wait_scene),
                settled_op=settled_op,
                epoch=self.epoch,
                run_id=watch.run_id,
                run_revision=watch.run_revision,
            )
        return None

    async def released(self, db, device, watch_id: str) -> None:
        link = device.computer_link or {}
        live = link.get("observing", {})
        ex.require(
            not self.watch
            and self.inbox
            and watch_id == self.inbox.released
            and live
            and watch_id == live["watch_id"]
        )
        if live["interrupted"]:
            run = await db.get(cu.Run, live["run_id"])
            if run and run.actor_id == self.actor and run.evidence.get("release_watch") == watch_id:
                # This is a device acknowledgement, not a new decision or input receipt.
                run.evidence = {k: v for k, v in run.evidence.items() if k != "release_watch"}
        device.computer_link = {k: v for k, v in link.items() if k != "observing"}

    async def pulse(self, msg: c.Pulse):
        ex.require(msg.epoch == self.epoch)
        async with session_scope() as db:
            device = await self.device(db)
            if msg.released_watch:
                await self.released(db, device, msg.released_watch)
            query = await ex.pulse(db, device, msg)
            if query:
                return query
            if self.watch:
                context = await self.active(db, device, self.watch)
                if not context:
                    return self.release()
                if (
                    self.watch.goal_rev
                    and self.stage != "issued"
                    and (self.stage != "watch" or (self.inbox and self.inbox.data))
                    and monotonic() >= self.renew_after
                ):
                    duration = ex.remaining(context[0], utcnow())
                    if duration < 1:
                        await cu.interrupt(db, device, context[0], "expired")
                        return self.release()
                    self.renew_after = monotonic() + duration / 2000
                    return c.Renew(
                        type="renew",
                        epoch=self.epoch,
                        run_id=self.watch.run_id,
                        run_revision=self.watch.run_revision,
                        watch_id=self.watch.watch_id,
                        goal_rev=self.watch.goal_rev,
                        request_ref=msg.request_ref,
                        remaining_ms=duration,
                    )
                return None
            if (device.computer_link or {}).get("observing"):
                # A heartbeat may have been queued before unwatch reached the companion.
                return None
            if not msg.ready or msg.taken or not msg.idle or device.paused or device.computer_input:
                self.previous = None
                return None
            run = await db.scalar(
                select(cu.Run)
                .where(
                    cu.Run.actor_id == device.actor_id,
                    (cu.Run.state == "queued")
                    | ((cu.Run.state == "waiting") & (cu.Run.reason == "input_busy"))
                    | ((cu.Run.state == "running") & (cu.Run.epoch == self.epoch)),
                )
                .order_by(
                    # Let a multi-step gesture finish. Passive observations make room for new
                    # work, then rotate by run ID without rewriting progress on every poll.
                    case(
                        ((cu.Run.reason == "scene_wait") & (cu.Run.id > self.last_waited), 2),
                        (cu.Run.reason == "scene_wait", 3),
                        (cu.Run.state == "running", 0),
                        else_=1,
                    ),
                    case((cu.Run.reason == "scene_wait", cu.Run.id), else_=""),
                    cu.Run.created_at,
                )
                .limit(1)
            )
            if run is None:
                self.previous = None
                return None
            if run.state == "waiting" and await ex.input_busy(db, device, utcnow()):
                return None
            checked = await controller.valid(db, self.settings, device, run)
            if not checked:
                self.previous = None
                return None
            grant, _ = checked
            if self.previous and not self.previous.matches(run, grant.policy["action_model"]):
                self.previous = None
            now = utcnow()
            if ex.remaining(run, now) < 1:
                await cu.interrupt(db, device, run, "expired")
                return None
            if run.state != "running":
                cu.transition(run, "running")
                run.epoch = self.epoch
            if run.reason == "scene_wait":
                self.last_waited = run.id
            if self.wait_run != (run.id, run.revision):
                self.from_picture = False
                wait = run.evidence.get("scene_wait", {}) if run.reason == "scene_wait" else {}
                self.wait_scene, self.crop = wait.get("stamp", ""), None
                self.viewport = (run.decision or {}).get("viewport")
                self.visual = bool(self.viewport or wait.get("pixels"))
                self.wait_run = (run.id, run.revision)
            # Start with controls. Images cross the wire only after a request to look.
            pixels = self.visual and controller.can_view(grant, run)
            watch = c.Watch.model_validate(
                dict(
                    type="watch",
                    epoch=self.epoch,
                    request_ref=msg.request_ref,
                    watch_id=new_id("watch"),
                    scope_ref=grant.scope_ref,
                    goal_rev=run.evidence.get("goal_rev", 1)
                    if (device.computer_link or {}).get("version") == "computer.v2"
                    else None,
                    run_id=run.id,
                    run_revision=run.revision,
                    grant_revision=grant.revision,
                    mode=grant.policy["mode"],
                    pixels=pixels,
                    crop=self.crop if pixels else None,
                    viewport=self.viewport if pixels else None,
                    compare_previous=True
                    if (
                        run.reason == "scene_wait"
                        and self.wait_scene
                        and (device.computer_link or {}).get("version") == "computer.v2"
                    )
                    else None,
                    local_frame=True
                    if (
                        pixels
                        and self.viewport
                        and (run.decision or {}).get("approved")
                        and (device.computer_link or {}).get("version") == "computer.v2"
                    )
                    else None,
                    remaining_ms=ex.remaining(run, now),
                    check=run.check,
                    keep_version=computer_artifacts.retain(self.box, run),
                    value=cu.unseal(self.box, run).get("value") if run.check == "value" else None,
                )
            )
            if self.inbox:
                device.computer_link = {
                    **(device.computer_link or {}),
                    "observing": {
                        "run_id": run.id,
                        "watch_id": watch.watch_id,
                        "interrupted": False,
                    },
                }
            self.watch, self.stage = watch, "watch"
            # A fresh device pulse is required half-way through each lease.
            self.renew_after = monotonic() + watch.remaining_ms / 2000
            return watch

    async def block(self, data: bytes):
        if self.inbox is None:
            raise ex.Stale
        reply = self.inbox.add(self.watch if self.stage == "watch" else None, data)
        if reply and self.watch:
            # Do not request a commit after a stop, authorization change or takeover.
            async with session_scope() as db:
                device = await self.device(db)
                if not await self.active(db, device, self.watch):
                    return self.release()
        return reply

    async def on_observation(self, obs: c.Observation, pixels: bytes | None):
        watch = self.watch
        if not watch or self.stage != "watch" or obs.watch_id != watch.watch_id:
            return None
        ex.require(
            obs.capture_seq > self.last_seq
            and bool(obs.frame and obs.frame.byte_length) == bool(pixels)
        )
        ex.require(
            not watch.local_frame
            or obs.issue
            or (obs.frame and obs.frame.local and not obs.targets)
        )
        self.last_seq, self.stage = obs.capture_seq, "thinking"
        self.received_at = received_at = utcnow()
        reference = None
        previous, self.previous = self.previous, None
        from_picture, self.from_picture = self.from_picture, False
        if pixels and obs.frame:
            # The control reader remains live while decoding and normalizing the image.
            pixels = await asyncio.to_thread(image, obs.frame, pixels)
        async with session_scope() as db:
            device = await self.device(db)
            context = await self.active(db, device, watch)
            if not context:
                return None
            run, grant, cfg = context
            ex.validate_observation(watch, obs, grant)
            if obs.unchanged:
                ex.require(
                    watch.compare_previous
                    and not obs.issue
                    and not obs.frame
                    and not obs.targets
                    and run.reason == "scene_wait"
                    and self.wait_scene == self.scene_stamp(obs)
                )
                return c.Read(kind="wait")
            if not await ex.observe(db, device, run, grant, self.box, obs):
                return None
            if run.decision and run.decision.get("approved"):
                pending = json.loads(self.box.decrypt(run.decision["pending"]))
                return ApprovedAction.model_validate(pending["action"]).root
            ex.require(not watch.local_frame)
            if run.source == "work" and run.check == "value":
                # The model already chose the draft and a human approved this exact replacement.
                # A field has a single target. It cannot invite a second, free-form operation.
                if not obs.targets or "set_value" not in obs.targets[0].actions:
                    cu.transition(run, "paused", "invalid_target")
                    return None
                return c.Edit(
                    kind="set_value", target_ref=obs.targets[0].target_ref, material="selected"
                )
            if self.wait_scene and self.wait_scene == self.scene_stamp(obs):
                return c.Read(kind="wait")
            if run.reason == "scene_wait":
                run.reason = ""
                run.evidence = {k: v for k, v in run.evidence.items() if k != "scene_wait"}
            material = cu.unseal(self.box, run)
            if not obs.frame and computer_readings.until(grant, run, cfg, utcnow()):
                if run.binding.get("reading_id"):
                    reference = await computer_readings.source(
                        db, self.settings, run, cfg, utcnow()
                    )
                    if reference is None:
                        return None
                zone, _ = await resolve_plan_timezone(db)
                received_at = received_at.astimezone(resolve_zone(zone))

        async def before_io() -> None:
            async with session_scope() as db:
                device = await self.device(db)
                current = await self.active(db, device, watch)
                ex.require(current and current[2].revision == cfg.revision and self.watch == watch)

        return await controller.decide(
            self.router,
            cfg,
            grant,
            run,
            material,
            obs,
            pixels,
            before_io,
            previous,
            from_picture=from_picture,
            reference=reference,
            received_at=received_at,
        )

    def scene_stamp(self, obs: c.Observation) -> str:
        return self.box.computer_label(f"{obs.run_id}:{obs.scene_ref}".encode())

    async def inspected(self, msg: c.Inspected):
        if not self.watch or self.stage != "inspecting" or not self.inspecting:
            return None
        obs, action = self.inspecting
        ex.require(
            (self.epoch, obs.run_id, obs.run_revision, obs.watch_id, obs.obs_id)
            == (msg.epoch, msg.run_id, msg.run_revision, msg.watch_id, msg.obs_id)
        )
        self.inspecting = None
        self.stage = "thinking"
        return await self.chosen(obs, action, dependency=msg.dependency_ref or "")

    async def chosen(
        self,
        obs: c.Observation,
        choice: controller.Decision | None,
        *,
        dependency: str | None = None,
    ):
        if (
            not self.watch
            or obs.watch_id != self.watch.watch_id
            or self.stage != "thinking"
            or self.received_at is None
        ):
            return None
        async with session_scope() as db:
            device = await self.device(db)
            context = await self.active(db, device, self.watch)
            if not context:
                return self.release()
            run, grant, cfg = context
            if isinstance(choice, c.ReviewReport):
                if (
                    cu.wants_sources(run)
                    and grant.policy["scope"]["kind"] != "field"
                    and not obs.frame
                ):
                    cu.decision(
                        self.box,
                        run,
                        "review",
                        target=grant.policy["scope"]["label"],
                        report=choice,
                    )
                else:
                    cu.transition(run, "paused", "model_failed")
                return self.release()
            if isinstance(choice, computer_readings.Selection):
                computer_readings.reflect(
                    db, self.box, run, grant, cfg, obs, choice, received_at=self.received_at
                )
                return self.release()
            if choice is None:
                cu.transition(run, "paused", "model_failed")
                return self.release()
            if isinstance(choice, c.Read):
                if choice.kind == "wait":
                    if obs.unchanged:
                        return self.release()
                    self.wait_scene = self.scene_stamp(obs)
                    self.crop = None
                    self.viewport = obs.frame.frame_id if obs.frame else None
                elif choice.kind == "controls":
                    # One handoff on this connection. Never carry image data or visual text.
                    self.from_picture = True
                    self.wait_scene, self.crop, self.visual, self.viewport = "", None, False, None
                elif choice.kind == "observe":
                    crop = choice.crop
                    if crop and (
                        not obs.frame
                        or crop.x + crop.width > obs.frame.width
                        or crop.y + crop.height > obs.frame.height
                    ):
                        cu.transition(run, "paused", "invalid_target")
                    else:
                        self.crop, self.visual, self.viewport = crop, True, None
                        self.wait_scene = (
                            self.scene_stamp(obs)
                            if obs.frame and not crop and not self.watch.crop
                            else ""
                        )
                else:
                    self.wait_scene = ""
                    ex.finish_choice(db, self.box, run, grant, choice)
                if self.wait_scene and run.state == "running":
                    self.last_waited = run.id
                    run.reason = "scene_wait"
                    run.evidence = {
                        **run.evidence,
                        "scene_wait": {"stamp": self.wait_scene, "pixels": bool(obs.frame)},
                    }
                return self.release()
            self.wait_scene, self.crop, self.viewport = "", None, None
            self.visual = isinstance(choice, c.Click | c.Drag | c.Scroll)
            try:
                if (
                    self.watch.goal_rev
                    and isinstance(choice, c.Click | c.Drag | c.Scroll)
                    and grant.policy["confirm_input"]
                ):
                    ex.validate_action(obs, choice, ex.scope_actions(grant), run.check)
                    if dependency is None:
                        self.stage = "inspecting"
                        self.inspecting = (obs, choice)
                        return c.Inspect(
                            type="inspect",
                            epoch=self.epoch,
                            run_id=obs.run_id,
                            run_revision=obs.run_revision,
                            watch_id=obs.watch_id,
                            obs_id=obs.obs_id,
                            action=choice,
                        )
                    if not dependency:
                        run.decision = None
                        cu.transition(run, "paused", "timeout")
                        return self.release()
                approval = run.decision if (run.decision or {}).get("approved") else None
                message = await ex.prepare(
                    db, device, run, grant, obs, choice, self.box, dependency=dependency
                )
            except ex.Stale:
                run.decision = None
                cu.transition(run, "paused", "invalid_target")
                return self.release()
            if message is None:
                if (
                    isinstance(choice, c.Invoke)
                    and run.decision
                    and run.decision["kind"] == "input"
                    and not obs.frame
                ):
                    run.decision = {
                        **run.decision,
                        "labels": computer_context.label_stamp(
                            self.box, run.decision["id"], obs, review=cu.wants_sources(run)
                        ),
                    }
                return self.release()
            only_target = bool(approval)
            if approval and approval.get("labels"):
                only_target = approval["labels"] != computer_context.label_stamp(
                    self.box, approval["id"], obs, review=cu.wants_sources(run)
                )
            self.previous = computer_context.Previous.prepare(
                message,
                obs,
                grant.policy["action_model"],
                [controller.description(k) for k in controller.options(grant, obs, run)],
                only_target=only_target,
                review=cu.wants_sources(run),
                received_at=self.received_at,
            )
            self.stage = "prepared"
            return message

    async def ready(self, msg: c.Ready):
        if not self.watch or self.stage != "prepared" or msg.run_id != self.watch.run_id:
            return None
        async with session_scope() as db:
            device = await self.device(db)
            context = await self.active(db, device, self.watch)
            if not context:
                return self.release()
            permit = await ex.issue(db, device, context[0], msg)
            if not permit:
                return self.release()
            self.stage = "issued"
            return permit

    async def receipt(self, msg: c.Receipt):
        ex.require(msg.epoch == self.epoch)
        async with session_scope() as db:
            device = await self.device(db)
            step = await db.get(cu.Step, msg.op_id)
            if not step or not ex.identity(step, msg):
                raise ex.Stale
            run = await db.get(cu.Run, step.run_id)
            if not run or run.actor_id != self.actor:
                raise ex.Stale
            if step.phase == "settled":
                if (device.computer_link or {}).get("version") == "computer.v2":
                    ex.require((step.dispatch, step.effect) == (msg.dispatch, msg.effect))
                    return c.Ack(type="ack", epoch=self.epoch, settled_op=msg.op_id)
                return None
            if run.state == "running":
                await controller.valid(db, self.settings, device, run)
            ex.record(db, device, run, step, msg)
            if msg.dispatch != "returned" or run.state != "running":
                self.previous = None
            return self.release(msg.op_id) or c.Ack(
                type="ack", epoch=self.epoch, settled_op=msg.op_id
            )

    async def report(self, msg: c.Report):
        ex.require(msg.epoch == self.epoch)
        async with session_scope() as db:
            device = await self.device(db)
            await ex.report(db, device, msg)
            return c.Ack(type="ack", epoch=self.epoch, settled_op=msg.op_id)

    async def close(self):
        self.previous = None
        if self.inbox:
            self.inbox.clear()
        async with session_scope() as db:
            device = await lock_device(db, self.actor)
            if device and device.computer_epoch == self.epoch:
                await ex.disconnected(db, device)
