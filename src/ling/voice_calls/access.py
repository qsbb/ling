"""Resolve a speaker and an audience from an authenticated owner or an existing device link."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import HTTPConnection

from ling.api.deps import AuthContext
from ling.api.errors import forbidden
from ling.config import Settings
from ling.contracts.voice_calls import CallGrant, Profile
from ling.infra.models import Persona, UniversalEndpoint, UniversalRule, User, Window
from ling.infra.security import SecretBox, hash_token
from ling.infra.voice_calls import DeviceCallGrant, VoiceCall
from ling.kernel.mcp_execution import digest
from ling.models.bailian_call import ASR_MODEL
from ling.ports.config import EffectiveConfig
from ling.ports.speech import SpeechError, SpeechErrorKind
from ling.settings.call_voices import VoiceAccess, get_version, resolve_voice
from ling.settings.service import ConfigService
from ling.settings.window_policy import apply_window_policy, locked_window_policy
from ling.universal import runtime
from ling.universal import service as u

RETENTION = "通话不保存录音。定稿与实际播完的内容进入此私聊，沿用它的记忆设置。"
SPEECH = "阿里云百炼（北京）处理开麦后的音频和需要合成的台词"


@dataclass(frozen=True)
class Target:
    profile: Profile
    config: EffectiveConfig
    access: VoiceAccess
    owner: str
    subject_id: str
    identity_ref: str
    window_id: str | None = None
    persona_id: str | None = None
    endpoint: UniversalEndpoint | None = None
    grant_revision: int | None = None
    gate: str = ""
    binding: str = ""
    window_scope: str = ""


def config_for(db: AsyncSession, conn: HTTPConnection) -> ConfigService:
    state = conn.app.state
    settings: Settings = state.settings
    return ConfigService(
        db,
        state.secret_box,
        actor_id=settings.actor_id,
        persona_id=settings.persona_id,
        log_denials_default=settings.log_access_denials,
        test_mode_default=settings.test_mode,
    )


def unavailable(reason: str) -> SpeechError:
    return SpeechError(SpeechErrorKind.not_configured, reason)


def web_identity(auth: AuthContext) -> str:
    return digest(["web", auth.user.id, hash_token(auth.token)])


def _voice_scope(access: VoiceAccess) -> list[str]:
    return [
        access.version.id,
        access.version.workspace,
        access.version.target_model,
        access.provider.provider_id,
        SecretBox.fingerprint(access.key),
    ]


def _processors(snapshot: EffectiveConfig) -> tuple[list[str], str]:
    """Bind possible external recipients, including fallback models, to the user's preview."""
    config = snapshot.for_speech("realtime:web")
    if not config.resolve_profile("dialogue.fast").usable:
        raise unavailable("请先设置通话的对话模型")
    policies = []
    destinations = []
    for role in ("dialogue.fast", "life.action", "memory.extract", "memory.embed", "memory.rerank"):
        resolved = config.resolve_profile(role)
        if not resolved.enabled or not resolved.usable:
            continue
        providers = [(resolved.provider_id, resolved.model_id)]
        binding = config.routing_binding(role)
        if binding and config.can_fallback(binding):
            providers.append((binding.fallback_provider_id, binding.fallback_model_id))
        for provider_id, model_id in providers:
            provider = config.providers.get(provider_id or "")
            if not provider:
                continue
            policies.append((role, provider_id, model_id, provider.kind, provider.base_url))
            try:
                host = urlsplit(provider.base_url or "").hostname
            except ValueError:
                host = None
            label = host or provider.kind
            if label not in destinations:
                destinations.append(label)
    return [SPEECH, "私聊文本沿用当前对话和记忆服务（" + "、".join(destinations) + "）"], digest(
        policies
    )


