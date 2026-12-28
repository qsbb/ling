"""Versioned, actor-owned voice references. Only the speech adapter sees the upstream ID."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.voice_calls import ImportVoice, SourceKind
from ling.infra.models import Persona, utcnow
from ling.infra.security import SecretBox, new_id
from ling.infra.voice_calls import CallVoiceVersion
from ling.models.bailian_call import ASR_MODEL, TTS_MODEL, BailianAudio, workspace
from ling.ports.config import EffectiveConfig, ProviderConfig
from ling.ports.model import ProviderKind
from ling.ports.speech import SpeechError, SpeechErrorKind
from ling.ports.voice_calls import CallVoice, UsageCollector
from ling.settings.service import ConfigService, ValidationIssue, published_dialogue_policy


def _unavailable(reason: str) -> SpeechError:
    return SpeechError(SpeechErrorKind.not_configured, reason)


def provider_for(snapshot: EffectiveConfig, pid: str) -> ProviderConfig:
    provider = snapshot.providers.get(pid)
    if (
        not provider
        or provider.kind != ProviderKind.dashscope_call
        or not snapshot.is_usable(pid, TTS_MODEL)
    ):
        raise _unavailable("请先在模型设置发布可用的百炼实时通话连接")
    workspace(provider.base_url)
    return provider


def check_version(
    version: CallVoiceVersion, snapshot: EffectiveConfig, *, preview: bool
) -> ProviderConfig:
    if version.revoked_at:
        raise _unavailable("这副声线已停用，请选择其他声线")
    if not preview and version.previewed_at is None:
        raise _unavailable("这副声线还没有完成试听")
    provider = provider_for(snapshot, version.provider_id)
    if workspace(provider.base_url) != version.workspace or version.target_model != TTS_MODEL:
        raise _unavailable("工作空间或合成模型已更换，请重新导入声线")
    return provider


async def binding_issues(
    db: AsyncSession,
    actor_id: str,
    mapping: object,
    providers: dict,
) -> list[ValidationIssue]:
    key = "dialogue.call_voices"
    if not isinstance(mapping, dict) or any(
        not isinstance(k, str)
        or not 0 < len(k) <= 64
        or not isinstance(v, str)
        or not 0 < len(v) <= 64
        for k, v in mapping.items()
    ):
        return [ValidationIssue(key, "请选择人设和已试听的通话声线")]
    if not mapping:
        return []
    issues = []
    current = (await published_dialogue_policy(db)).call_voices
    versions = {
        v.id: v
        for v in await db.scalars(
            select(CallVoiceVersion).where(
                CallVoiceVersion.id.in_(set(mapping.values())),
                CallVoiceVersion.actor_id == actor_id,
            )
        )
    }
    personas = set(await db.scalars(select(Persona.id).where(Persona.id.in_(set(mapping)))))
    for persona, ref in mapping.items():
        version = versions.get(ref)
        # An old unavailable binding must not prevent unrelated edits, including disabling
        # a provider. The call itself always checks the live revocation record.
        severity = "warning" if current.get(persona) == ref else "error"
        if persona not in personas or not version or version.revoked_at or not version.previewed_at:
            issues.append(ValidationIssue(key, "人设不存在或声线未完成试听、已停用", severity))
            continue
        cfg = providers.get(version.provider_id) or {}
        try:
            same = workspace(cfg.get("base_url")) == version.workspace
        except SpeechError:
            same = False
        if (
            not same
            or version.target_model != TTS_MODEL
            or cfg.get("kind") != ProviderKind.dashscope_call
            or not cfg.get("enabled", True)
            or not cfg.get("has_secret")
            or any(
                isinstance(model, dict)
                and model.get("model_id") == TTS_MODEL
                and not model.get("enabled", True)
                for model in cfg.get("models") or []
            )
        ):
            issues.append(
                ValidationIssue(key, "通话连接已停用、缺少密钥或工作空间已更换", severity)
            )
    return issues


async def get_version(
    db: AsyncSession, actor: str, ref: str, *, lock: bool = False
) -> CallVoiceVersion:
    row = await db.get(CallVoiceVersion, ref, with_for_update=lock, populate_existing=True)
    if not row or row.actor_id != actor:
        raise _unavailable("未找到可用的通话声线")
    return row


@dataclass(frozen=True)
class VoiceAccess:
    version: CallVoiceVersion
    provider: ProviderConfig
    key: str = field(repr=False)
    voice: CallVoice = field(repr=False)

    def audio(self, usage: UsageCollector | None = None) -> BailianAudio:
        return BailianAudio(
            provider_id=self.provider.provider_id,
            base_url=self.provider.base_url or "",
            api_key=self.key,
            voice=self.voice,
            timeout_seconds=self.provider.timeout_seconds,
            usage=usage,
        )


async def resolve_voice(
    config: ConfigService,
    box: SecretBox,
    snapshot: EffectiveConfig,
    version: CallVoiceVersion,
    *,
    preview: bool = False,
    mic: bool = False,
) -> VoiceAccess:
    provider = check_version(version, snapshot, preview=preview)
    if mic and not snapshot.is_usable(provider.provider_id, ASR_MODEL):
        raise _unavailable("识别模型已关闭，可以改用键盘输入")
    key = await config.read_secret(provider.provider_id)
    if not key:
        raise _unavailable("请先保存此通话连接的密钥")
    try:
        voice_id = box.decrypt(version.sealed_voice_id)
    except Exception:
        raise _unavailable("声线资料无法读取，请重新导入") from None
    return VoiceAccess(
        version, provider, key, CallVoice(voice_id, cast(SourceKind, version.source_kind))
    )


async def import_voice(
    db: AsyncSession,
    config: ConfigService,
    box: SecretBox,
    actor: str,
    owner: str,
    request: ImportVoice,
) -> CallVoiceVersion:
    provider = provider_for(await config.effective(), request.provider_id)
    key = await config.read_secret(provider.provider_id)
    if not key:
        raise _unavailable("请先保存此通话连接的密钥")
    if request.source_kind != "system" and request.voice_id in request.alias:
        raise _unavailable("请为声线另取一个本地名称，避免在设备上展示上游 ID")
    row = CallVoiceVersion(
        id=new_id("cv"),
        actor_id=actor,
        provider_id=provider.provider_id,
        workspace=workspace(provider.base_url),
        target_model=TTS_MODEL,
        source_kind=request.source_kind,
        alias=request.alias,
        sealed_voice_id=box.encrypt(request.voice_id),
        authorized_by=owner,
        created_at=utcnow(),
    )
    access = VoiceAccess(row, provider, key, CallVoice(request.voice_id, request.source_kind))
    row.verified_revision = await access.audio().verify()
    db.add(row)
    await db.flush()
    return row
