"""Device catalogues and independently revocable, window-bound dispatch.

All mutations take the endpoint row first. No connection or device callback
runs inside the transaction which grants a claim.
"""

from __future__ import annotations

import json
import secrets
from datetime import timedelta

from sqlalchemy import func, select

from ling.config import Settings
from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.infra.models import ActorAccount, LiveSessionRow, Message, Turn, User, Window, utcnow
from ling.infra.models import UniversalCall as Call
from ling.infra.models import UniversalEndpoint as Endpoint
from ling.infra.models import UniversalRule as Rule
from ling.infra.security import SecretBox
from ling.infra.voice_calls import DeviceCallGrant
from ling.kernel.mcp_execution import digest
from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry
from ling.settings.service import published_dialogue_policy
from ling.universal.protocol import Catalog, Grant, Receipt, fingerprint, validate

PENDING = ("queued", "confirm")
SENT = ("sent", "accepted", "started", "cancelling")
ACTIVE = (*PENDING, *SENT, "unknown")
LEASE = 45


class Rejected(ValueError):
    """Safe, user-facing reason. No raw device payload."""


def require(ok, reason="设备、会话或授权已变更，请刷新后重试"):
    if not ok:
        raise Rejected(reason)


def uid() -> str:
    return secrets.token_hex(16)


def live(ep: Endpoint) -> bool:
    return bool(ep.enabled and not ep.deleted and ep.lease and ep.until and ep.until > utcnow())


async def endpoint(db, actor, key, *, lock=True) -> Endpoint:
    ep = await db.get(Endpoint, key, with_for_update=lock, populate_existing=True)
    require(ep and ep.actor_id == actor and not ep.deleted, "没有这条连接")
    return ep


def connected(ep, lease):
    require(
        live(ep) and lease and secrets.compare_digest(ep.lease, digest(lease)),
        "连接已失效，请重新握手",
    )


def cap_for(ep: Endpoint, cap_id: str) -> dict:
    return ep.catalog.get("items", {}).get(cap_id, {})


def end_call(op: Call, state: str) -> None:
    op.state = state
    op.sealed = ""


def stop(op: Call, ep: Endpoint):
    if op.state in PENDING:
        end_call(op, "cancelled")
    elif op.state in SENT:
        op.state = (
            "cancelling"
            if "cancel" in op.context["supports"] and op.generation == ep.generation and live(ep)
            else "unknown"
        )


async def invalidate(db, ep, *, disable=False):
    for op in await db.scalars(select(Call).where(Call.endpoint == ep.id, Call.state.in_(ACTIVE))):
        if op.state in PENDING:
            end_call(op, "cancelled")
        else:
            op.state = "unknown"
    ep.ready = False
    ep.lease = ""
    ep.until = None
    if disable:
        ep.enabled = False


async def handshake(db, ep, device: str) -> str:
    require(ep.enabled and not ep.deleted and device == ep.device, "设备与配置不匹配")
    await invalidate(db, ep)
    ep.generation += 1
    lease = secrets.token_urlsafe(32)
    ep.lease = digest(lease)
    ep.until = utcnow() + timedelta(seconds=LEASE)
    return lease


async def revoke_call_grant(db, ep):
    row = await db.get(DeviceCallGrant, ep.id, with_for_update=True)
    if row and row.enabled:
        row.enabled = row.captions = False
        row.binding = ""
        row.revision += 1


async def publish(db, ep, body: Catalog):
    snapshot = body.snapshot()
    if ep.catalog and snapshot != ep.catalog:
        if snapshot["resource"] != ep.catalog["resource"]:
            await revoke_call_grant(db, ep)
        require(
            snapshot["revision"] != ep.catalog["revision"]
            or snapshot["resource"] != ep.catalog["resource"],
            "能力变更必须更新目录版本",
        )
        changed = set()
        for rule in await db.scalars(
            select(Rule).where(Rule.endpoint == ep.id, Rule.policy != "off")
        ):
            if snapshot["resource"] != ep.catalog["resource"] or snapshot["items"].get(
                rule.capability
            ) != cap_for(ep, rule.capability):
                changed.add(rule.id)
                rule.version += 1
                rule.policy = "off"
                rule.binding = ""
        for op in await db.scalars(
            select(Call).where(Call.endpoint == ep.id, Call.state.in_((*PENDING, *SENT)))
        ):
            if op.rule in changed:
                stop(op, ep)
            elif op.state in PENDING:
                op.context = {**op.context, "revision": snapshot["revision"]}
    ep.catalog = snapshot
    ep.ready = True