async def device(
    db: AsyncSession, conn: HTTPConnection, key: str, *, lock: bool = False
) -> UniversalEndpoint:
    settings: Settings = conn.app.state.settings
    ep = await u.endpoint(db, settings.actor_id, key, lock=lock)
    runtime.check_access(ep, settings, conn)
    u.require(len(conn.headers.getlist("x-ling-link")) == 1)
    link = conn.headers.get("x-ling-link", "")
    u.require(link.isascii())
    u.connected(ep, link)
    u.require(ep.ready, "请等待设备能力目录就绪")
    return ep


async def preview_target(
    db: AsyncSession, conn: HTTPConnection, auth: AuthContext, version: str
) -> Target:
    config = config_for(db, conn)
    snapshot = await config.effective()
    settings: Settings = conn.app.state.settings
    voice = await get_version(db, settings.actor_id, version)
    access = await resolve_voice(config, conn.app.state.secret_box, snapshot, voice, preview=True)
    identity = web_identity(auth)
    gate = u.permit(settings, "global")
    if not gate:
        raise forbidden("急停期间无法试听")
    return Target(
        Profile(
            available=True,
            profile_ref=digest(["preview", identity, _voice_scope(access), gate]),
            voice_alias=voice.alias,
            destinations=["阿里云百炼（北京）合成试听台词"],
        ),
        snapshot,
        access,
        auth.user.id,
        auth.user.subject_id,
        identity,
        gate=gate,
    )


async def private_target(
    db: AsyncSession,
    conn: HTTPConnection,
    *,
    auth: AuthContext | None = None,
    window_id: str | None = None,
    ep: UniversalEndpoint | None = None,
    proposing: bool = False,
    frozen: VoiceCall | None = None,
    mic: bool = False,
) -> Target:
    settings: Settings = conn.app.state.settings
    actor = settings.actor_id
    grant = None
    if ep is not None:
        if not proposing:
            grant = await db.get(DeviceCallGrant, ep.id, populate_existing=True)
            if not grant or not grant.enabled or not grant.source:
                raise unavailable("请由所有者在设备设置中启用通话")
            window_id = grant.source
        identity = digest(["link", ep.id, ep.generation, ep.lease])
    elif auth is not None and auth.user.role == "owner":
        identity = web_identity(auth)
    else:
        raise forbidden("需要通话身份")
    if not window_id:
        raise forbidden("请选择本人私聊")
    window = await db.get(Window, window_id, populate_existing=True)
    if (
        not window
        or window.actor_id != actor
        or window.channel != "web"
        or window.archived
        or (auth and window.subject_id != auth.user.subject_id)
    ):
        raise forbidden("只能在当前可用的本人网页私聊中拨号")
    try:
        scope = await u.scope(db, actor, window_id, "input")
    except u.Rejected:
        raise unavailable("请检查本人私聊的可用状态、隔离设置和外部交互许可") from None
    user = await db.scalar(
        select(User).where(
            User.subject_id == window.subject_id, User.role == "owner", ~User.disabled
        )
    )
    if user is None or (auth and auth.user.id != user.id):
        raise forbidden("私聊身份已变更")
    gate = u.permit(settings, window_id)
    if not gate:
        raise unavailable("急停期间无法拨号")
    config = config_for(db, conn)
    policy = await locked_window_policy(db, config, window_id)
    snapshot = apply_window_policy(policy)
    persona_id = policy.resolved.persona_id.value
    persona = await db.get(Persona, persona_id) if persona_id else None
    if not persona or not persona.published:
        raise unavailable("请先为当前私聊选择人设")
    ref = snapshot.dialogue.call_voices.get(persona.id)
    if not ref:
        raise unavailable("当前人设还没有配置通话声线")
    # A newly published voice applies to the next call. Unbinding, revoking the
    # pinned version and changing the persona still take effect during a call.
    if frozen and frozen.connected_at:
        ref = frozen.voice_version
    version = await get_version(db, actor, ref)
    access = await resolve_voice(config, conn.app.state.secret_box, snapshot, version, mic=mic)
    destinations, fingerprint = _processors(snapshot)
    allowed = True
    stamp = ""
    if ep is not None:
        resource = ep.catalog.get("resource")
        u.require(resource and ep.ready and u.live(ep), "连接不在线或尚未登记资源")
        stamp = digest(
            [
                ep.id,
                ep.device,
                ep.url,
                ep.transport,
                ep.ips,
                ep.token,
                resource,
                scope,
                persona.id,
                _voice_scope(access),
                fingerprint,
            ]
        )
        if not proposing:
            if not grant or grant.resource != resource or grant.binding != stamp:
                raise unavailable("设备、私聊或处理服务已变更，请由所有者重新授权")
            allowed = grant.captions
    revision = grant.revision if grant else None
    profile = Profile(
        available=True,
        voice_alias=version.alias,
        recipient_label=persona.display_name or persona.name,
        profile_ref=digest(
            [
                identity,
                scope,
                gate,
                stamp,
                revision,
                persona.id,
                _voice_scope(access),
                fingerprint,
                allowed,
            ]
        ),
        destinations=destinations,
        captions_allowed=allowed,
        retention=RETENTION,
        mic_allowed=snapshot.is_usable(access.provider.provider_id, ASR_MODEL),
    )
    return Target(
        profile,
        snapshot,
        access,
        user.id,
        user.subject_id,
        identity,
        window_id,
        persona.id,
        ep,
        revision,
        gate,
        stamp,
        scope,
    )


