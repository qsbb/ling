"""Evidence for a requested OneBot transfer. No test messages or message bodies."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from ling.capabilities.channels import connector_for_instance, load_window_connector
from ling.capabilities.onebot_ipc_client import worker_status
from ling.infra.db import session_scope
from ling.infra.models import OneBotConnection, OneBotIntakeNode, utcnow
from ling.infra.security import new_id
from ling.kernel.onebot_intake import LEASE, POLL, peers
from ling.kernel.qq_verification import configured_receiver, receiver_for
from ling.ports.channel import ChannelError

logger = logging.getLogger("ling.onebot.readiness")


def link_id(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


async def observe_link(
    app: Any, instance: str, connector: Any, link: Any, reason: str | None, stopped: bool,
) -> None:
    """No DB work on the socket reader. One insert at establishment and one update on closure."""
    try:
        ended = link.closed_at
        values = {
            "closed_at": ended, "unprocessed": link.unprocessed, "verified_at": link.verified_at,
            "reason": (("stopped" if stopped else reason or "disconnected") if ended else None),
        }
        async with session_scope() as db:
            stmt = insert(OneBotConnection).values(
                id=link_id(link.key), actor_id=app.state.settings.actor_id, instance_id=instance,
                opened_at=link.opened_at, generation=getattr(connector, "_ling_config_generation", 0) or 0,
                receiver=getattr(connector, "configured_account_id", None), **values,
            )
            await db.execute(stmt.on_conflict_do_update(
                index_elements=[OneBotConnection.id], set_=values, where=OneBotConnection.closed_at.is_(None),
            ))
    except Exception as exc:
        logger.warning("连接时间未能保存 instance=%s type=%s", instance, type(exc).__name__)


async def direct_check(settings: Any) -> None:
    """A worker answers only a fresh owner's request, with its own published HTTP route."""
    async with session_scope() as db:
        task = await db.scalar(select(OneBotIntakeNode).where(
            OneBotIntakeNode.actor_id == settings.actor_id, OneBotIntakeNode.role == "probe",
            OneBotIntakeNode.seen_at >= utcnow() - LEASE,
        ).order_by(OneBotIntakeNode.seen_at).limit(1).with_for_update(skip_locked=True))
        if not task:
            return
        data, token = task.observed, task.node_id
        task.role = "checking"
    ok = False
    try:
        instance, namespace = data["instance"], data["namespace"]
        connector = await load_window_connector("onebot", namespace + ":group:" + data["group"],
                                                 instance_key=("onebot", instance))
        verify = getattr(connector, "verified_recovery_receiver", None)
        if (connector and not getattr(connector, "single_ws", False)
                and connector.instance_id == namespace and getattr(connector, "configured_account_id", None) == data["receiver"]
                and getattr(connector, "_ling_config_generation", None) == data["generation"] and callable(verify)):
            ok = await verify(refresh=True) == data["receiver"]
    except Exception as exc:
        logger.info("后台接入核验不可用 type=%s", type(exc).__name__)
    async with session_scope() as db:
        await db.execute(update(OneBotIntakeNode).where(
            OneBotIntakeNode.actor_id == settings.actor_id, OneBotIntakeNode.node_id == token,
            OneBotIntakeNode.role == "checking", OneBotIntakeNode.seen_at >= utcnow() - LEASE,
        ).values(role="checked", observed={**data, "ok": ok}))


async def _request_direct(receipt: Any, group: str) -> str:
    token = new_id("probe")
    async with session_scope() as db:
        workers = [n for n in await peers(db, receipt.actor) if n.role == "worker"]
        if not workers or any(n.observed.get("ordinary", {}).get(receipt.instance) != receipt.generation
                              for n in workers):
            return "unconfirmed"
        db.add(OneBotIntakeNode(
            actor_id=receipt.actor, node_id=token, role="probe", seen_at=utcnow(),
            observed={"instance": receipt.instance, "namespace": receipt.namespace,
                      "receiver": receipt.account, "generation": receipt.generation, "group": group},
        ))
    try:
        async with asyncio.timeout(LEASE.total_seconds()):
            while True:
                await asyncio.sleep(POLL / 4)
                async with session_scope() as db:
                    row = await db.get(OneBotIntakeNode, (receipt.actor, token))
                    if row is None:
                        return "unconfirmed"
                    if row.role == "checked":
                        return "ready" if row.observed.get("ok") else "incompatible"
    except TimeoutError:
        return "unconfirmed"


def current_link(connector: Any) -> str | None:
    key = getattr(getattr(connector, "ws_transport", None), "connection_id", None)
    return link_id(key) if key else None


async def probe(app: Any, instance: str, group: str, *, worker: bool = True) -> dict:
    """Probe outside any caller transaction. HTTP and single-WS have different action channels."""
    connector = connector_for_instance(app, "onebot", instance)
    expected = configured_receiver(app, connector, instance)
    transport = getattr(connector, "ws_transport", None)
    config = getattr(connector, "_config", None)
    mode = getattr(config, "transport", "legacy")
    ws = bool(getattr(connector, "single_ws", False))
    stamp = current_link(connector)
    view = dict(instance=instance, mode=mode, connection=stamp,
                namespace=expected.namespace if expected else None,
                receiver=expected.account if expected else None, generation=expected.generation if expected else None,
                worker="unconfirmed", login=False, ready=False, issue="offline")
    if not expected or (ws and (not stamp or not transport or not transport.ready)):
        return view
    verify = getattr(connector, "verified_recovery_receiver", None)
    try:
        matched = callable(verify) and await verify(refresh=True) == expected.account
        # Legacy configurations may have an independent event socket and HTTP action route.
        if matched and transport and not ws and config:
            from connectors.onebot.ws_session import login_id

            matched = bool(stamp and transport.ready and login_id(await transport.call(
                "get_login_info", {}, timeout=config.timeout_seconds,
            )) == expected.account)
    except (TimeoutError, ChannelError):
        matched = False
    if not matched:
        return dict(view, issue="unverified")
    status = worker_status(app, instance)
    if worker and not ws:
        status = await _request_direct(expected, group)
    if (connector_for_instance(app, "onebot", instance) is not connector
            or current_link(connector) != stamp or receiver_for(app, connector, instance) != expected):
        return dict(view, issue="changed")
    return dict(view, login=True, worker=status, ready=status == "ready",
                issue=None if status == "ready" else "worker_unconfirmed")
