"""Exercise the configured voice and the original, authorized media reader."""

from __future__ import annotations

import asyncio
import base64
from functools import partial

from ling.capabilities.channels import connector_for_instance
from ling.capabilities.voice_reply import VoiceReplyService
from ling.domains.media.describe import (
    SOURCE_BUSINESS,
    VIDEO_PROFILE,
    MediaDescribeError,
    MediaDescriber,
)
from ling.domains.media.service import MediaEvidenceService
from ling.domains.media.video import short_ref_for
from ling.domains.media.watch import VideoWatchService, video_quota_denial
from ling.domains.speech.audio_input import MAX_INPUT_BYTES, prepare_audio
from ling.domains.speech.orchestration import SpeechOrchestrator
from ling.infra.db import session_scope
from ling.infra.models import Window
from ling.kernel.qq_voice_open import listen_to_voice
from ling.ports.speech import TtsRequest
from ling.settings.window_policy import runtime_window_snapshot

from .catalog import PHRASE, targets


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
        speech = SpeechOrchestrator(db, tts=voice.provider, media=service.media)
        try:
            async with service._provider_scope(job), asyncio.timeout(90):
                run.called = True
                _, data, _ = await speech._collect(
                    TtsRequest(voice.model_id, PHRASE, voice.voice, "wav"), voice.voice
                )
            run.steps.append("已收到完整音频流")
            decoded = await prepare_audio(data)
        except TimeoutError:
            job.state = "uncertain"
            return run.result("unknown", "合成超时，计费结果未知")
        except Exception:
            job.state = "failed"
            return run.result("failed", "未取得完整可解码的语音")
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


async def describe(app, settings, config, run):

    t = run.target

    async def visible():
        return t in (await targets(settings, run.feature))[run.feature]

    async with session_scope() as db:
        window = await db.get(Window, t.window)
        if (
            not window
            or window.archived
            or window.subject_id != t.subject
            or window.actor_id != settings.actor_id
        ):
            return run.block("原窗口已不可用")
        media = MediaEvidenceService(db, actor_id=settings.actor_id)
        evidence = await media.get(t.attachment, window_id=t.window, require_authorization=True)
        if evidence is None:
            return run.block("材料过期或授权已改变")
        instance = window.trusted_instance_key
        connector = connector_for_instance(app, *instance) if instance else None
        fetch = app.state.make_media_fetcher(
            connector,
            media_root=settings.data_dir / "media",
            max_bytes=MAX_INPUT_BYTES if run.feature == "asr" else settings.max_body_bytes,
        )
        run.steps.append("已核对原始媒体及所属会话")
        if run.feature == "asr":
            effective = (await runtime_window_snapshot(config, window.id)).config
            run.called = True
            state, text = await listen_to_voice(
                db,
                window=window,
                evidence=evidence,
                author=t.subject,
                message_id=t.source,
                fetch=fetch,
                visible=visible,
                config=effective,
                secret_box=app.state.secret_box,
                timezone=settings.user_timezone,
                request_key=run.id,
            )
            if state != "readable":
                return run.block(
                    {
                        "busy": "该窗口正在转写",
                        "quota": "今日转写额度已用完",
                        "no_speech": "没有可识别的语音",
                        "unavailable": "材料已不可用",
                    }.get(state, "请检查文件转写服务与授权")
                )
            label = "转写结果"
        else:
            reader = MediaDescriber(
                service=media,
                fetch_media=fetch,
                router=app.state.router,
                config_reader=config,
                before_io=db.commit,
            )
            if evidence.description is not None:
                run.show("已有描述", evidence.description)
                return run.result("missed", "命中已有描述，本次没有调用模型。请选择未读材料")
            run.called = True
            try:
                if run.feature == "video":
                    watch = VideoWatchService(
                        db,
                        actor_id=settings.actor_id,
                        describer=reader,
                        enforce_slot=True,
                        quota_denial=partial(
                            video_quota_denial,
                            config_reader=config,
                            quota=app.state.router.quota,
                            profile=VIDEO_PROFILE,
                        ),
                    )
                    seen = await watch.watch(window_id=t.window, refs=[short_ref_for(t.attachment)])
                    if seen.denied_kind in {"missing", "busy", "quota"}:
                        return run.block(seen.skipped or "当前视频无法读取")
                    if not seen.ok or seen.evidence_ids != [t.attachment]:
                        return run.result("failed", "未取得选定视频的画面描述")
                    if not seen.reads:
                        return run.result("missed", "本次使用已有描述，没有重新读取视频")
                    label, text = "视频理解结果", seen.observed
                else:
                    label, text = "图片理解结果", await reader.describe_one(evidence)
            except MediaDescribeError as exc:
                if exc.source == SOURCE_BUSINESS or exc.is_config_failure:
                    return run.block("材料已不可读或未配置可用的模型")
                return run.result("failed", "媒体读取或模型描述失败")
        if not await visible():
            return run.block("材料可见范围已变化")
        run.show(label, text)
        return run.result("ok" if text else "failed", label if text else "未取得有效内容")
