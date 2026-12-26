"""Bound frame assembly, expiry, identity and cancellation. No live desktop."""

import asyncio
from types import SimpleNamespace

import pytest
from connectors.desktop.computer_frames import Upload
from connectors.desktop.computer_surface import Scene
from PIL import Image

from ling.contracts import computer_use as c
from ling.kernel.computer_frames import Inbox


@pytest.fixture
def frame(monkeypatch):
    monkeypatch.setattr(c, "FRAME_BLOCK", 32)
    watch = c.Watch(
        type="watch",
        epoch=1,
        run_id="one",
        run_revision=1,
        scope_ref="s",
        request_ref="request",
        watch_id="watch",
        grant_revision=1,
        mode="read",
        remaining_ms=10000,
        check="explore",
        pixels=True,
        goal_rev=1,
    )
    picture = Scene("doc", [], image=Image.new("RGB", (64, 32), "white"))
    obs, raw = picture.message(watch, 1)
    task = Upload(obs, raw)
    assert len(list(task.blocks())) >= 3
    return watch, obs, raw, task, Inbox(c.MAX_BYTES)


def test_only_a_complete_matching_frame_can_be_used_once(frame):
    watch, obs, raw, task, buffer = frame
    *parts, last = task.blocks()
    for block in parts:
        assert buffer.add(watch, block) is None
    with pytest.raises(ValueError):
        buffer.consume(obs)
    ready = buffer.add(watch, last)
    assert ready.frame_id == obs.frame.frame_id and ready.epoch == watch.epoch
    with pytest.raises(ValueError):
        task.confirm(ready)
    bad = obs.model_copy(update={"frame": obs.frame.model_copy(update={"frame_id": "wrong"})})
    with pytest.raises(ValueError):
        buffer.consume(bad)
    assert buffer.consume(obs) == raw
    assert not buffer.data
    with pytest.raises(ValueError):
        buffer.consume(obs)


@pytest.mark.parametrize(
    "fault",
    [
        "gap",
        "replay",
        "offset",
        "extra",
        "short",
        "oversize",
        "swapped",
        "watch",
        "off",
        "local",
        "empty",
        "missing",
    ],
)
def test_invalid_or_out_of_sequence_bytes_never_append(frame, fault):
    watch, obs, raw, task, buffer = frame
    a, b, c1, *_ = task.blocks()
    buffer.add(watch, a)
    before = bytes(buffer.data)
    data = b
    if fault == "gap":
        data = c1
    elif fault == "replay":
        data = a
    elif fault == "offset":
        data = b[:-36] + b"\0" * 4 + b[-32:]
    elif fault == "extra":
        data += b"x"
    elif fault == "short":
        data = b[:-1]
    elif fault == "oversize":
        buffer.maximum = obs.frame.byte_length - 1
    elif fault == "swapped":
        data = b.replace(obs.frame.frame_id.encode(), b"late", 1)
    elif fault == "watch":
        watch = watch.model_copy(update={"watch_id": "new"})
    elif fault == "off":
        watch = watch.model_copy(update={"pixels": False})
    elif fault == "local":
        watch = watch.model_copy(update={"local_frame": True})
    elif fault == "empty":
        data = b""
    else:
        watch = None
    with pytest.raises(ValueError):
        buffer.add(watch, data)
    assert bytes(buffer.data) == before


def test_release_discards_bytes_and_late_parts_do_not_poison_next_watch(frame):
    watch, obs, raw, task, buffer = frame
    a, b, *_ = task.blocks()
    buffer.add(watch, a)
    buffer.release(watch.watch_id)
    assert not buffer.data and not buffer.frame_id
    new = watch.model_copy(update={"watch_id": "fresh"})
    second = obs.model_copy(update={"watch_id": "fresh"})
    packets = list(Upload(second, raw).blocks())
    buffer.add(new, packets[0])
    assert buffer.add(new, b) is None
    for part in packets[1:]:
        buffer.add(new, part)
    assert buffer.consume(second) == raw


@pytest.mark.parametrize("situation", ["expired", "taken", "normal"])
async def test_acknowledgement_does_not_override_local_control_or_deadline(frame, situation):
    watch, obs, raw, task, buffer = frame
    computer = SimpleNamespace(
        stop=asyncio.Event(),
        surface=SimpleNamespace(taken=lambda: False, available=lambda: True),
        valid=lambda *_: True,
        deadline=float("inf"),
    )

    async def send(block):
        ready = buffer.add(watch, block)
        if not ready:
            return
        for bad in ({"frame_id": "old"}, {"watch_id": "old"}, {"epoch": 2}):
            with pytest.raises(ValueError):
                task.confirm(ready.model_copy(update=bad))
        if situation != "normal":
            computer.valid = lambda *_: False
        if situation == "taken":
            computer.surface.taken = lambda: True
        task.confirm(ready)
        with pytest.raises(ValueError):
            task.confirm(ready)

    result = await task.send(SimpleNamespace(send=send), computer)
    if situation == "normal":
        assert result == obs and buffer.consume(result) == raw
    elif situation == "expired":
        assert result.issue == "timeout" and not result.frame and not result.targets
        assert buffer.consume(result) is None and not buffer.data
    else:
        assert result is None