def permit(settings, source):
    return EmergencyStopRegistry(settings.data_dir / EMERGENCY_STOP_FILENAME).permit(source)


async def scope(db, actor, source, kind):
    w = await db.get(Window, source, populate_existing=True)
    require(
        w
        and w.actor_id == actor
        and (not w.archived or w.channel == "livestream")
        and not w.recovery_owner_subject_id
    )
    if w.channel == "web":
        require(w.visibility in {"subject_private", "window_private"})
        user = await db.scalar(
            select(User).where(
                User.subject_id == w.subject_id, User.role == "owner", User.disabled.is_(False)
            )
        )
        require(user and not user.must_change_password, "只能绑定本人会话")
        identity = user.id
    elif w.channel in ("onebot", "qqbot"):
        require(kind != "input" and await IdentityService(db).owns_private_window(w, w.subject_id))
        ns, _, account = w.platform_reference.rpartition(":private:")
        proof = await db.scalar(
            select(ActorAccount).where(
                ActorAccount.connector_instance == ns,
                ActorAccount.external_account_id == account,
                ActorAccount.revoked_at.is_(None),
            )
        )
        require(proof)
        identity = [
            w.platform_reference,
            w.platform_account_ref,
            w.connector_window_ref,
            proof.id,
            proof.consent_revision,
            proof.updated_at.isoformat(),
        ]
    else:
        require(w.channel == "livestream" and w.visibility == "public")
        run = await db.scalar(
            select(LiveSessionRow).where(
                LiveSessionRow.window_id == source,
                LiveSessionRow.actor_id == actor,
                LiveSessionRow.state.in_(["live", "preview"]),
                LiveSessionRow.deadline_at > utcnow(),
            )
        )
        require(run and kind in ("action", "display", "speech"), "直播场次未生效或能力不适用")
        return digest([actor, source, run.id, run.connector_id, run.room_id])
    policy = await AwarenessService(db).policy(w.subject_id)
    require(
        policy.mode != IsolationMode.sealed and not w.external_tools_paused, "此会话不允许外部交互"
    )
    return digest(
        [
            actor,
            w.id,
            w.channel,
            w.visibility,
            w.subject_id,
            w.trusted_instance_key,
            identity,
            policy.revision,
            w.external_tools_revision,
        ]
    )


async def bound(db, ep: Endpoint, rule: Rule) -> dict:
    cap = cap_for(ep, rule.capability)
    require(live(ep) and ep.ready and cap and rule.endpoint == ep.id and rule.policy != "off")
    key = await scope(db, ep.actor_id, rule.source, cap["kind"])
    require(rule.binding == fingerprint(ep, cap, key))
    return cap


async def require_call_source_available(db, ep: Endpoint, source: str, *, text: bool = False):
    """Called with the endpoint and (actor, source) locked, for both input paths."""
    grants = await db.scalars(
        select(DeviceCallGrant).join(Endpoint, DeviceCallGrant.endpoint == Endpoint.id).where(
            Endpoint.actor_id == ep.actor_id, ~Endpoint.deleted, DeviceCallGrant.enabled,
            (DeviceCallGrant.source == source) | (DeviceCallGrant.endpoint == ep.id),
        )
    )
    for other in grants:
        require(
            other.endpoint == ep.id and (not text or other.source == source),
            "已有其他通话定稿来源，请先解绑",
        )


