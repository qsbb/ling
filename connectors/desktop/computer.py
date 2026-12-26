"""Opt-in, paired desktop session. Hold no input while the model thinks."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Any

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.typing import Subprotocol

from connectors.desktop.computer_frames import Upload
from connectors.desktop.computer_surface import (
    NotCalled,
    Partial,
    Scene,
    Surface,
    Unavailable,
    ref,
)
from connectors.sdk.desktop_input import idle, input_slot
from ling.contracts import computer_use as c
from ling.contracts.model_output import parse_model_json

log = logging.getLogger(__name__)


class Direct(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        return exc


def operation(msg: c.Operation) -> dict:
    return msg.model_dump(include={"op_id", "run_id", "run_revision", "epoch", "seq"})


def receipt(msg: c.Operation, dispatch: str, effect: str = "", proof: str = "") -> c.Receipt:
    return c.Receipt.model_validate(
        {
            **operation(msg),
            "type": "receipt",
            "dispatch": dispatch,
            "effect": effect or dispatch,
            "proof": proof,
        }
    )


class Journal:
    """A crash after reservation is an unknown effect. Never persist window data."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS operations "
                "(op TEXT PRIMARY KEY, pairing INTEGER NOT NULL, receipt TEXT NOT NULL)"
            )

    def read(self, pair: int, op: str) -> c.Receipt | None:
        with contextlib.closing(sqlite3.connect(self.path)) as conn:
            row = conn.execute(
                "SELECT receipt FROM operations WHERE op=? AND pairing=?", (op, pair)
            ).fetchone()
            return c.Receipt.model_validate_json(row[0]) if row else None

    def reserve(self, pair: int, msg: c.Permit) -> bool:
        with contextlib.closing(sqlite3.connect(self.path)) as conn, conn:
            return (
                conn.execute(
                    "INSERT OR IGNORE INTO operations VALUES (?,?,?)",
                    (msg.op_id, pair, receipt(msg, "unknown").model_dump_json()),
                ).rowcount
                == 1
            )

    def settle(self, pair: int, result: c.Receipt) -> None:
        with contextlib.closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(
                "UPDATE operations SET receipt=? WHERE op=? AND pairing=?",
                (result.model_dump_json(), result.op_id, pair),
            )

    def forget(self, pair: int, op: str) -> None:
        with contextlib.closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("DELETE FROM operations WHERE op=? AND pairing=?", (op, pair))


