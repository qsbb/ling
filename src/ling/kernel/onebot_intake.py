"""Shared OneBot group intake. No deployment writes or automatic sender grants."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.config import Settings
from ling.contracts.v1 import new_id
from ling.infra.db import session_scope
from ling.infra.models import OneBotIntakeNode as Node
from ling.infra.models import OneBotRecoveryReceiver as Receiver
from ling.infra.models import utcnow

logger = logging.getLogger(__name__)
POLL = 3
LEASE = timedelta(seconds=POLL * 5)


def enabled_instances(app: Any) -> frozenset[str]:
    state = app.state
    settings = state.settings
    base = set(getattr(settings, "onebot_recovery_instances", ()))
    for key, (_, enabled) in getattr(state, "onebot_intake", {}).items():
        if enabled:
            base.add(key)
        else:
            base.discard(key)
    return frozenset(base.difference(getattr(settings, "onebot_intake_locked", ())))


def local_revision(app: Any, instance: str) -> int:
    return getattr(app.state, "onebot_intake", {}).get(instance, (0, False))[0]


def admits(app: Any, row: Receiver, *, live: bool = False) -> bool:
    if row.instance_id not in enabled_instances(app):
        return False
    if row.intake_enabled is None:
        return True
    return bool(row.intake_enabled and row.intake_since and (not live or row.intake_live)
                and row.intake_revision == local_revision(app, row.instance_id))


@dataclass(frozen=True)
class Sync:
    api: bool
    worker: bool
    issue: str | None

    @property
    def ready(self) -> bool:
        return self.api and self.worker and not self.issue


async def peers(db: AsyncSession, actor: str) -> list[Node]:
    return list(await db.scalars(select(Node).where(
        Node.actor_id == actor, Node.seen_at >= utcnow() - LEASE,
    ).execution_options(populate_existing=True)))


def agreement(nodes: list[Node], settings: Settings, row: Receiver) -> Sync:
    key = row.instance_id
    api = [n.observed for n in nodes if n.role == "api"]
    worker = [n.observed for n in nodes if n.role == "worker"]
    baseline = key in settings.onebot_recovery_instances
    issue = None
    if key in settings.onebot_intake_locked or any(key in n.observed["locked"] for n in nodes):
        issue = "locked"
    elif not api or not worker:
        issue = "service_unavailable"
    elif any((key in n.observed["legacy"]) != baseline for n in nodes):
        issue = "deployment_mismatch"

    def synced(group: list[dict]) -> bool:
        return bool(group) and all(n["version"].get(key) == [row.epoch, row.intake_revision]
                                   for n in group)

    return Sync(synced(api), synced(worker), issue)


def socket_server(app: Any, instance: str) -> Any:
    state = app.state
    runtime = getattr(state, "connector_runtime", None)
    server = runtime.components("onebot", instance).get("onebot_ws_server") if runtime else None
    if server is None and instance == "default":
        server = getattr(state, "onebot_ws_server", None)
    return server


async def synchronize(settings: Settings, node_id: str, app: Any = None) -> None:
    """Each process acknowledges only rows it actually loaded. Apply after commit."""
    actor = settings.actor_id
    active: dict[str, tuple[int, bool]] = {}
    async with session_scope() as db:
        rows = list(await db.scalars(select(Receiver).where(Receiver.actor_id == actor)))
        if not rows:
            return
        now = utcnow()
        snapshot = {
            "legacy": sorted(settings.onebot_recovery_instances),
            "locked": sorted(settings.onebot_intake_locked),
            "version": {r.instance_id: [r.epoch, r.intake_revision] for r in rows},
        }
        statement = insert(Node).values(actor_id=actor, node_id=node_id,
            role="api" if app is not None else "worker", observed=snapshot, seen_at=now)
        await db.execute(statement.on_conflict_do_update(
            index_elements=[Node.actor_id, Node.node_id],
            set_={"observed": snapshot, "seen_at": now},
        ))
        await db.execute(delete(Node).where(Node.actor_id == actor, Node.seen_at < now - LEASE))
        if app is None:
            return
        nodes = await peers(db, actor)
        for row in rows:
            if row.intake_enabled is None:
                continue
            enabled = row.intake_enabled and agreement(nodes, settings, row).ready
            if enabled and row.intake_since is None:
                await db.execute(update(Receiver).where(
                    Receiver.actor_id == actor, Receiver.instance_id == row.instance_id,
                    Receiver.epoch == row.epoch, Receiver.intake_revision == row.intake_revision,
                    Receiver.intake_enabled.is_(True), Receiver.intake_since.is_(None),
                ).values(intake_since=now))
            active[row.instance_id] = (row.intake_revision, enabled)
    previous = getattr(app.state, "onebot_intake", {})
    app.state.onebot_intake = active
    for key, value in active.items():
        if value == previous.get(key):
            continue
        server = socket_server(app, key)
        if server is not None and hasattr(server, "intake_changed"):
            server.intake_changed()


async def run_sync(settings: Settings, app: Any = None) -> None:
    token = new_id("intake")
    while True:
        try:
            await synchronize(settings, token, app)
        except Exception as exc:
            logger.warning("群消息接收设置同步失败 type=%s", type(exc).__name__)
        await asyncio.sleep(POLL)