async def grant(db, ep: Endpoint, g: Grant):
    rule = await db.scalar(
        select(Rule).where(
            Rule.endpoint == ep.id, Rule.capability == g.capability, Rule.source == g.source
        )
    )
    require((rule.version if rule else 0) == g.version)
    if g.policy != "off":
        cap = cap_for(ep, g.capability)
        require(live(ep) and ep.ready and cap and g.revision == ep.catalog["revision"])
        require(
            g.mode in cap["modes"] or (g.mode == "mirror" and cap["kind"] in ("display", "speech")),
            "该能力不支持这种方式",
        )
        # One executor per resource and operation. Serialize simultaneous grants from different links.
        await db.execute(
            select(func.pg_advisory_xact_lock(int(digest([ep.actor_id, g.source])[:15], 16)))
        )
        peers = await db.execute(
            select(Endpoint, Rule)
            .join(Rule, Rule.endpoint == Endpoint.id)
            .where(
                Endpoint.actor_id == ep.actor_id,
                ~Endpoint.deleted,
                Rule.source == g.source,
                Rule.policy != "off",
            )
        )
        for peer, other in peers:
            if rule and other.id == rule.id:
                continue
            item = cap_for(peer, other.capability)
            if cap["kind"] == "input":
                require(item.get("kind") != "input", "请先撤销该会话的原定稿来源")
            if (
                peer.catalog.get("resource") == ep.catalog["resource"]
                and item.get("kind") == cap["kind"]
            ):
                require(
                    other.capability != g.capability
                    and cap["kind"] not in ("speech", "message", "display"),
                    "该目标已分配执行端，请先撤销原授权",
                )
        if g.policy == "allow_activity":
            w = await db.get(Window, g.source)
            require(
                w
                and w.visibility == "subject_private"
                and g.mode != "mirror"
                and cap["kind"] in ("message", "speech", "action", "display")
            )
        if cap["kind"] == "input":
            require(g.policy == "allow")
            await require_call_source_available(db, ep, g.source, text=True)
            existing = await db.scalar(
                select(Rule).where(
                    Rule.endpoint == ep.id,
                    Rule.capability == g.capability,
                    Rule.source != g.source,
                    Rule.policy != "off",
                )
            )
            require(not existing, "这个输入已分配给其他会话，请先解绑")
        stamp = fingerprint(ep, cap, await scope(db, ep.actor_id, g.source, cap["kind"]))
    else:
        require(rule)
        stamp = ""
    if rule is None:
        rule = Rule(id=uid(), endpoint=ep.id, source=g.source, capability=g.capability, version=0)
        db.add(rule)
    rule.version += 1
    rule.binding = stamp
    rule.policy = g.policy
    rule.mode = g.mode
    for op in await db.scalars(
        select(Call).where(Call.rule == rule.id, Call.state.in_((*PENDING, *SENT)))
    ):
        stop(op, ep)
    return rule


def stop_key(source, tid):
    return digest(["universal.stopped", source, tid])


async def presenting(db, source, tid, kind):
    from ling.infra.models import IdempotencyKey

    if kind in ("action", "speech", "display"):
        require(not await db.get(IdempotencyKey, stop_key(source, tid)), "此轮已打断")


async def check_turn(db, source, tid, attempt):
    if attempt:
        turn = await db.get(Turn, tid, populate_existing=True)
        require(
            turn
            and turn.window_id == source
            and turn.attempt == attempt
            and turn.state in ("streaming", "completed")
        )
        require(
            not await db.scalar(
                select(Message.id)
                .where(
                    Message.turn_id == tid,
                    Message.role == "user",
                    Message.retracted_at.is_not(None) | Message.recalled_at.is_not(None),
                )
                .limit(1)
            )
        )
        return turn.state
    w = await db.get(Window, source)
    if tid.startswith("activity:"):
        from ling.domains.activity_sources import source_current
        from ling.infra.models import ActivityRow, IntentRow

        row = await db.get(ActivityRow, tid.rsplit(":", 1)[0][9:])
        require(
            row
            and w
            and row.actor_id == w.actor_id
            and row.state == "running"
            and row.visibility in ("window_private", "subject_private")
            and await source_current(db, row)
        )
        intent = await db.get(IntentRow, row.intent_id)
        require(
            intent
            and intent.window_id == source
            and intent.subject_id == w.subject_id
            and not (
                intent.explicit_deadline and intent.expires_at and intent.expires_at <= utcnow()
            )
        )
    if w and w.channel == "livestream":
        run = await db.scalar(select(LiveSessionRow).where(LiveSessionRow.window_id == source))
        speech = (run.runtime.get("speech") or {}) if run else {}
        require(speech.get("id") == tid and speech.get("phase") in ("ready", "sent"))
    return "completed"