class Computer:
    """Synchronous surface operations run on one COM thread, never in the socket loop."""

    def __init__(self, surface: Surface, journal: Journal, welcome: c.Welcome):
        self.surface = surface
        self.journal = journal
        self.epoch = welcome.epoch
        self.pair = welcome.pairing_rev
        self.v2 = welcome.version == "computer.v2"
        self.requests: dict[str, float] = {}
        self.watch: c.Watch | None = None
        self.obs: c.Observation | None = None
        self.scene: Scene | None = None
        self.prepared: c.Prepare | None = None
        self.ready_id = ""
        self.ready_at = 0.0
        self.deadline = 0.0
        self.seq = 0
        self.stop = Event()
        self.region: tuple | None = None
        self.last_seen: tuple | None = None
        self.last_wait_stamp: str | None = None

    def pulse(self, *, busy: bool = False) -> c.Pulse:
        # The peer must echo a live request to begin a capture. Each is consumed once.
        now = monotonic()
        self.requests = {k: v for k, v in self.requests.items() if now - v < 10}
        key = ref()
        self.requests[key] = now
        return c.Pulse(
            type="pulse",
            epoch=self.epoch,
            request_ref=key,
            ready=self.surface.available(),
            taken=self.surface.taken(),
            idle=not busy and idle(),
        )

    def unwatch(self) -> None:
        self.stop.set()
        self.surface.monitor(None)
        self.watch = self.scene = self.obs = self.prepared = None
        self.ready_id = ""

    def _watching(self, deadline: float = float("inf")) -> bool:
        """Cheap checks between provider calls, including while the socket loop stops a watch."""
        return not self.stop.is_set() and monotonic() < min(deadline, self.deadline)

    def valid(self, deadline: float) -> bool:
        return (
            not self.stop.is_set()
            and self.surface.available()
            and not self.surface.taken()
            and self._watching(deadline)
        )

    def capture(self, watch: c.Watch) -> tuple[c.Observation, bytes | None]:
        scope = self.surface.scope
        start = self.requests.pop(watch.request_ref, None)
        if (
            self.watch
            or watch.epoch != self.epoch
            or start is None
            or watch.scope_ref != scope.scope_ref
            or (watch.pixels and not scope.pixels)
            or (watch.mode == "field" and scope.kind != "field")
            or (watch.mode == "operate" and scope.kind == "field")
            or (watch.check == "value" and (watch.mode != "field" or watch.value is None))
            or (watch.check != "value" and watch.value is not None)
            or (watch.check == "copy" and (not scope.verify_copy or watch.mode != "operate"))
            or (watch.goal_rev is not None) != self.v2
            or (watch.keep_version and (not scope.project or watch.check != "artifact"))
            or (watch.compare_previous and (not self.v2 or watch.local_frame))
            or (watch.local_frame and not (self.v2 and watch.pixels and watch.viewport))
            or (
                watch.check == "artifact"
                and (not self.v2 or not scope.artifact or watch.mode != "operate")
            )
        ):
            raise ValueError("scope mismatch")
        deadline = start + watch.remaining_ms / 1000
        self.deadline = deadline
        self.seq += 1
        self.watch = watch
        self.surface.monitor(self._watching)
        try:
            if not self.valid(deadline):
                raise Unavailable("timeout")
            scene = self.surface.capture(watch)
            if not self.valid(deadline):
                raise Unavailable("timeout")
            if scene.image and not watch.pixels:
                raise Unavailable("private")
            if watch.mode == "read":
                scene.targets = [t.model_copy(update={"actions": []}) for t in scene.targets]
            region = None
            if watch.crop or watch.viewport:
                if not self.region or self.region[:2] != (watch.run_id, scene.document):
                    raise Unavailable("target_changed")
                _, _, revision, frame_id, projection = self.region
                if not scene.image or scene.image.size != (projection.width, projection.height):
                    raise Unavailable("target_changed")
                if watch.crop and not watch.viewport and revision == watch.run_revision:
                    region = projection.crop(watch.crop)
                elif watch.viewport == frame_id and not watch.crop:
                    region = projection.region
                    if watch.local_frame:
                        if (projection.left, projection.top) != scene.origin:
                            raise Unavailable("target_changed")
                        scene.projection = projection
                else:
                    raise Unavailable("target_changed")
            context = (watch.run_id, watch.run_revision, watch.goal_rev, watch.grant_revision)
            stamp = scene.wait_stamp(region) if watch.compare_previous and watch.pixels else None
            repeated = None
            if (
                stamp
                and self.last_wait_stamp == stamp
                and self.last_seen
                and self.last_seen[:-1] == context
            ):
                repeated = self.last_seen[-1]
            self.obs, binary = scene.message(watch, self.seq, region, repeated=repeated)
            if not self.valid(deadline):
                raise Unavailable("timeout")
            self.last_wait_stamp = stamp
            seen = (*context, self.obs.scene_ref)
            if watch.compare_previous and self.last_seen == seen:
                self.obs = self.obs.model_copy(
                    update={"unchanged": True, "targets": [], "frame": None}
                )
                self.scene = None
                return self.obs, None
            self.last_seen = seen
            self.scene = scene
            self.region = (
                (
                    watch.run_id,
                    scene.document,
                    watch.run_revision,
                    self.obs.frame.frame_id,
                    scene.projection,
                )
                if scene.projection and self.obs.frame
                else None
            )
            return self.obs, binary
        except (Unavailable, OSError, ValueError) as exc:
            self.last_wait_stamp = None
            self.scene = self.obs = None
            return c.Observation.model_validate(
                dict(
                    type="observation",
                    epoch=self.epoch,
                    run_id=watch.run_id,
                    run_revision=watch.run_revision,
                    watch_id=watch.watch_id,
                    scope_ref=scope.scope_ref,
                    capture_seq=self.seq,
                    obs_id=ref(),
                    scene_ref=ref(),
                    targets=[],
                    issue=exc.reason if isinstance(exc, Unavailable) else "unavailable",
                )
            ), None

    def renew(self, msg: c.Renew) -> bool:
        watch = self.watch
        if (
            not self.v2
            or not watch
            or (self.epoch, watch.run_id, watch.run_revision, watch.watch_id, watch.goal_rev)
            != (msg.epoch, msg.run_id, msg.run_revision, msg.watch_id, msg.goal_rev)
            or not self.valid(float("inf"))
        ):
            return False
        start = self.requests.pop(msg.request_ref, None)
        if start is None or start + msg.remaining_ms / 1000 <= monotonic():
            return False
        self.deadline = start + msg.remaining_ms / 1000
        return True

    def inspect(self, msg: c.Inspect) -> c.Inspected:
        watch, obs, scene = self.watch, self.obs, self.scene
        if (
            not self.v2
            or not watch
            or not watch.pixels
            or not obs
            or not scene
            or self.prepared
            or msg.action.kind not in self.surface.scope.actions
            or (self.epoch, watch.run_id, watch.run_revision, watch.watch_id, obs.obs_id)
            != (msg.epoch, msg.run_id, msg.run_revision, msg.watch_id, msg.obs_id)
        ):
            raise ValueError("unexpected inspection")
        result = scene.dependency(msg.action) if self.valid(float("inf")) else None
        return c.Inspected(
            type="inspected",
            epoch=self.epoch,
            run_id=watch.run_id,
            run_revision=watch.run_revision,
            watch_id=watch.watch_id,
            obs_id=obs.obs_id,
            dependency_ref=result,
        )

    def check(self, msg: c.Prepare) -> None:
        watch, obs, scene = self.watch, self.obs, self.scene
        if (
            not watch
            or not obs
            or not scene
            or watch.mode == "read"
            or (msg.epoch, msg.run_id, msg.run_revision, msg.watch_id, msg.obs_id)
            != (self.epoch, watch.run_id, watch.run_revision, watch.watch_id, obs.obs_id)
        ):
            raise NotCalled
        action = msg.action
        if action.kind not in self.surface.scope.actions:
            raise NotCalled
        if isinstance(action, c.Click | c.Drag | c.Scroll):
            if not watch.pixels or not scene.projection:
                raise NotCalled
            scene.points(action)
        elif action.kind not in scene.target(action.target_ref).actions:
            raise NotCalled
        if isinstance(action, c.Edit) and (
            (watch.check == "value") != bool(action.material)
            or (action.material and action.kind != "set_value")
        ):
            raise NotCalled

    def prepare(self, msg: c.Prepare) -> c.Ready:
        ready = c.Ready(type="ready", **operation(msg), ready_id=ref())
        if self.prepared:
            raise ValueError("duplicate preparation")
        try:
            self.check(msg)
            if monotonic() >= self.deadline:
                ready.problem = "unavailable"
            elif not self.valid(float("inf")):
                ready.problem = "taken"
            elif not idle():
                ready.problem = "busy"
            elif (
                not self.scene
                or not self.watch
                or not self.scene.accepts_input(self.watch)
                or not self.scene.unchanged(self.surface.capture(self.watch), msg.action)
            ):
                ready.problem = "stale"
        except NotCalled:
            ready.problem = "stale"
        except Unavailable as exc:
            ready.problem = "composing" if exc.reason == "composing" else "unavailable"
        except (OSError, ValueError):
            ready.problem = "unavailable"
        if not ready.problem and not self.valid(float("inf")):
            ready.problem = "unavailable"
        if not ready.problem:
            self.ready_id = ready.ready_id
            self.prepared = msg
            self.ready_at = monotonic()
        return ready

    def perform(self, msg: c.Permit) -> c.Receipt:
        prepared, watch, scene = self.prepared, self.watch, self.scene
        if msg.epoch != self.epoch:
            raise ValueError("wrong connection")
        prior = self.journal.read(self.pair, msg.op_id)
        if prior:
            if operation(prior) != operation(msg):
                raise ValueError("wrong operation")
            return prior
        if (
            not prepared
            or not watch
            or not scene
            or msg.ready_id != self.ready_id
            or operation(prepared) != operation(msg)
        ):
            return receipt(msg, "not_called")
        deadline = self.ready_at + msg.remaining_ms / 1000
        self.prepared = None

        def allowed() -> bool:
            return self.valid(deadline)

        with input_slot() as free:
            if not free or not allowed():
                return receipt(msg, "not_called")
            self.check(prepared)
            if not self.journal.reserve(self.pair, msg):
                return self.journal.read(self.pair, msg.op_id) or receipt(msg, "unknown")
            entered_driver = False
            try:
                fresh = self.surface.capture(watch)
                if (
                    not allowed()
                    or not fresh.accepts_input(watch)
                    or not scene.unchanged(fresh, prepared.action)
                ):
                    raise NotCalled
                fresh.projection = scene.projection
                entered_driver = True
                effect, proof = self.surface.execute(fresh, prepared.action, watch, allowed)
                result = receipt(msg, "returned", effect, proof)
            except NotCalled:
                result = receipt(msg, "not_called")
            except Partial:
                result = receipt(msg, "partial")
            except Exception:
                # A native timeout or broken readback can occur after the app changed.
                result = receipt(msg, "unknown" if entered_driver else "not_called")
            self.journal.settle(self.pair, result)
            return result

    def status(self, msg: c.Query) -> c.Report:
        old = self.journal.read(self.pair, msg.op_id)
        if old and operation(old) != {**operation(msg), "epoch": msg.original_epoch}:
            old = None
        return c.Report(**msg.model_dump(), receipt=old)


