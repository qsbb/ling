"""Exercise the configured voice and bundled media without reading private messages."""
from __future__ import annotations

import asyncio
import base64
import shutil
from importlib.resources import files

from ling.capabilities.voice_reply import VoiceReplyService
from ling.domains.media import slot
from ling.domains.media.describe import (
    VIDEO_PROFILE,
    VISION_PROFILE,
    MediaDescribeError,
    VisualReader,
)
from ling.domains.media.routing import use_dialogue_original
from ling.domains.media.video import FFMPEG_TIMEOUT, VideoReadError
from ling.domains.media.watch import video_quota_denial
from ling.domains.speech.asr_providers import build_asr_provider
from ling.domains.speech.audio_input import prepare_audio
from ling.domains.speech.orchestration import SpeechOrchestrator, SynthesisClaimLost
from ling.infra.db import session_scope
from ling.kernel.qq_voice_open import transcribe_once
from ling.ports.model import ModelError, ModelErrorKind
from ling.ports.speech import SpeechError, SpeechErrorKind, TtsRequest
from ling.settings.user_preferences import load_video_mode
from ling.settings.window_policy import FixedConfigReader

from .catalog import PHRASE
from .run import failure_reason

SAMPLES = {"vision": "box.png", "video": "box.mp4", "asr": "hello.wav"}


async def synthesize(settings, config, run):
    async with session_scope() as db:
        service = VoiceReplyService(db, settings=settings)
        voice = await service.prepare(await config.effective(), secret_reader=config.read_secret)
        if not voice:
            return run.block("请先在语音设置中配置可用的合成服务和角色音色")
        job = await service.reserve_characters(prepared=voice, script=PHRASE, message_id=run.id)
        if job is None:
            return run.block("今日合成字符额度不足")
        run.steps.append(f"音色已就绪 · {voice.provider_id} / {voice.model_id}")
        speech = SpeechOrchestrator(
            db, tts=voice.provider, media=service.media, request_policy=voice.request_policy,
        )
        try:
            async with service._provider_scope(job):
                run.called = True
                _, data, _ = await speech._collect(
                    TtsRequest(voice.model_id, PHRASE, voice.voice, "wav"), voice.voice
                )
            run.steps.append("已收到完整音频流")
            decoded = await prepare_audio(data)
        except SynthesisClaimLost as lost:
            if isinstance(lost.__context__, asyncio.CancelledError):
                raise lost.__context__ from None
            return run.result("unknown", "语音合成任务已由其他进程接管，未确认完成")
        except Exception as exc:
            if isinstance(exc, TimeoutError) or getattr(exc, "kind", None) == SpeechErrorKind.timeout:
                job.state = "uncertain"
                return run.result("unknown", "合成超时，计费结果未知")
            job.state = "failed"
            return run.result("failed", failure_reason(exc, stage="语音合成或解码"))
        if decoded.silent:
            job.state = "failed"
            return run.result("failed", "返回的音频全程静音")
        job.state = "ready"
        run.steps.append("音频已解码，未发送到任何会话")
        return run.result(
            "ok",
            f"合成完成 · {decoded.duration_seconds:.2f} 秒",
            audio="data:audio/wav;base64," + base64.b64encode(decoded.audio.content).decode(),
        )


async def _transcribe(settings, config, effective, run, data):
    binding = await build_asr_provider(effective, secret_reader=config.read_secret)
    if not binding.ok:
        return run.block(binding.reason)
    if not binding.capabilities.file_transcription or "realtime" in binding.model_id.lower():
        return run.block("当前语音识别使用文件接口，请选择支持文件转写的型号")
    try:
        prepared = await prepare_audio(data)
    except SpeechError as exc:
        if exc.kind == SpeechErrorKind.not_configured:
            return run.block("运行环境缺少 ffmpeg，无法解码内置语音")
        return run.block("内置语音解码失败，尚未调用模型")
    if prepared.silent:
        return run.block("内置语音为静音，尚未调用模型")
    state, text = await transcribe_once(
        binding, prepared, config=effective, timezone=settings.user_timezone,
        actor=settings.actor_id, author=run.subject_id, scope=run.id,
        fingerprint=SAMPLES["asr"], message_id=None, request_key=run.id, still_visible=None,
    )
    if state == "quota":
        return run.block("今日转写额度不足，尚未调用模型")
    if state == "busy":
        return run.block("语音转写任务已满，请稍后重试")
    if state != "readable" or not text:
        return run.result("failed", "语音识别未返回可用文本")
    return run.result("ok", "通过")