def capture(ep, rule):
    return (ep.version, ep.generation, ep.catalog.get("revision"), rule.version, rule.binding)


async def enqueue(
    db, settings: Settings, ep, rule, args, *, tid, attempt, choice, snapshot, gate, anchor=None
):
    require(snapshot == capture(ep, rule) and gate and gate == permit(settings, rule.source))
    cap = await bound(db, ep, rule)
    kind = cap["kind"]
    require(kind != "input")
    await presenting(db, rule.source, tid, kind)
    if tid.startswith("activity:"):
        require(rule.policy == "allow_activity")
    if kind in ("tool", "message") or tid.startswith("activity:"):
        require((await published_dialogue_policy(db)).tools_enabled)
    await check_turn(db, rule.source, tid, attempt)
    schema = cap["intentSchema"] if rule.mode == "intent" else cap["inputSchema"]
    validate(schema, args)
    op_id = "uc_" + digest([ep.id, rule.id, tid, attempt, choice])[:48]
    existing = await db.get(Call, op_id)
    if existing:
        require(existing.context["args"] == digest(args), "操作编号已被使用")
        return existing
    ctx = dict(
        version=ep.version,
        resource=ep.catalog["resource"],
        revision=ep.catalog["revision"],
        rule=rule.version,
        gate=gate,
        kind=kind,
        name=cap["id"],
        mode=rule.mode,
        attempt=attempt,
        args=digest(args),
        supports=cap["supports"],
        anchor=anchor,
    )
    op = Call(
        id=op_id,
        endpoint=ep.id,
        source=rule.source,
        rule=rule.id,
        turn_id=tid,
        state="confirm" if rule.policy == "confirm" else "queued",
        context=ctx,
        generation=ep.generation,
        sealed=SecretBox(settings).encrypt(json.dumps(args)),
        expires=utcnow()
        + timedelta(seconds=15 if kind in ("action", "speech", "display") else 300),
    )
    db.add(op)
    await db.flush()
    return op


async def current(db, settings, ep, op):
    rule = await db.get(Rule, op.rule, populate_existing=True)
    ctx = op.context
    require(rule and rule.version == ctx["rule"] and rule.source == op.source)
    cap = await bound(db, ep, rule)
    require(
        ep.version == ctx["version"]
        and ep.generation == op.generation
        and ep.catalog["revision"] == ctx["revision"]
    )
    require(permit(settings, op.source) == ctx["gate"] and op.expires > utcnow())
    if cap["kind"] in ("tool", "message") or op.turn_id.startswith("activity:"):
        require((await published_dialogue_policy(db)).tools_enabled)
    await presenting(db, op.source, op.turn_id, ctx["kind"])
    state = await check_turn(db, op.source, op.turn_id, ctx["attempt"])
    return state