def decode(raw):
    if not isinstance(raw, str) or len(raw.encode()) > c.MAX_TEXT_FRAME:
        raise ValueError("invalid frame")
    data = parse_model_json(raw)
    if not isinstance(data, dict):
        raise ValueError("invalid object")
    return data


async def session(ws, surface: Surface, journal: Journal, executor: ThreadPoolExecutor) -> None:
    async def send(msg):
        await ws.send(msg.model_dump_json(exclude_none=True))

    protocol = getattr(ws, "subprotocol", None)
    frames = protocol == c.V2_FRAMES
    v2 = frames or protocol == c.V2_PROTOCOL
    if not frames and surface.scope.guarded_copy:
        raise ValueError("服务尚未支持带原件保护的副本引导")
    if not v2 and surface.scope.artifact:
        raise ValueError("服务尚未提供成果核对，无法共享该范围")
    await send(
        c.Hello(
            type="hello",
            version="computer.v2" if v2 else "computer.v1",
            scope=surface.scope,
            arbitration="desktop.v1",
            wake=True,
        )
    )
    welcome = c.Welcome.model_validate(decode(await asyncio.wait_for(ws.recv(), 10)))
    if (welcome.version == "computer.v2") != v2:
        raise ValueError("电脑操作协议不匹配")
    computer = Computer(surface, journal, welcome)
    loop = asyncio.get_running_loop()
    reader = asyncio.create_task(ws.recv())
    job: asyncio.Future[Any] | None = None
    upload: Upload | None = None
    publishing: asyncio.Task | None = None
    heartbeat: asyncio.Task | None = None
    released_watch: str | None = None
    timed_out: tuple[str, str] | None = None

    async def publish(obs: c.Observation):
        # A whole text message may have reached the peer while send() is still draining.
        # Keep handling its reply and sampling takeover even during that drain.
        if not computer.stop.is_set() and not surface.taken():
            await send(obs)

    release = False
    next_heartbeat = 0.0
    watching: c.Watch | None = None
    last_taken = False
    log.info("本机共享「%s」已连接。按 F8 接管，F9 交还，Ctrl+C 退出", surface.scope.label)
    try:
        while True:
            # Sample the two handover keys locally even while a UIA call blocks.
            # Send state transitions immediately without polling the server at this rate.
            taken = surface.taken()
            if taken:
                computer.stop.set()
            if not heartbeat and (taken != last_taken or loop.time() >= next_heartbeat):
                # A stopped capture can still own the only UIA thread. Don't let
                # a wake for a different run start a second watch while it drains.
                pulse = computer.pulse(busy=job is not None or publishing is not None)
                last_taken = pulse.taken
                if pulse.taken or not pulse.ready:
                    computer.stop.set()
                if released_watch and not job and not publishing and not release:
                    pulse.released_watch, released_watch = released_watch, None
                if frames:
                    # Even a heartbeat can stall behind the picture on a congested socket.
                    # Bound the queue to one and resample local control on each tick.
                    heartbeat = asyncio.create_task(send(pulse))
                else:
                    await send(pulse)
                next_heartbeat = loop.time() + (0.5 if watching else 2)
            done, _ = await asyncio.wait(
                [task for task in (reader, job, publishing, heartbeat) if task is not None],
                timeout=0.05 if heartbeat else min(0.05, max(0, next_heartbeat - loop.time())),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if heartbeat and heartbeat in done:
                heartbeat.result()
                heartbeat = None
            if publishing and publishing in done:
                publishing.result()
                publishing = None
                if not watching:
                    next_heartbeat = 0
            if reader in done:
                data = decode(reader.result())
                if data.get("epoch") != computer.epoch:
                    raise ValueError("obsolete connection")
                reader = asyncio.create_task(ws.recv())
                kind = data.get("type")
                if kind == "wake":
                    c.Wake.model_validate(data)
                    next_heartbeat = 0
                elif kind == "unwatch":
                    stop = c.Unwatch.model_validate(data)
                    if watching and (watching.run_id, watching.run_revision) == (
                        stop.run_id,
                        stop.run_revision,
                    ):
                        computer.stop.set()
                        if upload:
                            upload.ready.set()
                        if frames:
                            released_watch = watching.watch_id
                        watching = None
                        if stop.settled_op:
                            journal.forget(computer.pair, stop.settled_op)
                        release = True
                        if not job:
                            computer.unwatch()
                            release = False
                            next_heartbeat = loop.time() + 0.5 if stop.wait_change else 0
                elif kind == "frame_ready" and frames:
                    ack = c.FrameReady.model_validate(data)
                    if (ack.watch_id, ack.frame_id) == timed_out:
                        timed_out = None
                    elif not computer.stop.is_set():
                        if not upload:
                            raise ValueError("unexpected image receipt")
                        upload.confirm(ack)
                elif kind == "renew":
                    if not v2:
                        raise ValueError("unexpected renewal")
                    computer.renew(c.Renew.model_validate(data))
                elif kind == "ack":
                    journal.forget(computer.pair, c.Ack.model_validate(data).settled_op)
                elif kind == "status":
                    await send(computer.status(c.Query.model_validate(data)))
                elif job:
                    raise ValueError("concurrent commands")
                elif kind == "watch":
                    if watching or publishing:
                        raise ValueError("concurrent watch")
                    watching = c.Watch.model_validate(data)
                    computer.stop.clear()
                    next_heartbeat = min(next_heartbeat, loop.time() + 0.5)
                    log.info("正在使用「%s」", surface.scope.label)
                    job = loop.run_in_executor(executor, computer.capture, watching)
                elif kind == "inspect":
                    job = loop.run_in_executor(
                        executor, computer.inspect, c.Inspect.model_validate(data)
                    )
                elif kind == "prepare":
                    job = loop.run_in_executor(
                        executor, computer.prepare, c.Prepare.model_validate(data)
                    )
                elif kind == "permit":
                    job = loop.run_in_executor(
                        executor, computer.perform, c.Permit.model_validate(data)
                    )
                else:
                    raise ValueError("unknown command")
            if job and job in done:
                result = job.result()
                job = None
                if upload:
                    if result is not None and not result.issue and not computer.valid(float("inf")):
                        result = upload.expired(computer)
                    if upload.sent and not upload.ready.is_set() and upload.obs.frame:
                        timed_out = upload.obs.watch_id, upload.obs.frame.frame_id
                    upload = None
                    if release or result is None or computer.stop.is_set() or surface.taken():
                        next_heartbeat = 0
                    else:
                        publishing = asyncio.create_task(publish(result))
                elif isinstance(result, c.Receipt):
                    await send(result)
                elif not release and isinstance(result, tuple):
                    obs, image = result
                    if computer.stop.is_set() or surface.taken():
                        next_heartbeat = 0
                    elif image and frames:
                        upload = Upload(obs, image)
                        job = asyncio.create_task(upload.send(ws, computer))
                    elif frames:
                        publishing = asyncio.create_task(publish(obs))
                    else:
                        await send(obs)
                        if image:
                            await ws.send(image)
                    obs = image = None
                elif not release:
                    await send(result)
                result = None
                if release:
                    computer.unwatch()
                    release = False
                    next_heartbeat = 0
    finally:
        computer.stop.set()
        pending = [t for t in (reader, heartbeat, publishing) if t is not None]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if job:
            if upload:
                job.cancel()
            await asyncio.gather(job, return_exceptions=True)
        computer.unwatch()


async def run(url: str, token: str, surface: Surface, journal: Journal) -> None:
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="desktop-uia") as executor:
        while True:
            try:
                async with Direct(
                    url,
                    additional_headers={"Authorization": "Bearer " + token},
                    subprotocols=[Subprotocol(c.V2_FRAMES), Subprotocol(c.V2_PROTOCOL)],
                    proxy=None,
                    max_size=c.MAX_TEXT_FRAME,
                    compression=None,
                ) as ws:
                    await session(ws, surface, journal, executor)
            except InvalidStatus as exc:
                if exc.response.status_code < 500:
                    raise ConnectionRefusedError("请核对配对和服务版本") from None
            except (ConnectionClosed, OSError, TimeoutError):
                log.warning("与 Ling 失联，已放弃本次输入。正在重新连接")
            await asyncio.sleep(2)