async def grant_proposal(
    db: AsyncSession,
    conn: HTTPConnection,
    auth: AuthContext,
    ep: UniversalEndpoint,
    source: str,
) -> tuple[Target, str]:
    target = await private_target(db, conn, auth=auth, ep=ep, window_id=source, proposing=True)
    return target, digest([target.binding, ep.generation, target.gate])


async def grant_call(
    db: AsyncSession,
    conn: HTTPConnection,
    auth: AuthContext,
    key: str,
    data: CallGrant,
) -> DeviceCallGrant:
    settings: Settings = conn.app.state.settings
    ep = await u.endpoint(db, settings.actor_id, key)
    row = await db.get(DeviceCallGrant, key, with_for_update=True)
    u.require((row.revision if row else 0) == data.revision, "通话授权已变更，请刷新")
    if not data.enabled:
        if row is None:
            raise forbidden("没有此设备的通话授权")
        row.enabled = row.captions = False
        row.binding = ""
        row.revision += 1
        await db.flush()
        return row
    u.require(data.source and data.resource == ep.catalog.get("resource"))
    if not data.source or not data.resource:
        raise forbidden("请选择通话私聊和设备资源")
    await db.execute(
        select(func.pg_advisory_xact_lock(int(digest([ep.actor_id, data.source])[:15], 16)))
    )
    target, token = await grant_proposal(db, conn, auth, ep, data.source)
    u.require(data.snapshot == token)
    # Serialise with the existing text input grant, in either order.
    rules = await db.execute(
        select(UniversalEndpoint, UniversalRule)
        .join(UniversalRule, UniversalRule.endpoint == UniversalEndpoint.id)
        .where(
            UniversalEndpoint.actor_id == ep.actor_id,
            ~UniversalEndpoint.deleted,
            UniversalRule.policy != "off",
            (UniversalRule.source == data.source) | (UniversalRule.endpoint == key),
        )
    )
    for peer, rule in rules:
        if u.cap_for(peer, rule.capability).get("kind") == "input":
            u.require(
                peer.id == key and rule.source == data.source,
                "该设备和私聊已有其他定稿来源，请先解绑",
            )
    await u.require_call_source_available(db, ep, data.source)
    if not row:
        row = DeviceCallGrant(endpoint=key, revision=0)
        db.add(row)
    row.source = data.source
    row.resource = data.resource
    row.enabled = True
    row.captions = data.captions
    row.binding = target.binding
    row.revision += 1
    await db.flush()
    return row