async def claim(db, settings, ep):
    """Called with the owning endpoint locked. Commit before sending any frame."""
    now = utcnow()
    rows = await db.scalars(
        select(Call).where(Call.endpoint == ep.id, Call.state.in_(ACTIVE)).order_by(Call.created_at)
    )
    for op in rows:
        ctx = op.context
        if ctx.get("voice_call"):
            # The bound media socket is the only sender, including cancels and status.
            if op.state in SENT and op.expires <= now:
                op.state = "unknown"
            continue
        if op.state in PENDING and (op.expires <= now or not ep.ready):
            end_call(op, "expired")
        if op.state in SENT and op.expires <= now:
            op.state = "unknown"
        base = dict(operation_id=op.id, generation=ep.generation)
        if op.state == "cancelling" and not ctx.get("cancel_sent"):
            op.context = {**ctx, "cancel_sent": True}
            return dict(type="cancel", **base)
        if (
            op.state == "unknown"
            and "status" in ctx["supports"]
            and ctx.get("checked") != ep.generation
            and ctx["version"] == ep.version
            and ctx.get("resource") == ep.catalog.get("resource")
            and ep.ready
        ):
            op.context = {**ctx, "checked": ep.generation}
            return dict(type="status", original_generation=op.generation, **base)
        if op.state != "queued":
            continue
        try:
            state = await current(db, settings, ep, op)
        except Rejected:
            end_call(op, "cancelled")
            continue
        if state != "completed" and ctx["kind"] in ("message", "display", "speech"):
            continue
        if ctx.get("anchor"):
            anchor = ctx["anchor"]
            peer = await db.get(Call, anchor["id"] if isinstance(anchor, dict) else anchor)
            desired = anchor["state"] if isinstance(anchor, dict) else "started"
            require(
                not peer
                or (
                    peer.source == op.source
                    and peer.turn_id == op.turn_id
                    and peer.context["kind"] == "speech"
                )
            )
            if not peer or peer.state in ("failed", "cancelled", "expired", "rejected"):
                end_call(op, "cancelled")
                continue
            if peer.state != desired:
                if peer.state == "completed":
                    end_call(op, "expired")
                continue
        args = json.loads(SecretBox(settings).decrypt(op.sealed))
        require(digest(args) == ctx["args"])
        media = {}
        if ctx["mode"] == "mirror" and "audio" in ctx["supports"] and ctx["attempt"]:
            message = await audio_message(db, op)
            if message:
                media = {"audio_ref": op.id}
                op.context = {**ctx, "audio": digest([message.id, message.audio_asset_id])}
        op.state = "sent"
        op.sealed = ""
        return dict(
            type="invoke",
            capability=ctx["name"],
            mode="exact" if ctx["mode"] == "mirror" else ctx["mode"],
            resource=ep.catalog["resource"],
            revision=ctx["revision"],
            args=args,
            remaining_ms=max(1, int((op.expires - now).total_seconds() * 1000)),
            **media,
            **base,
        )
    return None


async def audio_message(db, op):
    """Only the generated voice for this exact committed actor message, never user audio."""
    message = await db.scalar(
        select(Message).where(
            Message.window_id == op.source,
            Message.turn_id == op.turn_id,
            Message.attempt == op.context["attempt"],
            Message.role == "actor",
            Message.retracted_at.is_(None),
            Message.recalled_at.is_(None),
            Message.memory_hidden_at.is_(None),
            Message.output_modality == "voice",
            Message.speech_state == "ready",
            Message.audio_asset_id.is_not(None),
        )
    )
    if message and digest({"text": message.text}) == op.context["args"]:
        return message
    return None


async def receipt(db, settings, ep, body: Receipt, *, voice_call: str | None = None):
    op = await db.get(Call, body.operation_id, populate_existing=True)
    require(op and op.endpoint == ep.id and body.generation == ep.generation)
    ctx = op.context
    require(ctx.get("voice_call") == voice_call)
    if op.generation != ep.generation:
        require(
            op.state == "unknown"
            and ctx.get("checked") == ep.generation
            and body.original_generation == op.generation
        )
    if body.sequence <= op.sequence or op.state not in (*SENT, "unknown"):
        return {"state": op.state, "applied": False}
    require(
        body.state not in ("accepted", "started")
        or op.state in {"sent", "accepted", "started", "cancelling"}
    )
    require(not (op.state == "started" and body.state == "accepted"))
    if ctx["kind"] == "tool" and body.state == "completed":
        require(body.result is not None, "工具完成必须附带结果")
    if body.result is not None:
        require(ctx["kind"] == "tool" and body.state == "completed")
        cap = cap_for(ep, ctx["name"])
        if cap.get("outputSchema"):
            validate(cap["outputSchema"], body.result)
    require(len(json.dumps(body.evidence, allow_nan=False)) <= 4096)
    if op.state == "cancelling" and body.state in ("accepted", "started"):
        return {"state": op.state, "applied": False}
    op.evidence = {
        "sealed": SecretBox(settings).encrypt(
            json.dumps({"result": body.result, "evidence": body.evidence}, allow_nan=False)
        )
    }
    op.sequence = body.sequence
    op.state = body.state
    return {"state": op.state, "applied": True}


async def result(settings, oid):
    async with session_scope() as db:
        op = await db.get(Call, oid)
        ep = await endpoint(db, settings.actor_id, op.endpoint, lock=False)
        await current(db, settings, ep, op)
        out = {"status": op.state}
        if op.state == "completed":
            out["data"] = json.loads(SecretBox(settings).decrypt(op.evidence["sealed"]))["result"]
        return out