class _VideoSlotLost(Exception):
    pass


async def _video(reader, settings, snapshot, router, run, data):
    denial = await video_quota_denial(config_reader=snapshot, quota=router.quota, profile=VIDEO_PROFILE)
    if denial:
        return run.block(denial)
    # Duration probe and frame extraction each have their own decoder deadline.
    lease = slot.model_lease_seconds(snapshot.config.model_lease(VIDEO_PROFILE), preparation=2 * FFMPEG_TIMEOUT)
    async with session_scope() as db:
        mode = await load_video_mode(db, subject_id=run.subject_id)
        result = await slot.acquire(
            db, kind=slot.KIND_VIDEO_WATCH, actor_id=settings.actor_id, window_id=run.id, lease_seconds=lease,
        )
        handle = result.handle
        if not handle:
            return run.block("视频处理正忙，请稍后重试" if result.busy else "当前无法取得视频处理权限")

    async def renew():
        async with session_scope() as db:
            if not await slot.renew(db, handle, lease_seconds=lease):
                raise _VideoSlotLost

    try:
        async with session_scope() as db:
            if not await slot.mark_active(db, handle):
                return run.block("视频处理权限已过期，请重试")
        await reader.read_video(data, "video/mp4", mode=mode, recheck=renew)
        async with session_scope() as db:
            if not await slot.fence_ok(db, handle):
                raise _VideoSlotLost
    except _VideoSlotLost:
        return run.result("unknown", "视频处理占用已失效，未确认本次结果")
    finally:
        async with session_scope() as db:
            await slot.release(db, handle)
    return run.result("ok", "通过")


async def _visual(router, settings, effective, run, data):
    video = run.feature == "video"
    original = use_dialogue_original(effective, "video" if video else "image")
    if original:
        effective = effective.for_speech("message:web")
        profile = "dialogue.fast"
    else:
        profile = VIDEO_PROFILE if video else VISION_PROFILE
    resolved = effective.resolve_profile(profile)
    if not resolved.usable:
        label = "Web 普通对话模型" if original else "视频理解" if video else "图片理解"
        return run.block(f"{label}不可用，{resolved.reason}")
    if effective.providers[resolved.provider_id].kind == "fake":
        return run.block("当前绑定的是模拟供应商，请选择真实模型")
    target, _ = router.resolve(effective, profile)
    snapshot = FixedConfigReader(effective)
    reader = VisualReader(router=router, config_reader=snapshot, profile=profile, target=target)
    if original:
        text = await reader.read_original(data, "video/mp4" if video else "image/png")
        if not text:
            return run.result("failed", "Web 对话模型未返回有效内容")
    elif video:
        return await _video(reader, settings, snapshot, router, run, data)
    else:
        await reader.read_image(data)
    return run.result("ok", "通过")


async def describe(app, settings, config, run):
    label = {"asr": "语音识别", "vision": "图片理解", "video": "视频理解"}[run.feature]
    try:
        data = files(__package__).joinpath("samples", SAMPLES[run.feature]).read_bytes()
    except OSError:
        return run.block(f"{label}的内置样本无法读取，请检查程序安装是否完整")
    if not data:
        return run.block(f"{label}的内置样本为空，尚未调用模型")
    effective = await config.effective()
    try:
        if run.feature == "asr":
            return await _transcribe(settings, config, effective, run, data)
        return await _visual(app.state.router, settings, effective, run, data)
    except TimeoutError:
        return run.result("unknown", f"{label}超时，未确认完成")
    except VideoReadError:
        if not shutil.which("ffmpeg"):
            return run.block("运行环境缺少 ffmpeg，无法抽取视频画面")
        return run.result("failed", "内置视频抽帧失败，未取得可提交的画面")
    except MediaDescribeError as exc:
        if exc.model_kind is None:
            return run.result("failed", f"{label}未取得完整有效的结果")
        if exc.model_kind == ModelErrorKind.timeout:
            return run.result("unknown", f"{label}请求超时，未确认完成")
        return run.result("failed", failure_reason(exc.__cause__ or exc.model_kind, stage=label))
    except (SpeechError, ModelError) as exc:
        if exc.kind in {SpeechErrorKind.timeout, ModelErrorKind.timeout}:
            return run.result("unknown", f"{label}请求超时，未确认完成")
        if exc.kind in {SpeechErrorKind.unintelligible, SpeechErrorKind.no_speech}:
            return run.result("failed", "语音识别未返回可用文本")
        return run.result("failed", failure_reason(exc, stage=label))
