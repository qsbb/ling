"""A paired device may verify an existing version; pairing is not proof of the file."""

from datetime import datetime, timedelta
from hashlib import sha256
from secrets import token_urlsafe

from ling.domains.activity.service import InvalidTransition
from ling.kernel.activity_continuity import enqueue


def pairing(device):
    return sha256(("work-review:" + device.token_hash).encode()).hexdigest()


def digest(value):
    return sha256(value.encode()).hexdigest()


def challenge(row, device, now):
    cp = dict(row.checkpoint)
    obs = cp.get("observation") or {}
    if (
        row.state not in {"running", "paused"}
        or row.visibility != "actor_private"
        or "inspiration" in cp
        or cp.get("desktop_task_id")
        or cp.get("computer_pending")
        or obs.get("tool") != "workshop"
        or not obs.get("sha256")
    ):
        raise InvalidTransition("没有可在另一台设备核对的作品断点")
    if cp.get("not_before") and now < datetime.fromisoformat(cp["not_before"]):
        raise InvalidTransition("请在续做时间到达后在目标设备上核对当前副本")
    nonce = token_urlsafe(32)
    cp.update(
        step=cp["step"] + 1,
        await_device=True,
        device_challenge={
            "nonce_hash": digest(nonce),
            "pair": pairing(device),
            "until": (now + timedelta(minutes=5)).isoformat(),
        },
    )
    row.checkpoint = cp
    return {"challenge": nonce, "step": cp["step"], "file": obs["file"]}


def confirm(db, row, device, report, now):
    cp = dict(row.checkpoint)
    pending = cp.get("device_challenge") or {}
    if (
        row.state not in {"running", "paused"}
        or not cp.get("await_device")
        or cp.get("computer_pending")
        or pending.get("nonce_hash") != digest(report.challenge)
        or cp["step"] != report.step
        or pending.get("pair") != pairing(device)
        or datetime.fromisoformat(pending["until"]) <= now
    ):
        raise InvalidTransition("核对已经过期、换设备或活动已变更")
    obs = cp["observation"]
    match = report.file == obs["file"] and report.sha256 == obs["sha256"]
    cp.pop("device_challenge")
    cp.update(
        await_device=not match,
        outcome="verified_device_copy" if match else "device_copy_unverified",
    )
    if match:
        cp.update(
            step=cp["step"] + 1,
            resume_scheduled=True,
            device_readback={
                "device": device.name,
                "pair": pairing(device),
                "file": obs["file"],
                "sha256": report.sha256,
                "at": now.isoformat(),
            },
        )
    row.checkpoint = cp
    if match:
        due = datetime.fromisoformat(cp["not_before"]) if cp.get("not_before") else now
        enqueue(db, row, max(now, due))
    return {"matched": match, "step": cp["step"]}
