"""Application-layer QQ witness ports: existing viewport, audience and operation ledger remain authoritative."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select

from ling.capabilities.qq_observation import MID
from ling.capabilities.qq_state import ScopeError
from ling.domains.conversation.recall import recallable_refs
from ling.infra.db import session_scope
from ling.infra.models import Message, MessageAttachment
from ling.infra.security import SecretBox
from ling.kernel.qq_viewport import QQViewport

_ID = re.compile(r"^[1-9][0-9]{0,19}$")


class QQSourceReader:
    async def witnessed(self, db, s, ref):
        q = await QQViewport(s.window_id, s.actor, s.instance, s.receiver)._query(db)
        rows = (
            (await db.execute(q.where(Message.id == ref).limit(2))).all() if q is not None else []
        )
        if len(rows) != 1 or rows[0][0].memory_hidden_at or not MID.fullmatch(str(rows[0][1])):
            raise ScopeError("message_not_witnessed_or_withdrawn")
        return rows[0][0], str(rows[0][1])

    async def lookup_mid(self, db, s, mid):
        vp = QQViewport(s.window_id, s.actor, s.instance, s.receiver)
        q = await vp._query(db)
        return await vp._one(db, q, mid) if q is not None else None

    async def current(self, db, s):
        q = await QQViewport(s.window_id, s.actor, s.instance, s.receiver)._query(db)
        observed = []
        if q is not None:
            for m, mid, _ in (
                await db.execute(
                    q.where(Message.memory_hidden_at.is_(None))
                    .order_by(Message.sequence.desc())
                    .limit(16)
                )
            ).all():
                attachments = list(
                    (
                        await db.scalars(
                            select(MessageAttachment)
                            .where(
                                MessageAttachment.window_id == s.window_id,
                                MessageAttachment.message_id == m.id,
                                MessageAttachment.actor_id == s.actor,
                                MessageAttachment.platform_ref["instance"].as_string()
                                == s.instance,
                                MessageAttachment.platform_ref["receiver"].as_string()
                                == s.receiver,
                            )
                            .order_by(MessageAttachment.ordinal)
                        )
                    ).all()
                )
                if not MID.fullmatch(str(mid)):
                    continue
                observed.append(
                    {
                        "message_ref": m.id,
                        "platform_message_id": str(mid),
                        "attachments": [
                            {"ordinal": a.ordinal, "kind": a.kind} for a in attachments[:12]
                        ],
                    }
                )

        return {
            "messages": observed,
            "own_messages": [
                {"message_ref": mid} for mid, _ in await recallable_refs(db, window_id=s.window_id)
            ],
        }


READER = QQSourceReader()


def install(connector: Any, *, box: SecretBox | None = None) -> None:
    if box is not None:
        connector._qq_ref_box = box
    connector._qq_source_port = READER
    connector._qq_membership_notice = membership_notice


async def membership_notice(
    *,
    app: Any,
    connector: Any,
    payload: dict[str, Any],
    instance: tuple[str, str],
    transport_verified: bool,
) -> None:
    """Witness membership, never infer which particular application caused it.

    The usual group contact event must still run; unrelated notices neither create nor
    complete an operation. A rejected/expired application is not inferred from absence.
    """
    from datetime import UTC, datetime

    from connectors.onebot.business import invoke
    from sqlalchemy import select

    from ling.infra.models import DeliveryReceiptRow, Operation, Window
    from ling.infra.security import new_id
    from ling.kernel.channel_actions import KIND, binding, digest
    from ling.ports.channel import ChannelError

    receiver = str(payload.get("self_id") or "")
    group = str(payload.get("group_id") or "")
    if (
        not transport_verified
        or str(payload.get("user_id")) != receiver
        or not _ID.fullmatch(receiver)
        or not _ID.fullmatch(group)
        or await connector.verified_recovery_receiver(refresh=True) != receiver
    ):
        return
    now = datetime.now(UTC)
    t = payload.get("time")
    if type(t) is not int or not now.timestamp() - 3600 <= t <= now.timestamp() + 30:
        return
    key = digest(["onebot", receiver, group])
    async with session_scope() as db:
        op = await db.scalar(
            select(Operation)
            .where(
                Operation.actor_id == app.state.settings.actor_id,
                Operation.kind == KIND,
                Operation.state.in_(["submitted", "unknown", "dispatching"]),
                Operation.payload["apply_key"].as_string() == key,
            )
            .with_for_update()
        )
        if (
            not op
            or op.payload.get("tool") != "qq_membership_apply"
            or op.created_at.timestamp() > t + 1
        ):
            return
        w = await db.get(Window, op.payload["target"])
        if (
            not w
            or w.trusted_instance_key != instance
            or w.platform_account_ref != receiver
            or binding(w) != op.payload.get("binding")
        ):
            return
        try:
            members = await invoke(connector, "get_group_list", {"no_cache": True})
        except ChannelError:
            return
        if await connector.verified_recovery_receiver(refresh=True) != receiver:
            return
        if not isinstance(members, list) or not any(
            isinstance(m, dict) and str(m.get("group_id")) == group for m in members
        ):
            return
        # Standard group_increase has no stable application/request ID: an unrelated
        # invitation or manual join produces the exact same evidence. Never settle the
        # original request, advance the originating activity, or replace its reply receipt.
        evidence = {
            "evidence_type": "bound_membership_observed",
            "application_result": "uncorrelated",
            "summary": "已核实当前账号在该群；不能据此判断原申请获批。",
        }
        prior = await db.scalar(
            select(DeliveryReceiptRow.id)
            .where(
                DeliveryReceiptRow.operation_id == op.id,
                DeliveryReceiptRow.state == "observed",
                DeliveryReceiptRow.action_evidence["evidence_type"].as_string()
                == "bound_membership_observed",
            )
            .limit(1)
        )
        if not prior:
            db.add(
                DeliveryReceiptRow(
                    id=new_id("rcpt"),
                    operation_id=op.id,
                    channel="onebot",
                    state="observed",
                    action_evidence=evidence,
                )
            )
