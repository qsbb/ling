"""One simulated clock. Keep unrounded balances, including across a sleep boundary."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from ling.infra.models import PresenceState
from ling.ports.config import LifePolicy

REST_RECOVER_THRESHOLD = 25
SATIETY_DECAY_PER_HOUR_AWAKE = 5.0
SATIETY_DECAY_PER_HOUR_ASLEEP = 2.0


@dataclass(frozen=True)
class Projection:
    energy: int
    social_load: int
    satiety: int
    body: dict

    @property
    def meters(self) -> tuple[int, int, int]:
        return self.energy, self.social_load, self.satiety


def interval(body: dict, now: datetime) -> str:
    until = body.get("until")
    if until and datetime.fromisoformat(body["since"]) <= now < datetime.fromisoformat(until):
        return body["mode"]
    return "awake"


def _energy(level: float, rising: bool, hours: float, policy: LifePolicy) -> tuple[float, bool]:
    """A low reserve recovers to full. Crossing a boundary is independent of polling."""
    up = policy.energy_recover_per_hour
    down = policy.energy_decay_per_hour
    floor = REST_RECOVER_THRESHOLD
    if rising:
        if up <= 0 or hours * up < 100 - level:
            return level + max(up, 0) * hours, True
        hours -= (100 - level) / up
        level = 100
    if down <= 0:
        return level, False
    if up > 0:
        hours %= (100 - floor) * (1 / up + 1 / down)
    if level - hours * down > floor:
        return level - hours * down, False
    elapsed = hours - (level - floor) / down
    if up <= 0 or elapsed * up < 100 - floor:
        return floor + max(up, 0) * elapsed, True
    return 100 - (elapsed - (100 - floor) / up) * down, False


def _carry(value: float) -> float:
    # One unit is an hour of a rate of one. Use thousandths of a microsecond
    # as the grid so a minute at 5 units/hour does not lose 1/3 nanounit
    # per settlement. Normalized values stay below the exact integer limit.
    scale = 3600 * 1_000_000 * 1000
    return round(min(100, max(0, value)) * scale) / scale


def project(
    row: PresenceState, now: datetime, policy: LifePolicy, *, asleep: bool = False
) -> Projection:
    body = dict(row.body or {})
    last = row.settled_at
    if last.tzinfo is None:
        last = last.replace(tzinfo=now.tzinfo)
    hours = max(0.0, (now - last).total_seconds() / 3600)
    saved = body.get("balance", {})

    def value(name: str) -> float:
        # A deliberate absolute adjustment replaces any prior fractional carry.
        current = getattr(row, name)
        raw = saved.get(name, current)
        return raw if round(raw) == current else current

    rest = 0.0
    if body.get("until"):
        start = max(last, datetime.fromisoformat(body["since"]))
        end = min(now, datetime.fromisoformat(body["until"]))
        rest = max(0.0, (end - start).total_seconds() / 3600)
    sleep = hours if asleep else rest if body.get("mode") == "sleep" else 0.0
    rest = max(rest, sleep)
    energy = value("energy")
    rising = energy <= REST_RECOVER_THRESHOLD or (
        body.get("recovering", False) and round(saved.get("energy", -1)) == row.energy
    )
    if rest:
        energy = min(100, energy + rest * policy.energy_recover_per_hour)
        rising = energy <= REST_RECOVER_THRESHOLD
    energy, rising = _energy(energy, rising, hours - rest, policy)
    load = value("social_load") - policy.social_load_decay_per_hour * hours
    needs = body.get("profile", {})
    food = value("satiety")
    if needs.get("food", True):
        food -= (
            SATIETY_DECAY_PER_HOUR_AWAKE * (hours - sleep) + SATIETY_DECAY_PER_HOUR_ASLEEP * sleep
        )
    if needs.get("water", True):
        body["water"] = _carry(body.get("water", 70) - 4 * (hours - sleep) - 2 * sleep)
    values = {"energy": energy, "social_load": load, "satiety": food}
    body["balance"] = {k: _carry(v) for k, v in values.items()}
    body["recovering"] = rising
    return Projection(**{k: round(v) for k, v in body["balance"].items()}, body=body)


def adjust(row: PresenceState, name: str, gain: float) -> None:
    body = dict(row.body or {})
    balances = dict(body.get("balance", {}))
    old = getattr(row, name)
    raw = balances.get(name, old)
    if round(raw) != old:
        raw = old
    balances[name] = _carry(raw + gain)
    setattr(row, name, round(balances[name]))
    row.body = {**body, "balance": balances}
