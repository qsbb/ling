"""后台 worker：outbox 处理、悬空轮次恢复、承诺到期检查。

W0 只需要它存在且能安全空转（Compose 里有 worker 服务）。
W1/W2 会往 outbox 加 topic；本模块按 topic 注册 handler，未注册的 topic
保持 pending 并记录原因，绝不静默丢弃。

## 三种派发源（`tests/unit/test_worker_dispatch.py` 会强制对齐）

- `PERIODIC_JOBS`：进程内定时（`life.schedule` 每 60 秒扫 DB 到期边界）；
- `OUTBOX_TOPICS`：事件驱动（`schedule.outline` / `schedule.seam` /
  `schedule.refine` / `dream.generate` / `sleep.settle` 都由扫描在到期时投递）；
- `LEGACY_MANUAL_TOPICS`：**有意**只保留手工触发（`life.plan`：新时间轴
  接管后不再自动生成，见 `handle_life_plan` 的说明）。

## outbox 的事务边界

认领、执行、确认是三段：认领与确认各是一个短事务，**handler 在事务外跑**。
模型调用（大纲/细化/梦）因此不会把 `outbox_events` 的行锁和连接一起占住。
详见"outbox 事务边界"一节。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast

from sqlalchemy import select, update

from ling.capabilities.external_plugins_service import PLUGIN_COMPLETED_TOPIC
from ling.config import get_settings, warn_deprecated_env
from ling.contracts.v1 import CapabilityDescriptor, LightInteractionAction, ReplyTarget
from ling.domains.media.errors import MediaRefError
from ling.domains.media.jobs import MEDIA_READ_TOPIC, STICKER_TAG_TOPIC, WORK_VIDEO_TOPIC
from ling.domains.memory.extract import stream_memory_extract
from ling.domains.memory.group_jargon import GROUP_JARGON_TOPIC
from ling.infra.coordination import DANGLING_TURN_MINUTES
from ling.infra.db import dispose_engine, init_engine, session_scope
from ling.infra.models import OutboxEvent, Turn, utcnow
from ling.kernel import exchange_reflection, reflection
from ling.kernel import relationship_review as review
from ling.kernel.living_effects import (
    flush_effects,
    queue_confirmed,
    queue_deferred,
    queue_for_target,
    queue_statement,
)
from ling.kernel.living_receipts import default_onebot_origin
from ling.kernel.visibility import (
    GROUP_VISIBILITY,
    is_group_visibility,
    is_group_window_ref,
)
from ling.ops import diagnostics as diag
from ling.ops.worker_progress import MEDIA_CONSUMER_TOPICS
from ling.ports.channel import ChannelConnector, ChannelErrorKind, MediaFetchError
from ling.ports.config import allows_model_fallback

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ling.domains.media.assets import GeneratedMediaService
    from ling.domains.media.describe import MediaDescriber
    from ling.domains.speech.orchestration import SpeechOrchestrator
    from ling.infra.models import Window
    from ling.kernel.continuity_sharing import ContactContinuation
    from ling.models.router import ModelRouter
    from ling.ports.config import EffectiveConfig

    # `AudioInput` 只出现在 `_load_reference_audio` 的**返回注解**里（本文件
    # 用了 `from __future__ import annotations`，注解不求值）；构造它的地方在
    # 函数体内延迟导入，所以这里不需要在模块顶部真导入。
    from ling.ports.speech import AudioInput, ExpressionIntent, TtsVoice

# 音色参考素材的字节上限。**与 `models/mimo_tts.MAX_VOICE_BYTES` 同值**，
# 但不在模块顶部 import 它：那个模块只在真的要用 MiMo 时才该被拉进来
# （`_build` 里是延迟导入的）。这条断言放在 `tests/unit/test_speech_voice_config.py`
# 里盯着两边一致——两处各写一个数，迟早一边改了另一边没改。
MAX_VOICE_BYTES = 10 * 1024 * 1024

# 参考素材的容器 → codec。与 `domains/speech/providers.py` 的
# `_CODEC_BY_CONTAINER` 一致，但那张表是**合成产物**用的（producer 侧），
# 这里是**输入素材**用的：素材可能是 wav/mp3/flac/ogg/m4a，合成产物只有四种。
# 认不出的容器写 `unknown`，**不谎报一个看起来合理的编码**。
_VOICE_CODEC_BY_CONTAINER: dict[str, str] = {
    "wav": "pcm_s16le",
    "pcm": "pcm_s16le",
    "mp3": "mp3",
    "flac": "flac",
    "ogg": "opus",
    "opus": "opus",
    "m4a": "aac",
    "silk": "silk",
    "amr": "amr",
}

# 单条 outbox 事件的最多尝试次数。达到后转 "dead" 等人工重放，
# 不静默丢弃（注意：五次失败不等于记忆应该永久缺席）。
MAX_ATTEMPTS = 5
# 指数退避上限（秒）
MAX_BACKOFF_SECONDS = 300
# 本 worker 实例标识，写入 outbox.processed_by 便于多副本诊断
WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"
# A process may host two independent consumers. A successful poll in one is
# not evidence that the other is making progress.
_HEARTBEAT_INTERVAL = 120.0


def _poll_progress(loop: str, last: float | None) -> float:
    now = time.monotonic()
    if last is None or now - last >= _HEARTBEAT_INTERVAL:
        diag.record("service", "worker", "running", stage=loop)
        return now
    return last

# 用统一配置：worker 和 api 的日志格式、级别、第三方降噪必须一致，
# 否则一条链路在两个进程里长得不一样，对不起来。
from ling.logging_setup import emit_event, setup_logging  # noqa: E402

setup_logging(role="worker")
logger = logging.getLogger("ling.worker")

# worker 侧的密钥缓存与模型路由：Provider 构造需要**同步**读密钥，
# 而数据库是异步的，所以启动时预热一次，之后从内存取。
_SECRET_CACHE: dict[str, str] = {}
_MEMORY_ROUTER: ModelRouter | None = None
# 本进程加载到的配置修订号；变了就重载路由与密钥
_SECRET_CACHE_REVISION: int = -1


async def init_memory_router() -> bool:
    """启动时预热模型路由（供记忆提炼使用）。

    失败不致命：拿不到路由时提炼走正则降级，记忆不会完全停止生长。
    """
    global _MEMORY_ROUTER, _SECRET_CACHE_REVISION
    try:
        from ling.infra.security import SecretBox
        from ling.models.registry import ProviderRegistry
        from ling.models.router import ModelRouter
        from ling.settings.refresh import current_revision, refresh_secrets
        from ling.settings.service import ConfigService

        settings = get_settings()
        box = SecretBox(settings)
        # 用**已发布配置**而不是原始凭据表：按凭据表读的话，
        # 用户在设置里禁用的 provider，worker 仍会继续用。
        async with session_scope() as session:
            written = await refresh_secrets(
                session,
                cache=_SECRET_CACHE,
                box=box,
                persona_id=settings.persona_id,
                test_mode_default=settings.test_mode,
            )
            revision = await current_revision(session)
            # 已下线的 provider 从缓存里清掉，避免继续被当候选
            svc = ConfigService(
                session, box, test_mode_default=settings.test_mode,
                persona_id=settings.persona_id,
            )
            enabled = set((await svc.effective()).providers)
            for pid in list(_SECRET_CACHE):
                if pid not in enabled:
                    _SECRET_CACHE.pop(pid, None)
            # token 额度按**本地日**清零，与总览/勿扰用同一份时区解析
            # （DB 偏好 > LING_USER_TIMEZONE > Asia/Shanghai）。继续写死
            # `settings.user_timezone` 的话，用户在设置页填的时区对额度日界
            # 无效——"今天已用"会在本地凌晨前的某个时刻被清零。
            from ling.settings.user_preferences import (
                effective_user_timezone,
                owner_subject_id,
            )

            quota_timezone = await effective_user_timezone(
                session,
                subject_id=await owner_subject_id(session),
                env=settings.user_timezone,
            )
        # 记忆提炼走的是同一家供应商，也就该记同一份额度——否则 worker
        # 这边用的 token 不计数，用户在设置页看到的"今日已用"会偏小，
        # 而额度判断却在 api 进程里按那个偏小的数放行。
        from ling.infra.db import get_session_factory
        from ling.models.quota import TokenQuotaStore

        _MEMORY_ROUTER = ModelRouter(
            ProviderRegistry(lambda pid: _SECRET_CACHE.get(pid)),
            TokenQuotaStore(get_session_factory(), timezone=quota_timezone),
        )
        _SECRET_CACHE_REVISION = revision
        logger.info(
            "记忆提炼模型路由已就绪（%d 个凭据，配置 rev=%d）", written, revision
        )
        # **主动探一次出网**。凭据齐、路由就绪，不等于这个进程能连到模型：
        # 实测踩过 worker 只挂 `internal`（无外网）而 api 正常——所有模型
        # 调用静默失败、降级成正则，日志里只有一句"降级"，看起来毫无异常。
        # 这里在启动时把"连不上"喊出来，而不是等人几天后觉得"她怎么记不住事"。
        await _probe_provider_reachability()
        return True
    except Exception as exc:  # noqa: BLE001
        logger.info("模型路由预热失败，记忆提炼将走正则降级: %s", type(exc).__name__)
        _MEMORY_ROUTER = None
        return False


async def _published_config(session) -> EffectiveConfig | None:  # noqa: ANN001
    """现读已发布配置（worker 侧每次事务读一次，不跨事件缓存）。

    给**要按职责绑定装配 provider** 的路径用（目前是向量补算：它必须和
    检索侧用同一个嵌入模型，否则补出来的向量按 model_id 对不上、等于白跑）。
    与 ``published_memory_policy`` 同一条理由：worker 没有"轮次快照"可继承，
    发布后下一个事件就该生效。读失败按"没有任何绑定"处理——那时退回环境
    变量，而不是让整个事件失败。
    """
    try:
        from ling.infra.security import SecretBox
        from ling.settings.service import ConfigService

        settings = get_settings()
        return await ConfigService(
            session,
            SecretBox(settings),
            test_mode_default=settings.test_mode,
            persona_id=settings.persona_id,
        ).effective()
    except Exception as exc:  # noqa: BLE001 - 读不到配置就走环境变量
        logger.info("已发布配置读取失败，按未绑定处理: %s", type(exc).__name__)
        return None


# 槽位 → 实体类型。只有"可被反复提及的对象"才建实体；
# 偏好类（likes/dislikes）不建，否则实体会被"喝茶""咖啡"塞满。
_SLOT_ENTITY_KIND = {
    "has_pet": "pet",
    "family": "person",
    "ongoing_project": "project",
    "lives_in": "place",
    "works_at": "org",
}


async def _link_entity_for(
    session, *, memory_id: str, subject_id: str, slot: str, value: str, source_text: str,  # noqa: ANN001
) -> None:
    """Attach a fact's label to the exact record returned by propose."""
    kind = _SLOT_ENTITY_KIND.get(slot)
    if not kind or not value or value not in source_text:
        return
    from ling.domains.memory.entities import EntityService
    from ling.infra.models import MemoryRow

    memory = await session.get(MemoryRow, memory_id)
    if (
        memory is None or memory.subject_id != subject_id or memory.source_message_id is None
        or memory.archived_at is not None or memory.retracted or memory.value != value
    ):
        return
    entities = EntityService(session)
    entity = await entities.evidence_label(
        subject_id=subject_id, memory_id=memory.id, record_type="memory", name=value, kind=kind,
    )
    await entities.link(memory_id=memory.id, entity_id=entity.id)


async def _extract_candidates(
    *, user_text: str, actor_text: str, is_group: bool, dossier_labels: list[dict] | None = None,
    impression_choices: tuple[str, ...] = (),
    relationship: review.Reflection | None = None,
    collective: review.Reflection | None = None,
    role_material: str = "",
    joint_revision: int | None = None,
) -> list:
    """用模型提炼候选断言；模型不可用时退回正则。

    失败一律降级、不抛：提炼失败只意味着"这轮没长记忆"，
    不该让 outbox 事件反复重试。
    """
    from ling.domains.memory.extract import (
        build_prompt,
        fallback_candidates,
        parse_candidates,
    )

    router = _MEMORY_ROUTER
    if router is None:
        return fallback_candidates(user_text)
    try:
        from ling.infra.security import SecretBox
        from ling.ports.model import ChatMessageIn
        from ling.settings.service import ConfigService

        settings = get_settings()
        async with session_scope() as session:
            effective = await ConfigService(
                session,
                SecretBox(settings),
                test_mode_default=settings.test_mode,
                persona_id=settings.persona_id,
            ).effective()
            if relationship and (effective.reflection_mode != "follow" or effective.revision != joint_revision):
                relationship = collective = None
                impression_choices = ()
            messages = [
                ChatMessageIn(
                    role="user",
                    content=build_prompt(
                        user_text=user_text, actor_text=actor_text, is_group=is_group,
                        dossier_labels=dossier_labels, impression_choices=impression_choices,
                        relationship_instruction=relationship.instruction(collective, persona=role_material) if relationship else "",
                    ),
                )
            ]
            # **只用 `memory.extract` 一个职责**，不借主对话模型。
            #
            # 从前这里是"没绑专用模型就退回 dialogue.fast"。上了默认槽位之后
            # 这条路必须删掉：那是**跨角色回退**，界面会显示「记忆提炼 不可用」，
            # 实际却在跑主对话的模型——两边说的话不一样，用户永远查不出来。
            # 现在没配就是没有，走下面的正则降级，并在设置页说清丢了什么。
            #
            # 能不能提炼**不在这里判断**：`resolve_profile` 说了算，
            # 它把「显式 → 创作槽位 → 不可用」判完，路由再据此抛错。
            chunks: list[str] = []
            terminal = None
            valid_joint = True
            ended = False
            async for chunk, _outcome in router.stream(  # type: ignore[attr-defined]
                effective,
                profile="memory.extract",
                messages=messages,
                allow_fallback=not relationship and allows_model_fallback(effective, "memory.extract"),
            ):
                if relationship:
                    if (ended or _outcome.error is not None or _outcome.tool_call_proposed
                            or _outcome.fallback_used or chunk.is_tool_event()
                            or chunk.provider_call_id is not None or chunk.kind == "tool_call"
                            or (chunk.finish_reason and not chunk.done)):
                        valid_joint = False
                    ended = chunk.done
                if reason := getattr(chunk, "finish_reason", None):
                    terminal = reason
                if chunk.delta:
                    chunks.append(chunk.delta)
        # 模型明确给出空结果，说明"确实没有可记的"，不用正则硬凑
        raw = "".join(chunks)
        picks: list = parse_candidates(
            raw,
            dossier_count=len(dossier_labels or []) if terminal == "stop" else 0,
            impression_count=len(impression_choices) if terminal == "stop" and not is_group else 0,
        )
        if not valid_joint or not ended:
            return picks
        if relationship and terminal == "stop" and (revision := review.parse_reflection(raw)):
            picks.append(revision)
        if collective and terminal == "stop" and (revision := review.parse_reflection(raw, group=True)):
            picks.append(revision)
        return picks
    except Exception as exc:  # noqa: BLE001 - 提炼失败不能影响主流程
        # **只记异常类型是不够的**：`ModelError` 有十几种原因（超时、限流、
        # 密钥无效、职责没绑…），类型名一律是 "ModelError"，光看它没法排查。
        # 这里记确定性分类（kind）与是否可重试——它们不含正文，可以安全落日志。
        kind = getattr(getattr(exc, "kind", None), "value", "") or type(exc).__name__
        emit_event(
            logger,
            logging.WARNING,
            event_name="memory_extract_degraded",
            message="模型提炼不可用，已降级为正则",
            attributes={
                "error_kind": kind,
                "retriable": bool(getattr(exc, "retriable", False)),
                # 字段名避开 SENSITIVE_KEYS 里的 "profile"：那个词是为
                # 用户画像设的，模型职责名不该被一起打码
                "model_profile": "memory.extract",
            },
        )
        return fallback_candidates(user_text)


async def _probe_provider_reachability() -> None:
    """探测本进程能否连到已绑定的模型供应商。

    只做 TCP 连接（不发业务请求）：目的是区分"配置错了"和"这个进程压根
    出不了网"。连不上就报 WARNING 并指明 host——这类故障不会让进程退出，
    只会让能力悄悄变差，所以必须显式喊出来。
    """
    import socket
    from urllib.parse import urlparse

    try:
        settings = get_settings()
        from ling.infra.security import SecretBox
        from ling.settings.service import ConfigService

        async with session_scope() as session:
            effective = await ConfigService(
                session,
                SecretBox(settings),
                test_mode_default=settings.test_mode,
                persona_id=settings.persona_id,
            ).effective()
            targets = {
                (getattr(p, "base_url", None) or "")
                for p in effective.providers.values()
            }
    except Exception as exc:  # noqa: BLE001 - 探测本身失败不该影响启动
        logger.info("供应商可达性探测跳过: %s", type(exc).__name__)
        return


    for base_url in sorted(t for t in targets if t):
        parsed = urlparse(base_url)
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if not host:
            continue
        try:
            with socket.create_connection((host, port), timeout=3):
                pass
        except OSError as exc:
            emit_event(
                logger,
                logging.WARNING,
                event_name="worker_provider_unreachable",
                message="worker 连不上模型供应商：本进程可能没有出网",
                attributes={
                    "host": host,
                    "port": port,
                    "error_type": type(exc).__name__,
                    # 给出可执行方向，而不是让人去猜
                    "hint": "检查该容器是否同时接入了可出网网络（compose networks）",
                },
            )
            continue
        logger.info("供应商可达：%s:%d", host, port)


Handler = Callable[[dict], Awaitable[None]]
_Handler = TypeVar("_Handler", bound=Handler)

HANDLERS: dict[str, Handler] = {}


def handler(topic: str) -> Callable[[_Handler], _Handler]:
    def register(fn: _Handler) -> _Handler:
        if topic in HANDLERS and HANDLERS[topic] is not fn:
            raise ValueError(f"重复注册后台任务 {topic}")
        HANDLERS[topic] = fn
        return fn

    return register


@handler(PLUGIN_COMPLETED_TOPIC)
async def handle_plugin_completed(payload: dict) -> None:
    from ling.capabilities.external_plugins_service import deliver_completed_event

    await deliver_completed_event(payload)


@handler("livestream.speech")
async def handle_livestream_speech(payload: dict) -> None:
    from ling.kernel.live.speech import build_speech

    await build_speech(
        get_settings(), _MEMORY_ROUTER,
        session_id=payload["session_id"], speech_id=payload["speech_id"],
    )


@handler("livestream.decide")
async def handle_livestream_decide(payload: dict) -> None:
    from ling.kernel.live.autonomy import consider_start

    await consider_start(get_settings(), _MEMORY_ROUTER, **payload)


async def wait_for_schema(*, attempts: int = 60, interval: float = 2.0) -> bool:
    """等 schema 就绪。

    api 容器负责建表/迁移；worker 可能在表还没建好时启动。
    这里显式等待而不是让恢复逻辑抛 UndefinedTableError。
    """
    from sqlalchemy import text

    for attempt in range(attempts):
        try:
            async with session_scope() as session:
                await session.execute(text("SELECT 1 FROM turns LIMIT 1"))
            return True
        except Exception as exc:  # noqa: BLE001 - 表不存在等都属于未就绪
            if attempt % 5 == 0:
                logger.info("等待数据库 schema 就绪（%d/%d）: %s", attempt, attempts, str(exc)[:80])
            await asyncio.sleep(interval)
    return False


@handler("memory.shared_arrangement")
async def handle_shared_arrangement(payload: dict) -> None:
    from ling.domains.memory.shared_events import Contribution, record_contribution
    from ling.settings.service import published_memory_policy

    if payload.get("purged"):
        return
    async with session_scope() as session:
        if (await published_memory_policy(session)).shared_events == "off":
            return
        await record_contribution(
            session,
            message_id=payload["message_id"], previous_id=payload.get("previous_id"),
            subject_id=payload["subject_id"], connector_instance=payload["connector_instance"],
            account_ref=payload["account_ref"], contribution=Contribution(**payload["contribution"]),
        )


@handler(GROUP_JARGON_TOPIC)
async def handle_group_jargon(payload: dict) -> None:
    from ling.domains.memory.group_jargon import extract_group_jargon
    from ling.infra.security import SecretBox
    from ling.settings.service import ConfigService

    router = _MEMORY_ROUTER
    if router is None:
        raise RuntimeError("群词汇提炼模型路由未就绪")
    settings = get_settings()
    async with session_scope() as session:
        effective = await ConfigService(
            session, SecretBox(settings), test_mode_default=settings.test_mode,
            persona_id=settings.persona_id,
        ).effective()
    if not effective.resolve_profile("memory.extract").usable:
        return

    async def generate(prompt: str, source: str) -> str:
        return await stream_memory_extract(router, effective, prompt, source)

    await extract_group_jargon(
        group_id=payload["group_id"], window_id=payload["window_id"],
        bucket=payload["bucket"], slice_id=payload["slice_id"], generate=generate,
    )


@handler(exchange_reflection.TOPIC)
async def handle_exchange_reflection(payload: dict) -> None:
    if lease := reflection.active_lease.get():
        await exchange_reflection.run(get_settings(), _MEMORY_ROUTER, payload, _connector_for_window, lease)


@handler("living.project")
async def handle_living_effects(payload: dict) -> None:
    from ling.kernel.living_effects import project_effects

    if not payload.get("purged"):
        await project_effects(payload["effect_id"], data_dir=get_settings().data_dir, claimed=True)


@handler("memory.gist.refresh")
async def handle_memory_gist(payload: dict) -> None:
    from ling.kernel.gist_refresh import run

    await run(payload, _MEMORY_ROUTER, _config_reader, connector_for_window=_connector_for_window)


@handler("memory.extract")
async def handle_memory_extract(payload: dict) -> None:
    """从一轮已完成对话中提取记忆（设计文档 §8.1 memory.extract 职责）。

    设计（取方案 b）：
    - 权威输入落库时在**同一事务**登记 outbox 任务
    - worker 异步提取，主回复不被阻塞
    - 提取失败只是"暂缓写长期记忆"，原始事件不丢，可重放

    一次提炼可同时选择有依据的用户陈述与角色表达过的相处感受。
    后者作为窗口私有的原句保存，不更新关系分数。
    """
    from sqlalchemy import and_, or_, select

    from ling.contracts.v1 import Origin, Visibility
    from ling.domains.conversation.service import completed_actor_message
    from ling.domains.memory.service import ACTOR_IMPRESSION_SLOT, MemoryService
    from ling.infra.models import Message, Subject, Turn, Window

    subject_id = payload.get("subject_id")
    window_id = payload.get("window_id")
    turn_id = payload.get("turn_id")
    user_text = str(payload.get("user_text") or "")
    actor_text = str(payload.get("actor_text") or "")
    needs_receipt = bool(payload.get("read_confirmed_reply"))
    poll_id = payload.get("poll_target_message_id")

    group_sources: frozenset[str] = frozenset()

    def usable_reply():
        completed = completed_actor_message(group_sources=group_sources)
        return completed & Message.delivery_confirmed_at.is_not(None) if needs_receipt else completed

    # 来源作用域必须跟随产生它的窗口，不能固定写 subject_private：
    # 群里说的话固定写成私聊事实，就是跨受众泄漏（此前实现的问题）。
    source_visibility = str(payload.get("source_visibility") or "subject_private")
    # 群聊判定**从 source_visibility 派生**，不读 payload 里并不存在的 is_group。
    #
    # 生产者（kernel/turn.py 的 memory.extract 入队处）只写 source_visibility，
    # 从来没有 is_group，于是原来的 `bool(payload.get("is_group"))` 恒为 False：
    # 群聊里提炼出 boundary/health/family/birthday 本该被闸门拒绝，
    # 实际全部沉淀成了长期记忆，群聊提示词里的附加约束也永不追加。
    #
    # 以 source_visibility 作唯一真源：它本来就由 window_row.visibility 派生，
    # 而"群聊"的定义就是 group_scope，两者不可能互相矛盾，也不需要第二处
    # 生产者同步维护。显式的 is_group 若将来出现，只允许它**追加**群聊语义
    # （fail-closed）：任何一方说"这是群聊"，就按群聊处理。
    # 判据收敛到 `kernel/visibility.py` 的**唯一实现**。
    #
    # 保留 `payload.get("is_group")` 的**追加**语义（fail-closed）：生产者目前
    # 不写这个字段，但「任何一方说这是群聊，就按群聊处理」是安全的一侧——
    # 群聊语义会收紧行为（闸门拒绝某些提炼、记忆限本群），多收紧不会泄漏。
    # 反过来漏判才是那次事故的形态。
    is_group = is_group_visibility(source_visibility) or bool(payload.get("is_group"))
    if not (subject_id and window_id and turn_id):
        logger.warning("memory.extract 缺少必要字段，跳过")
        return

    statement_id: str | None = None
    async with session_scope() as session:
        # 策略**现读**已发布修订：每个 outbox 事件一次事务，没有轮次快照可继承。
        # 不传的话写入的留期一律落回列默认 365，设置页的 max_retention_days
        # 永远不生效（本任务修的就是这条断链）。
        # **写库前的遗忘栅栏**：这条事件入队之后，用户可能已经从后台点了
        # "删除我的记忆"。代次不一致就静默作废——不是失败，是预期行为，
        # 所以只记一条 debug 日志、正常确认事件，不重试。
        from ling.domains.memory.purge import claim_still_valid
        from ling.settings.service import published_memory_policy

        if not await claim_still_valid(session):
            logger.info(
                "memory.extract 作废：入队后发生过遗忘请求 turn=%s", turn_id
            )
            return

        service = MemoryService(session, policy=await published_memory_policy(session))
        source_ids = [f"turn:{turn_id}"]
        source = None
        window = None

        async def review_sources() -> frozenset[str]:
            if not is_group or window is None or service.policy.shared_events != "enabled":
                return frozenset()
            from ling.kernel.group_history import verified_history

            connector = await _connector_for_window(window)
            access = await verified_history(
                session, window=window, window_ref=window.platform_reference,
                connector=connector, policy=service.policy,
            )
            return access.source_ids if access else frozenset()

        source_turn = await session.get(Turn, turn_id)
        if poll_id and (not is_group or not needs_receipt or source_turn is None):
            return
        if source_turn is not None:
            if source_turn.window_id != window_id:
                return
            window = await session.get(Window, window_id)
            if window is None or window.visibility != source_visibility:
                return
            if not is_group and window.channel != "web":
                needs_receipt = True
            sender_match = Message.sender_subject_id == subject_id
            if not is_group and window.subject_id == subject_id:
                sender_match = or_(
                    sender_match, and_(Message.sender_subject_id.is_(None), Message.role == "user"),
                )
            sources = select(Message).where(
                Message.turn_id == turn_id, Message.window_id == window_id, Message.role == "user",
                sender_match, Message.retracted_at.is_(None), Message.memory_hidden_at.is_(None),
                Message.recalled_at.is_(None),
            )
            if poll_id:
                from ling.domains.attention.exchange import poll_reply_source
                from ling.kernel.onebot_group_pilot import current_worker_source

                if await poll_reply_source(session, turn_id=turn_id) != poll_id:
                    return
                source = await review.poll_source(
                    session, window_id=window_id, subject_id=subject_id, message_id=poll_id,
                )
                if source is None or not await current_worker_source(session, window, poll_id):
                    return
            else:
                matches = list(await session.scalars(sources.limit(2)))
                if len(matches) > 1:
                    matches = list(await session.scalars(sources.where(Message.text == user_text).limit(2)))
                if len(matches) != 1:
                    logger.info("memory.extract 需要唯一有效的原始用户消息 turn=%s", turn_id)
                    return
                source = matches[0]
            source_ids.append(f"message:{source.id}")
            group_sources = await review_sources()
            if needs_receipt and is_group:
                actor_text = await session.scalar(select(Message.text).where(
                    Message.turn_id == turn_id, Message.window_id == window_id,
                    usable_reply(),
                ).order_by(Message.sequence.desc()).limit(1)) or ""
            if poll_id and not actor_text:
                return
            from ling.domains.memory.experience import has_forward_preview

            # The inbound display preview contains other people's words, not
            # durable statements by the person who happened to share the card.
            if await has_forward_preview(session, window, source):
                return

        # 断言记忆：**模型提炼 + 代码闸门**。
        # 旧实现只匹配「我叫/我喜欢/我住在」三个正则，参照稿明确记录过这条路线的
        # 失败：「我一累就咬后槽牙」「我妈忌日是十一月三号」这类细节全部落空，
        # 且落空后没有兜底。现在交给模型提炼，正则只作为模型不可用时的降级路径。
        #
        # **提炼必须排在所有写入之前**（原实现先写情节、再提炼）：情节一旦先落库，
        # 慢提炼期间的遗忘请求就只能在第二次栅栏处 return——而那时情节已经在
        # 事务里了，它会被一起提交。表现是"删完记忆之后库里又多了一条情节"。
        # 顺序调过来之后，两道栅栏之间**没有任何写入**，作废才是真的作废。
        from ling.contracts.v1 import MemoryProposal
        from ling.domains.identity import organizer
        from ling.domains.memory.entities import EntityService
        from ling.domains.memory.extract import (
            MAX_CANDIDATES,
            Candidate,
            ImpressionPick,
            ObjectMention,
            expressed_impressions,
            fact_operation,
            gate,
        )
        from ling.infra.models import MemoryEpisode
        from ling.ports.memory_extract import DossierPick

        dossier = (
            await organizer.prepare(
                session, window.actor_id, subject_id, source, completed_reply=usable_reply,
            )
            if source is not None and window is not None and not is_group else None
        )
        source_text = source.text if source is not None else user_text
        reply_id = None
        reply = None
        choices: tuple[str, ...] = ()
        if source is not None and window is not None and not is_group:
            # IM 只能读取确认送达的原话。Web 直接使用完成轮的最终回复。
            replies = list(await session.scalars(select(Message).where(
                Message.turn_id == turn_id, Message.window_id == window_id, usable_reply(),
            ).limit(2)))
            reply = replies[0] if len(replies) == 1 else None
            actor_text = ""
            if reply is not None:
                actor_text = reply.text
                if (
                    source_visibility in {"subject_private", "window_private"} and window.subject_id == subject_id
                    and not source.context_sources and not reply.context_sources
                ):
                    reply_id = reply.id
                    choices = expressed_impressions(actor_text)
        options: dict[str, Any] = {}
        dossier_digest = ""
        if dossier and dossier.choices and dossier.reply.text == actor_text:
            options["dossier_labels"] = [{"field": c.field, "value": c.value} for c in dossier.choices]
            dossier_digest = dossier.digest()
        from ling.models.call_evidence import track_calls

        cfg = await _config_reader(session).effective()
        lease = reflection.active_lease.get()
        can_review = bool(
            source_turn and cfg.reflection_mode in {"follow", "explicit"}
            and (lease is None or await lease.valid(session, topic="memory.extract", lock=False))
            and await reflection.matches_attempt(session, source_turn, cfg)
        )
        previous_view = None
        group_view = None
        review_persona = None
        review_reply_id = None
        if (
            can_review and source is not None and window is not None and actor_text and not source.context_sources
            and is_group == is_group_visibility(window.visibility) and not source.recovery_record_only
        ):
            # Only an observed reply to this speaker is evidence.
            if is_group:
                exchange = list(await session.scalars(select(Message).where(
                    Message.turn_id == turn_id, Message.window_id == window_id,
                    Message.text == actor_text, usable_reply(),
                ).limit(2)))
                if len(exchange) == 1:
                    review_reply_id = exchange[0].id
            elif reply is not None:
                review_reply_id = reply.id
            if review_reply_id and source_turn is not None and (not is_group or poll_id or source.id in group_sources):
                from ling.infra.models import ConversationAttemptSnapshot

                # Use the persona that actually participated, including per-session overrides.
                attempt = await session.get(ConversationAttemptSnapshot, (turn_id, source_turn.attempt))
                if attempt is not None:
                    review_persona = attempt.persona_id or ""
                previous_view = await review.current(
                    session, window=window, subject_id=subject_id, policy=service.policy,
                    group_sources=group_sources, persona_id=review_persona, local=bool(poll_id),
                )
                if previous_view:
                    if is_group:
                        group_view = await review.current(
                            session, window=window, subject_id=subject_id, policy=service.policy,
                            group_sources=group_sources, persona_id=review_persona,
                            group=True, local=bool(poll_id),
                        )
                    if cfg.reflection_mode == "follow":
                        options["relationship"] = previous_view
                        options["joint_revision"] = cfg.revision
                        options["role_material"] = await reflection.reflection_persona(
                            session, review_persona if review_persona is not None else window.persona_id,
                            group=is_group,
                        )
                        if group_view:
                            options["collective"] = group_view
        joint = "relationship" in options
        if not joint:
            choices = ()
        if len(choices) > 1:
            options["impression_choices"] = choices
        async with track_calls("memory.reflect" if joint else "memory.extract", turn_id):
            candidates = await _extract_candidates(
                user_text=source_text, actor_text=actor_text, is_group=is_group, **options,
            )
        revisions = [c for c in candidates if joint and isinstance(c, review.Revision)]
        if revisions and previous_view and is_group:
            initial_sources = group_sources
            group_sources = await review_sources()
            if source and source.id in initial_sources and source.id not in group_sources:
                revisions = []
        # **第二次栅栏**：模型提炼是慢操作（可能几十秒）。前面那次检查之后
        # 用户完全可能已经点了删除——不在这里再确认一次，提炼结果就会在
        # 删除之后写回去，等于删除失败。这是"边删边写"最真实的窗口。
        subjects = review.contributors(subject_id, previous_view, group_view) if revisions else [subject_id]
        await session.execute(
            select(Subject.id).where(Subject.id.in_(subjects)).order_by(Subject.id).with_for_update()
        )
        if source is not None:
            source = await session.get(Message, source.id, populate_existing=True, with_for_update=True)
            if (
                source is None or source.text != source_text or source.retracted_at is not None
                or source.memory_hidden_at is not None or source.recalled_at is not None
            ):
                return
        if not await claim_still_valid(session):
            logger.info(
                "memory.extract 作废：模型提炼期间发生过遗忘请求 turn=%s", turn_id
            )
            return

        record_private_statement = False
        if can_review and previous_view and source is not None and window is not None and review_reply_id:
            from ling.settings.window_policy import lock_dialogue_config

            await lock_dialogue_config(session)
            live = await _config_reader(session).effective()
            if (
                live.revision != cfg.revision or live.reflection_mode != cfg.reflection_mode
                or (lease is not None and not await lease.valid(session, topic="memory.extract"))
                or not source_turn or not await reflection.matches_attempt(session, source_turn, live)
            ):
                revisions = []
                choices = ()
            elif not joint:
                await exchange_reflection.offer(
                    session, cfg=live, window=window, subject_id=subject_id, turn=source_turn,
                    source=source, reply_id=review_reply_id, previous=previous_view,
                    collective=group_view, poll=bool(poll_id),
                )
            elif options["role_material"] != await reflection.reflection_persona(
                session, review_persona if review_persona is not None else window.persona_id, group=is_group,
            ):
                revisions = []
                choices = ()
            elif needs_receipt and not is_group and window.channel != "web" and window.subject_id == subject_id:
                # A group-only statement has no safe audience in the legacy
                # self-canon store, which only supports private or public.
                record_private_statement = True

        if (
            (revisions or record_private_statement) and previous_view
            and source is not None and window is not None and review_reply_id
        ):
            observed = await session.scalar(select(Message).where(
                Message.id == review_reply_id, Message.turn_id == turn_id,
                Message.window_id == window_id, Message.text == actor_text, usable_reply(),
            ).execution_options(populate_existing=True).with_for_update())
            if observed is not None:
                await session.refresh(window, with_for_update=True)
                policy = await published_memory_policy(session)
                # Both proposals share a prompt. Check both parents before publishing either.
                valid = True
                for parent in (previous_view, group_view):
                    if parent and parent != await review.current(
                        session, window=window, subject_id=subject_id, policy=policy,
                        group_sources=group_sources, persona_id=review_persona,
                        group=parent.group, local=bool(poll_id),
                    ):
                        valid = False
                for revision in revisions:
                    before = group_view if revision.group else previous_view
                    if valid and before:
                        await review.revise(
                            session, subject_id=subject_id, window=window, source=source, reply=observed,
                            previous=before, note=revision.note, persona_id=review_persona,
                            policy=policy, group_sources=group_sources, poll=bool(poll_id),
                            other=previous_view if revision.group else group_view,
                        )
                if valid and record_private_statement and observed.delivery_confirmed_at is not None:
                    from ling.domains.memory.purge import has_open_purge

                    if (
                        await reflection.legacy_writes_allowed(session, turn_id, live, subject_id=subject_id)
                        and not await has_open_purge(session, subject_id=subject_id)
                    ):
                        statement_id = await queue_statement(session, observed)

        if dossier and dossier_digest and source is not None and window is not None:
            await organizer.record(
                session, window.actor_id, subject_id, source, dossier,
                [c for c in candidates if isinstance(c, DossierPick)], dossier_digest,
                completed_reply=usable_reply,
            )

        # The long-term index keeps the user's account of the conversation.
        # Ling's previous reply remains available from the retained transcript on
        # explicit source lookup, where it is labeled as her own speech.
        previous = None
        if source is not None and window is not None:
            from ling.domains.memory.experience import preceding_message

            previous = await preceding_message(
                session, window=window, subject_id=subject_id, source=source,
            )
        if source_text.strip():
            episode_id = await service.record_episode(
                subject_id=subject_id,
                window_id=window_id,
                summary=f"用户：{source_text.strip()[:500]}",
                source_event_ids=source_ids,
                source_message_id=source.id if source else None,
                previous_message_id=previous.id if previous else None,
                occurred_at=source.created_at if source else None,
                origin=Origin.external_observation,
                visibility=Visibility(source_visibility),
                source_visibility=source_visibility,
                turn_id=turn_id,
            )
            if source is not None and window is not None:
                episode = await session.get_one(MemoryEpisode, episode_id)
                if episode.source_message_id == source.id and episode.subject_id == subject_id:
                    mentions = [item for item in candidates if isinstance(item, ObjectMention)]
                    await EntityService(session).index_episode(
                        episode, source_text=source_text, window=window, mentions=mentions[:MAX_CANDIDATES],
                    )

                    if (
                        service.policy.can_consolidate and source_visibility == window.visibility
                        and is_group == is_group_visibility(window.visibility)
                    ):
                        from ling.domains.memory.gist_store import schedule

                        await schedule(
                            session, window=window, subject_id=subject_id, source=source,
                            reply=reply if not is_group and reply_id else None, policy=service.policy,
                            group_sources=await review_sources() if is_group else None,
                        )
        picks = [c.index for c in candidates if isinstance(c, ImpressionPick)]
        # 单句保持既有原文留存。多句只有明确选中一条才留存，不能用首条代替未选择。
        impression = choices[0] if len(choices) == 1 else None
        if len(choices) > 1 and len(picks) == 1:
            impression = choices[picks[0]]
        if source is not None and reply_id and impression:
            reply = await session.scalar(select(Message).where(
                Message.id == reply_id, Message.turn_id == turn_id, Message.window_id == window_id,
                Message.text == actor_text, usable_reply(),
            ).execution_options(populate_existing=True).with_for_update())
            if reply is not None and not reply.context_sources:
                await service.propose(
                    MemoryProposal(
                        proposal_id=f"auto:{turn_id}:{ACTOR_IMPRESSION_SLOT}",
                        kind="episode",
                        text=impression,
                        origin=Origin.external_observation,
                        source_event_ids=[*source_ids, f"message:{reply.id}"],
                        visibility=Visibility.window_private,
                        confidence=1.0,
                    ),
                    subject_id=subject_id, source_window_id=window_id, source_visibility="window_private",
                    source_account=payload.get("source_account"), source_message_id=source.id,
                    turn_id=turn_id, slot=ACTOR_IMPRESSION_SLOT, value=reply.id, occurred_at=reply.created_at,
                )

        gated = gate(
            [item for item in candidates if isinstance(item, Candidate)],
            user_text=source_text, is_group=is_group,
        )
        if gated.rejected:
            # 拒绝原因要可查：不然"为什么这条没记住"无从排查
            logger.info(
                "memory.extract 闸门拒绝 %d 条 turn=%s", len(gated.rejected), turn_id,
            )
        for cand in gated.accepted:
            memory_id = await service.propose(
                MemoryProposal(
                    proposal_id=f"auto:{turn_id}:{cand.slot}",
                    kind="assertion",
                    text=cand.text(),
                    origin=Origin.user_statement,
                    source_event_ids=source_ids,
                    visibility=Visibility(source_visibility),
                    confidence=cand.confidence,
                ),
                subject_id=subject_id,
                source_window_id=window_id,
                source_visibility=source_visibility,
                turn_id=turn_id,
                slot=cand.slot,
                value=cand.value,
                # 记录产生这条记忆的渠道账号：同一人多个号合并后要能无损拆回
                source_account=payload.get("source_account"),
                source_message_id=source.id if source else None,
                occurred_at=source.created_at if source else None,
                fact_operation=fact_operation(cand, source_text),
                previous_message_id=previous.id if previous else None,
            )
            if memory_id is not None:
                await _link_entity_for(
                    session, memory_id=memory_id, subject_id=subject_id, slot=cand.slot,
                    value=cand.value, source_text=source_text,
                )
    if statement_id:
        await flush_effects(statement_id, data_dir=get_settings().data_dir)
    logger.info("memory.extract 完成 turn=%s", turn_id)


@handler("relationship.update")
async def handle_relationship_update(payload: dict) -> None:
    """根据一轮对话更新关系与情绪（设计文档 §6.3）。

    设计要点：
    - 关系由**有归因的互动事件**驱动；讽刺/转述/身份不明不直接改投影
    - 情绪是短时衰减状态，只影响措辞，不放宽权限
    - 这里用确定性规则判类型，不调用模型（避免每轮加延迟与费用）

    判断依据（保守，宁愿少记也不误判）：
    - 用户表达感谢/关心 → warmth
    - 用户明确设边界（"别…"/"不要…"）→ boundary
    - 用户分享了个人信息（我叫/我喜欢/我住）→ disclosure
    - 用户表现出不满/指责 → conflict
    """
    import re

    from ling.contracts.v1 import Origin
    from ling.domains.affect.service import AffectService
    from ling.domains.relationship.continuity import interaction_kind
    from ling.domains.relationship.service import RelationshipService
    from ling.kernel.relationship_review import poll_source

    subject_id = payload.get("subject_id")
    turn_id = payload.get("turn_id")
    user_text = str(payload.get("user_text") or "")
    if not (subject_id and turn_id) or not user_text.strip():
        return

    def _classify(text: str) -> str | None:
        """判定互动类型。

        顺序很重要：**冲突信号优先于边界信号**。
        "你错了，别这样" 同时含"别"和"你错了"，若先判 boundary，
        就丢掉了"信任下降"这个更重要的信号（实测暴露）。
        """
        from ling.domains.personal_facts import reported_speech

        if reported_speech(text):
            return None
        # 只从明确指向角色的陈述推断冲突。工作烦恼和礼貌用语不扣信任。
        if re.search(
            r"(?:^|[，,。！!\n])\s*(?:你错了|你让我(?:很|太)?(?:失望|生气|不高兴)"
            r"|我(?:真的|很)?(?:讨厌你|受够你了|生你的气|对你(?:很|太)?失望))"
            r"(?=$|[，,。！!\n])", text,
        ):
            return "conflict"
        if re.search(r"(谢谢|辛苦|感谢|有你真好|抱抱)", text):
            return "warmth"
        if re.search(r"^(?:请|以后|麻烦)?(?:不要|别(?!人|的)|不准|我不喜欢这样)", text.strip()):
            return "boundary"
        if re.match(r"我(?:叫|喜欢|住在|在做)", text.strip()) and not re.search(r"[?？]", text):
            return "disclosure"
        return None

    async with session_scope() as session:
        from sqlalchemy import select

        from ling.domains.memory.purge import claim_still_valid
        from ling.infra.memory_privacy import active_message
        from ling.infra.models import Message, Subject, Window

        await session.execute(select(Subject.id).where(Subject.id == subject_id).with_for_update())
        if not await claim_still_valid(session) or await session.scalar(
            select(Message.id).where(
                Message.turn_id == turn_id, Message.role == "user",
                (Message.memory_hidden_at.is_not(None) | Message.retracted_at.is_not(None)
                 | Message.recalled_at.is_not(None)),
            ).limit(1)
        ):
            return
        window_id = payload.get("window_id")
        poll_id = payload.get("poll_target_message_id")
        if poll_id is not None:
            turn = await session.get(Turn, turn_id)
            if turn is None or turn.window_id != window_id or not isinstance(poll_id, str):
                return
            source = await poll_source(
                session, window_id=window_id, subject_id=subject_id, message_id=poll_id,
            )
            if source is None or source.text != user_text:
                return
        else:
            sources = select(Message).where(
                Message.turn_id == turn_id, Message.role == "user",
                Message.sender_subject_id == subject_id, active_message(),
            )
            if window_id:
                sources = sources.where(Message.window_id == window_id)
            source = await session.scalar(sources.order_by(Message.sequence.desc()).limit(1))
            if source is None:
                # Old group jobs contain a synthetic multi-speaker prompt. Only
                # legacy offline events without a stored turn can use their text.
                if await session.get(Turn, turn_id) is not None:
                    return
                window = await session.get(Window, window_id) if window_id else None
                if window is not None and is_group_visibility(window.visibility):
                    return
        if source is not None:
            user_text = source.text
        kind = (interaction_kind(user_text) if source is not None else None) or _classify(user_text)
        if kind is not None:
            actor_id = get_settings().actor_id
            await RelationshipService(session, actor_id=actor_id).record_event(
                subject_id=subject_id,
                kind=kind,
                origin=Origin.user_statement,
                source_event_ids=[f"message:{source.id}", f"turn:{turn_id}"] if source is not None else [f"turn:{turn_id}"],
                note=user_text[:200],
                turn_id=turn_id,
                occurred_at=source.created_at if source is not None else None,
            )
            # 情绪跟随互动类型微调（幅度小、可衰减）
            # 窗口局部情绪：带具体原因，绝不跨窗口（ADR-0004 修正）。
            # 另给一条强度很低的全局趋势，让"一个人有连续心情"成立，
            # 但不携带原因与对象。
            affect = AffectService(session, actor_id=actor_id)

            async def _bump(
                emotion: str, strong: float, global_delta: float, cause: str
            ) -> None:
                # 有窗口上下文：窗口局部（带原因、不跨窗口）+ 极弱全局趋势
                # 没有窗口上下文（例如离线补处理）：只动全局，避免伪造归属
                if window_id:
                    await affect.nudge(
                        emotion,
                        strong,
                        cause=cause,
                        scope="window",
                        window_id=window_id,
                        turn_id=turn_id,
                    )
                await affect.nudge(emotion, global_delta, scope="global", turn_id=turn_id)

            # 情绪也传 turn_id：nudge 内部按 turn 幂等，
            # 同一轮重复处理不会叠加强度（此前实现的缺陷）。
            if kind == "warmth":
                await _bump("warm", 0.25, 0.08, "用户表达了善意")
            elif kind == "conflict":
                await _bump("uneasy", 0.3, 0.06, "这轮对话有点冲突")
            elif kind == "disclosure":
                await _bump("content", 0.15, 0.05, "用户愿意分享")
            # boundary：设边界不改熟悉度/信任，也不额外造情绪。
            # 边界本身已由 RelationshipService.record_event 记录为关系事实。
        else:
            # 没有明确信号也要衰减：推进时间边界（设计文档 §6.3 不空转调用模型）
            await AffectService(session).current()
    logger.info("relationship.update 完成 turn=%s kind=%s", turn_id, kind)


async def _commitment_window_ref(
    session: object, *, commitment: object, connector: object
) -> str:
    """承诺到期该发到哪：`Window.id` → 平台 `window_ref`（`Window.title`）。

    两跳是必须的：承诺行记的是 `window_id`（本地会话主键），而连接器要的是
    `window_ref`（如 `onebot-x:private:9001`，存在 `Window.title` 里）。
    直接把 id 当 ref 传下去，连接器会把 `win_xxx` 当成 QQ 号——
    发错人是比发不出去严重得多的事故。

    顺序：
    1. 承诺自己记的窗口，且**属于同一渠道**（`connector_id`）→ 用它。
       跨渠道发不行：OneBot 的 ref 给 qqbot 连接器解析不出目标。
    2. 承诺没记窗口（历史数据 / 面板建的单没带 `window_id`），或记的窗口
       属于别的渠道 / 已归档 / 是群聊 → 回落到"这个人最近活跃的**同渠道
       私聊**窗口"。不回落的话，库里已有的承诺行会立刻被标
       `undeliverable`，等于换一种方式继续永久失效。
    3. 都找不到 → 返回空串，由调用方如实标 `unsupported`。

    为什么只挑私聊：到期提醒是一对一的事。往群里发"该吃药了"是泄漏。
    """
    from ling.infra.models import Window

    channel = str(getattr(connector, "connector_id", "") or "")
    subject_id = str(getattr(commitment, "subject_id", "") or "")
    window_id = getattr(commitment, "window_id", None)

    if window_id:
        stmt = select(Window).where(
            Window.id == window_id, Window.subject_id == subject_id, Window.archived.is_(False),
        )
        if channel:
            stmt = stmt.where(Window.channel == channel)
        row = (await session.execute(stmt)).scalars().first()  # type: ignore[attr-defined]
        # 群窗口的 title 也是 window_ref，这里必须挡住：承诺提醒不发到群里
        if row is not None and not is_group_visibility(row.visibility) and row.platform_reference:
            return str(row.platform_reference)

    if not subject_id or getattr(commitment, "conversation_source", False):
        return ""
    # 与 `domains/proactive/dispatch.py::_target_window_ref` 同一条选窗规则：
    # 最近活跃的同渠道私聊窗口。这里复制查询而不是 import 那个私有函数——
    # 它是 proactive 域的投递细节，worker 不该依赖它的内部形状。
    stmt = (
        select(Window)
        .where(
            Window.subject_id == subject_id,
            Window.channel.in_((channel,) if channel else ("onebot", "qqbot")),
            Window.visibility == "subject_private",
            Window.archived.is_(False),
        )
        .order_by(Window.last_message_at.desc().nulls_last())
        .limit(1)
    )
    row = (await session.execute(stmt)).scalars().first()  # type: ignore[attr-defined]
    return str(row.platform_reference or "") if row is not None else ""


@handler("commitment.dispatch")
async def handle_commitment_dispatch(payload: dict) -> None:
    """把到期的承诺推进到真实投递状态（或明确标记不可达）。

    此前实现的缺口：`due_commitments()` 存在，但 worker 主循环从没调用它——
    承诺能创建、能查询、能取消，**却永远不会触发**。用户把它当提醒器就会失灵，
    而且失灵是静默的（状态一直停在 active）。

    这里不做假交付：
    - 有支持主动推送的渠道 → 走 DeliveryService 真实投递，按回执记状态
    - 没有任何渠道能主动推送（例如只有 Web）→ 记 undeliverable 并写明原因。
      ``undeliverable`` 与 ``missed`` 语义不同：前者是"根本没能力发"，
      不是"角色没做到"，用户看到的解释应该不一样。
    """
    from ling.domains.goals.service import GoalsService, commitment_source_available

    async with session_scope() as session:
        actor_id = get_settings().actor_id
        goals = GoalsService(session, actor_id=actor_id)
        due = await goals.due_commitments()
        if not due:
            return

        # 只认**真实投递**：没有渠道就如实标不可达，绝不写 sent。
        #
        # 原实现有渠道时直接 `delivery_state="sent"` 却没有发任何消息——
        # 这违反项目自己的硬规则"没有回执不声称已发送"，
        # 用户会以为提醒到了，实际什么都没发生（而且是静默的）。
        from ling.capabilities.delivery import DeliveryService
        from ling.ports.channel import ChannelError, OutboundMessage

        delivery = DeliveryService(session)
        dispatched = 0
        for commitment in due:
            from ling.domains.consent.service import ConsentService
            from ling.domains.conversation.service import ConversationService
            from ling.infra.models import CommitmentRow, Window

            row = await session.get(CommitmentRow, commitment.commitment_id, with_for_update=True, populate_existing=True)
            # The due scan is only a candidate snapshot. Reschedule can commit
            # before this row lock without changing the active state.
            if row is None or row.state != "active" or row.due_at > utcnow():
                continue
            route_window = await session.get(Window, commitment.window_id) if commitment.window_id else None
            if commitment.conversation_source:
                available = await session.scalar(select(CommitmentRow.id).where(
                    CommitmentRow.id == row.id, commitment_source_available(),
                ))
                if route_window is None or available is None:
                    await goals.mark_delivery(commitment.commitment_id, operation_id=None, delivery_state="unsupported")
                    continue
                if route_window.channel == "web":
                    from ling.contracts.v1 import Origin

                    await ConversationService(session, actor_id=actor_id).add_message(
                        route_window.id, role="actor", text=commitment.text, origin=Origin.simulated,
                    )
                    await goals.mark_delivery(commitment.commitment_id, operation_id=None, delivery_state="delivered")
                    dispatched += 1
                    continue
                if not await ConsentService(session).is_active(commitment.subject_id, "proactive_contact"):
                    await goals.mark_delivery(commitment.commitment_id, operation_id=None, delivery_state="unsupported")
                    continue
            # 会话定位**从承诺行自己取**，不依赖调度方传参。
            #
            # 原来这里只读 `payload["proactive_window_ref"]`，而调度方
            # （`enqueue_maintenance`）只投 `{"bucket": hour_bucket}`——
            # 于是每条到期承诺都拿不到 ref、被标 `unsupported`，行状态随之
            # 推进到 `undeliverable`；而 `due_commitments()` 只取 `active`，
            # 承诺到期即**永久失效**（创建时好好的，一到点就再也不出现）。
            #
            # 现在以承诺行记的 `window_id` 为准（视图已暴露该字段），
            # 找不到可用会话时才回落到"这个人最近的同渠道私聊窗口"。
            # payload 里的显式值仍优先：它是运维手工补投的逃生口，
            # 也保证既有手工投递用法不改变语义。
            window_ref = route_window.platform_reference if commitment.conversation_source and route_window is not None else (
                str(payload.get("proactive_window_ref") or "")
            )
            if not window_ref and not commitment.conversation_source:
                window_ref = await _commitment_window_ref(
                    session, commitment=commitment, connector=None
                )
            instance = (route_window.trusted_instance_key
                        if route_window and route_window.platform_reference == window_ref else None)
            if instance and route_window is not None and window_ref:
                from ling.domains.identity.service import IdentityService

                if await IdentityService(session).owns_private_window(route_window, commitment.subject_id):
                    connector = await _group_reply_connector(instance[0], window_ref, instance_key=instance)
                else:
                    connector = None
            elif commitment.conversation_source:
                connector = None
            else:
                connector = await _group_reply_connector("", window_ref) if window_ref else None
            if connector is None:
                await goals.mark_delivery(
                    commitment.commitment_id,
                    operation_id=None,
                    delivery_state="unsupported",
                )
                logger.info(
                    "承诺 %s 缺少可投递的会话定位（window_id 与同渠道私聊窗口都不可用），"
                    "标记 unsupported",
                    commitment.commitment_id,
                )
                continue
            try:
                outcome = await delivery.deliver(
                    connector=connector,
                    message=OutboundMessage(
                        operation_id=f"commit:{commitment.commitment_id}",
                        window_ref=window_ref,
                        text=commitment.text,
                        is_group=is_group_window_ref(window_ref),
                    ),
                    actor_id=actor_id,
                    subject_id=commitment.subject_id,
                    require_proactive=True,
                    payload_extra={
                        "source": "commitment", "commitment_id": commitment.commitment_id,
                        **({"target_instance_id": instance[1]} if instance else {}),
                    },
                )
            except ChannelError as exc:
                # 不确定 ≠ 失败：结果未知只能等对账，不能当成功也不能盲目重发
                state = (
                    "uncertain"
                    if exc.kind.value == "delivery_uncertain"
                    else "failed"
                )
                await goals.mark_delivery(
                    commitment.commitment_id, operation_id=None, delivery_state=state
                )
                logger.warning("承诺 %s 投递异常: %s", commitment.commitment_id, exc.kind)
                continue
            # 只有真正送达才算送达（proposed/running 是"还没结果"，
            # uncertain 要等对账）。判据集中在 DeliveryOutcome.delivered，
            # 不在这里另写一种拼法。
            _delivered = outcome.delivered
            state = "sent" if _delivered else (
                str(outcome.receipt.state) if outcome.receipt is not None else str(outcome.state)
            )
            if state not in {"sent", "delivered", "failed", "uncertain", "unsupported"}:
                state = "failed"
            await goals.mark_delivery(
                commitment.commitment_id,
                operation_id=outcome.operation_id,
                delivery_state=state,
            )
            if _delivered:
                dispatched += 1
            else:
                logger.info(
                    "承诺 %s 未送达: %s", commitment.commitment_id, outcome.detail
                )
        if dispatched:
            logger.info("承诺投递成功 %d 条", dispatched)


@handler("memory.purge")
async def handle_memory_purge(payload: dict) -> None:
    """记忆真删的**清理阶段**：把墓碑对应的记忆与派生数据物理删除。

    ## 为什么要分成两段

    用户点"删除我的记忆"时，请求阶段已经同步做完了最要紧的三件事：
    代次 +1（此后旧写入全部作废）、写墓碑、取消并脱敏在途事件。那一步
    在 HTTP 请求里跑完，用户刷新就已经看不到记忆。

    但**物理删除**不能放在请求里：数据量可能几十万行（记忆 + 情节 + 向量 +
    实体关联 + 检索日志），卡在请求里会让前端转圈几十秒甚至超时。而且删除
    必须能重试——删到一半崩了要能续。

    ## 幂等

    重复跑同一个墓碑只会删到 0 行。状态已是 `done` 的直接返回既有计数，
    不重复删。

    ## 为什么失败要留 `failed` 而不是吞掉

    删除失败意味着"用户以为删了但还在"。这必须可查、可重试，
    不能被当成"没事发生"——所以墓碑置 `failed` 并由下一轮扫描重试。
    """
    from ling.audit import audit_event
    from ling.domains.memory.purge import MemoryPurgeError, purge_subject
    from ling.infra.models import MemoryPurgeTombstone

    tombstone_id = str(payload.get("tombstone_id") or "")
    if not tombstone_id:
        diag.record("memory", "memory_purge", "failed", stage="prepare",
                    code="tombstone_not_found", executed=False, owner_only=True)
        logger.warning("memory.purge 缺少 tombstone_id，跳过")
        return
    async with session_scope() as session:
        # 先取 subject_id：审计要记"删了谁"，而墓碑在 `purge_subject` 之后
        # 状态会变，不如在这里一次性读出来。
        subject_id = str(
            await session.scalar(
                select(MemoryPurgeTombstone.subject_id).where(
                    MemoryPurgeTombstone.id == tombstone_id
                )
            )
            or ""
        )
        try:
            result = await purge_subject(
                session, tombstone_id=tombstone_id, data_dir=get_settings().data_dir
            )
        except MemoryPurgeError as exc:
            # 不抛：抛出去会让 outbox 反复重试同一条注定失败的删除。
            # 墓碑已置 failed，由 `memory.purge.sweep` 周期任务按墓碑重试。
            logger.warning(
                "memory.purge 失败 tombstone=%s code=%s", tombstone_id, exc.code
            )
            diag.record("memory", "memory_purge", "failed", stage="purge", owner_only=True,
                        code="tombstone_not_found" if exc.code == "tombstone_not_found" else "purge_failed",
                        call_id=diag.digest_ref(tombstone_id))
            audit_event(
                "memory_purge_failed",
                outcome="failed",
                actor="worker",
                target_type="subject",
                target_id=subject_id,
                reason_code=exc.code,
                attributes={"tombstone_id": tombstone_id},
            )
            return
    diag.record("memory", "memory_purge", "succeeded", stage="purge", owner_only=True,
                call_id=diag.digest_ref(tombstone_id))
    # 清理完成要留**一条可追责的事实**：什么时候、删了多少行。
    # 只放计数与 id——审计管道不能承载被删内容，否则等于给"不存在"开副本。
    audit_event(
        "memory_purged",
        actor="worker",
        target_type="subject",
        target_id=subject_id,
        attributes={
            "tombstone_id": tombstone_id,
            "memories_deleted": result.memories_deleted,
            "episodes_deleted": result.episodes_deleted,
            "core_deleted": result.core_deleted,
            "awareness_deleted": result.awareness_deleted,
            "embeddings_deleted": result.embeddings_deleted,
            "entities_deleted": result.entities_deleted,
            "retrieval_logs_deleted": result.retrieval_logs_deleted,
            "events_scrubbed": result.events_scrubbed,
            # 本次补齐的表（媒体描述 / 私有知识 / 提示词快照 / 关系事件 note）。
            # 审计里必须有它们：否则"这次到底清了什么"只答得出一半，漏掉的表
            # 永远看不出有没有清。值全是计数，不含正文。
            **dict(result.details),
        },
    )
    logger.info(
        "memory.purge 完成 tombstone=%s 记忆=%d 情节=%d 核心=%d 意识=%d "
        "向量=%d 实体=%d 检索日志=%d 事件脱敏=%d",
        tombstone_id,
        result.memories_deleted,
        result.episodes_deleted,
        result.core_deleted,
        result.awareness_deleted,
        result.embeddings_deleted,
        result.entities_deleted,
        result.retrieval_logs_deleted,
        result.events_scrubbed,
    )


@handler("memory.purge.sweep")
async def handle_memory_purge_sweep(payload: dict) -> None:
    """扫描还没清理完的墓碑并逐个清理（零模型的兜底）。

    ## 为什么需要这个扫描

    请求阶段写墓碑、投一次 `memory.purge` 事件。但那次投递可能失败
    （进程在两者之间崩了），或者清理本身失败（`failed`）。没有扫描的话
    这些墓碑会永远停在 `pending`/`failed`——**用户以为删了，数据还在**。

    这是"删除"这条链上唯一能保证最终一致的东西，所以它必须存在。
    """
    from ling.domains.memory.purge import MemoryPurgeError, pending_tombstones, purge_subject

    async with session_scope() as session:
        ids = await pending_tombstones(session, limit=int(payload.get("limit") or 20))
    if not ids:
        return
    data_dir = get_settings().data_dir
    done = failed = 0
    for tombstone_id in ids:
        success = False
        async with session_scope() as session:
            try:
                await purge_subject(session, tombstone_id=tombstone_id, data_dir=data_dir)
                done += 1
                success = True
            except MemoryPurgeError as exc:
                failed += 1
                logger.warning(
                    "memory.purge.sweep 失败 tombstone=%s code=%s",
                    tombstone_id,
                    exc.code,
                )
        diag.record("memory", "memory_purge", "succeeded" if success else "failed", stage="sweep",
                    code="" if success else "purge_failed", call_id=diag.digest_ref(tombstone_id),
                    owner_only=True)
    logger.info("memory.purge.sweep 完成 %d 条，失败 %d 条", done, failed)


@handler("session.purge")
async def handle_session_purge(payload: dict) -> None:
    """删除已过期的登录会话（`auth_sessions`）。

    此前**全仓没有任何清理语句**（`delete(AuthSession)` 零命中）：这张表
    只增不减，每行还带一个 token 哈希。单用户实例一天登几次、跑上几个月，
    表就会长成几千行，而"删掉过期会话"这件事从没发生过。

    清理不改变任何鉴权语义：`resolve_token` 本来就拒过期行，这里只是把
    已经无效的行真的删掉。**不动未到期的已吊销行**——`revoked_at` 是审计
    事实（谁在何时被改密踢下线），它们的 `expires_at` 到了自然一起清掉。

    幂等、可多副本并发：`DELETE ... WHERE expires_at <= now` 后跑的那次删 0 行。
    """
    from ling.domains.identity.service import IdentityService
    from ling.kernel.turn import purge_expired_prompt_snapshots

    async with session_scope() as session:
        removed = await IdentityService(session).purge_expired_sessions()
        # 提示词快照的保留期清理（7 天清正文、再 7 天删墓碑）跟同一个
        # 小时级维护入口走：都是"删过期行"，不必各起一个定时器。
        await purge_expired_prompt_snapshots(session)
    if removed:
        logger.info("已清理过期登录会话 %d 条", removed)


@handler("self.timeline")
async def handle_self_timeline(payload: dict) -> None:
    """把已完成且有证据的活动派生为"我做过这件事"。

    幂等：去重键用活动 id，重复投递只产生一条经历。
    没有完成证据的活动会被跳过——宁可少记一条，也不能编。
    """
    from ling.domains.memory.self_timeline import SelfTimelineService

    actor_id = get_settings().actor_id
    async with session_scope() as session:
        created = await SelfTimelineService(
            session, actor_id=actor_id
        ).backfill(limit=int(payload.get("limit") or 50))
    if created:
        logger.info("自我时间线：新增 %d 条经历", created)


_MEDIA_SUFFIX_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    # 视频后缀必须写在这里：本地落盘的 mp4 一旦被标成 image/jpeg，
    # 原生视频模式会发出 `data:image/jpeg;base64,<整段 mp4>`，供应商那边
    # 要么报错要么"看到坏字节"——那是**看起来能看、其实看到的是垃圾**的
    # 静默错误，比直接失败糟得多。
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
    ".mpeg": "video/mpeg",
    ".mpg": "video/mpeg",
}

# 后缀不认识时**不猜**：给一个中性类型，让上层（如视频描述）自己按
# `application/octet-stream` 处理/拒绝，而不是伪装成某一种已知格式。
_UNKNOWN_MEDIA_MIME = "application/octet-stream"


def _media_root_default() -> Path:
    """媒体目录：与 Web 上传落盘的位置一致（`settings.data_dir / "media"`）。"""
    return get_settings().data_dir / "media"


def make_media_fetcher(
    connector: object | None,
    *,
    media_root: Path | None = None,
    max_bytes: int | None = None,
    connector_loader: Callable[[], Awaitable[object | None]] | None = None,
):
    """构造取媒体内容的函数。

    `file:` 开头的是 Web 上传、落在本地磁盘的文件——它**不需要任何渠道**。
    原来这里直接用 `connector.fetch_media`，于是没有 OneBot 时整段 return，
    Web 上传的图片永远得不到描述。

    抽成模块级函数是为了能测：闭包在 handler 里取不到。

    ## `file:` 分支必须做两道约束

    原实现是 `Path(media_ref[5:]).read_bytes()`——**无前缀约束、无大小上限**。
    而 `media_ref` 来自数据库行（Web 上传时由我们自己写入，但库不是信任边界：
    任何能改库、或将来新增的写入路径都能把它变成任意路径）。于是：

    - `file:///etc/passwd` 能读任意文件；
    - `file:/dev/zero` 能直接把进程读死（OOM）。

    现在要求：解析后（**先 `resolve()` 展开 `..` 与符号链接**）必须落在
    媒体目录内，且大小不超过上限。判定用 `is_relative_to()`，
    **不是字符串前缀**——`/data/media-evil` 以 `/data/media` 开头，
    字符串前缀会误放行。
    """

    root_for_fetch = media_root
    limit_for_fetch = max_bytes

    async def _fetch(media_ref: str) -> tuple[bytes, str]:
        if media_ref.startswith("file:"):
            root = (root_for_fetch or _media_root_default()).resolve()
            limit = (
                limit_for_fetch
                if limit_for_fetch is not None
                else get_settings().max_body_bytes
            )
            raw = media_ref[len("file:") :]
            # `file:///etc/passwd` 是 URI 形式（带 authority），不是我们写入的
            # `<绝对路径>` 形式。直接拒绝，别去猜它的语义。
            if raw.startswith("//"):
                raise MediaRefError(f"不支持 file:// URI 形式的媒体引用: {media_ref[:80]}")
            path = Path(raw)
            if not path.is_absolute():
                # 相对路径会按进程 cwd 解析——那不是一个可预期的位置。
                raise MediaRefError(f"file: 引用必须是绝对路径: {media_ref[:80]}")
            resolved = path.resolve()
            if not resolved.is_relative_to(root):
                raise MediaRefError(
                    f"file: 引用越界（不在媒体目录 {root} 内）: {resolved}"
                )
            if not resolved.is_file():
                raise MediaRefError(f"file: 引用不是普通文件: {resolved}")
            size = resolved.stat().st_size
            if size > limit:
                raise MediaRefError(f"媒体 {size} 字节超过上限 {limit} 字节: {resolved}")
            data = resolved.read_bytes()
            # 大小在 stat 与 read 之间可能变化（TOCTOU），读完再核一次。
            if len(data) > limit:
                raise MediaRefError(
                    f"媒体 {len(data)} 字节超过上限 {limit} 字节: {resolved}"
                )
            return data, _MEDIA_SUFFIX_MIME.get(
                resolved.suffix.lower(), _UNKNOWN_MEDIA_MIME
            )
        selected = await connector_loader() if connector_loader is not None else connector
        if selected is None:
            raise MediaFetchError(
                ChannelErrorKind.unreachable, "没有可用渠道下载远程媒体",
                code="media_channel_unavailable", called=False, retriable=True,
            )
        return await selected.fetch_media(media_ref)  # type: ignore[attr-defined]

    return _fetch


# ------------------------------------------------------------------ 视频后台取证作业
#
# 裁决 `docs/ASYNC-TOOL-DECISION.md` §3.3。两条入口：
#
# - `media.video.read`（**outbox**）：一次真正的后台读取，由入口端点入队；
# - `media.read.cleanup`（**周期**）：零模型的过期/失联清理。
#
# ## 为什么媒体要一个**专用 worker**
#
# 现有周期循环与 outbox 循环都是串行 `await`：一条 60 秒的视频会把撤回、摘要、
# 日程全部堵住。所以：
#
# 1. 普通 worker 用 `exclude_topics` **排除**这个 topic（不认领，也就不会被它堵）；
# 2. `run_media_worker_forever` 只认这一个 topic，**并发固定为 1**（裁决）。
#
# 并发 1 的理由不是保守，是正确性成本：视觉模型按次计费，而第 4 步之前还没有
# 持久预算账本。多个并发媒体作业会在"额度检查"落地前把调用数放大。


@handler(WORK_VIDEO_TOPIC)
@handler(MEDIA_READ_TOPIC)
async def handle_media_video_read(payload: dict) -> None:
    """跑一次后台视频读取。**业务终态由 jobs 自己落库**，这里只负责翻译。

    ## 这个 handler 的返回/抛出规则（裁决 §3.3 的重试裁定）

    - **正常返回** → outbox 标 `done`。业务上成功、失败、超时、unknown、
      取消、过期**全都**走这条：`ToolRegistry` 那套"failed/timeout 返回值不触发
      重试"的结论在这里同样成立——`outbox` 只对**异常**退避。所以业务终态必须
      在 `run_read_job` 里落库，不能指望"失败就抛"来重试。
    - **抛异常** → outbox 退避重排（最多 5 次，上限 300 秒），到 dead 时
      `settle_dead_jobs` 同步终结业务作业。这里**只**为"取件类故障"抛
      （`ReadJobError`）：那时还没花模型调用，重排是安全的。

    `needs_confirmation`：这个作业没有"确认"这一步（它就是用户点出来的），
    所以没有任何分支会走到它——如果哪天有人加进来，必须在这里显式拒绝执行。
    """
    from ling.domains.media.jobs import ReadJobError, run_read_job
    from ling.kernel.work.domain_tools import valid_video

    call_id = str(payload.get("call_id") or "")
    if not call_id:
        # payload 坏掉：**不抛**。抛出去会重排一条永远修不好的事件，
        # 5 次之后变 dead，而没有任何业务作业对应它。
        logger.warning("media.video.read: payload 缺 call_id，忽略")
        return

    describer, close = await _build_video_describer(call_id)
    try:
        outcome = await run_read_job(
            call_id=call_id,
            lease_owner=WORKER_ID,
            describer=describer,
            work_check=lambda db, job: valid_video(db, get_settings(), job),
        )
    except ReadJobError as exc:
        # 取件类：还没花钱，让 outbox 重排。
        logger.info("media.video.read %s 取件失败（将重排）: %s", call_id, exc)
        raise
    finally:
        await close()

    logger.info(
        "media.video.read %s → %s%s",
        call_id,
        outcome.state.value,
        f" ({outcome.error_code})" if outcome.error_code else "",
    )


@handler(STICKER_TAG_TOPIC)
async def handle_sticker_tag(payload: dict) -> None:
    from ling.domains.media.describe import AuthorizationCheck, MediaDescriber
    from ling.domains.media.jobs import run_sticker_tag_job
    from ling.domains.media.service import MediaEvidenceService
    from ling.domains.media.stickers import StickerTags
    from ling.infra.security import SecretBox
    from ling.settings.service import ConfigService

    router = _MEMORY_ROUTER
    if router is None:
        raise RuntimeError("群表情打标的模型路由未就绪")
    settings = get_settings()

    async def unused_fetch(_: str) -> tuple[bytes, str]:
        raise ValueError("群表情打标只读取已保存的图片")

    async def classify(data: bytes, mime: str, before_fallback: AuthorizationCheck) -> StickerTags:
        async with session_scope() as session:
            describer = MediaDescriber(
                service=MediaEvidenceService(session, actor_id=settings.actor_id),
                fetch_media=unused_fetch,
                router=router,
                config_reader=ConfigService(
                    session, SecretBox(settings), test_mode_default=settings.test_mode,
                    persona_id=settings.persona_id,
                ),
            )
            # 短于 outbox 租约，避免模型调用仍在进行时被另一 worker 认领。
            async with asyncio.timeout(90):
                return await describer.classify_sticker_tags(data, mime, before_fallback=before_fallback)

    await run_sticker_tag_job(
        settings.data_dir, payload["candidate_id"], mode=payload["mode"], classify=classify,
    )


async def _build_video_describer(
    call_id: str,
) -> tuple[MediaDescriber | None, Callable[[], Awaitable[None]]]:
    """造一个 `MediaDescriber` + 一个 close 函数。
    ## 为什么单独抽出来、还要回一个 close

    `MediaDescriber` 需要一个 `MediaEvidenceService`，而 service 绑在**一个
    数据库会话**上。执行跨多个事务（认领 / 写 model_started_at / 提交终态），
    所以这里开一个**执行期专用会话**，跑完就关——不复用请求会话，也不把它
    留在 `app.state`（那会让所有并发执行共用一个 session）。

    模型路由没就绪时返回 `(None, close)`：`run_read_job` 会把它翻成
    `ReadJobError`（取件类，还没花钱 → 重排）。**不能**在路由就绪前假装成功。
    """
    from ling.domains.media.describe import MediaDescriber
    from ling.domains.media.service import MediaEvidenceService
    from ling.infra.db import get_session_factory
    from ling.infra.security import SecretBox
    from ling.settings.service import ConfigService

    router = _MEMORY_ROUTER
    if router is None:
        logger.info("media.video.read 跳过：模型路由未就绪（事件保持可重排）")
        return None, _noop_close

    settings = get_settings()

    async def source_connector() -> object | None:
        from ling.infra.models import MediaReadJob, Window

        async with session_scope() as source_session:
            window = await source_session.scalar(select(Window).join(
                MediaReadJob, MediaReadJob.window_id == Window.id,
            ).where(MediaReadJob.call_id == call_id))
        if window is None:
            return None
        return await _connector_for_window(window)

    fetch_media = make_media_fetcher(
        None, connector_loader=source_connector,
        media_root=settings.data_dir / "media", max_bytes=settings.max_body_bytes,
    )

    session = get_session_factory()()
    try:
        service = MediaEvidenceService(session, actor_id=settings.actor_id)
        describer = MediaDescriber(
            service=service,
            fetch_media=fetch_media,
            router=router,
            config_reader=ConfigService(
                session,
                SecretBox(settings),
                test_mode_default=settings.test_mode,
                persona_id=settings.persona_id,
            ),
        )
    except Exception:
        await session.close()
        raise

    async def _close() -> None:
        await session.close()

    return describer, _close


async def _noop_close() -> None:
    return None


@handler("media.read.cleanup")
async def handle_media_read_cleanup(payload: dict) -> None:
    """零模型的过期/失联清理（裁决 §3.3 的 `PERIODIC_JOBS` 唯一新增项）。

    两件事：
    1. `pending` 且超过 `deadline`（**可空**，用 `requested_at + 15min` 兜底）
       → `expired`；
    2. `running` 且租约过期：
       - `model_started_at IS NULL` → 回 `pending`（**重新执行**，还没花钱）；
       - `model_started_at` 非空 → `unknown`（模型可能收过费，不自动再烧）。

    **一次模型调用都没有**。这条是"没有新作业的定时扫描必须零模型"的落地：
    清理只读作业表，不碰证据、不碰模型。
    """
    from ling.domains.media.jobs import expire_overdue_jobs

    counts = await expire_overdue_jobs()
    if any(counts.values()):
        for key, state, code in (
            ("expired", "skipped", "queue_deadline_exceeded"),
            ("requeued", "queued", "lease_expired"),
            ("unknown", "unknown", "model_result_unknown"),
        ):
            if counts[key]:
                diag.record("media", "video_read", state, stage="cleanup", code=code,
                            count=counts[key], retryable=key == "requeued", owner_only=True)
        logger.info(
            "媒体读取清理：过期 %d，退回排队 %d，不确定 %d",
            counts["expired"],
            counts["requeued"],
            counts["unknown"],
        )


#: 硬截止兜底短句。**模块级常量**，不在函数里拼字符串：
#: 它会被测试断言、也可能被前端引用，拼出来的字符串一旦改动就没人知道
#: 是哪一处变的。
#:
#: 这句话必须只陈述**可核实的事实**：「想晚点回」是真的（她登记过），
#: 「没能及时整理好」是真的（生成超时或失败），「你刚才的问题我还没有回答」
#: 也是真的（确实没答）。它**不**说"我马上回""刚才在忙"这类无从核实的话，
#: 更不能暗示已送达。
DEFERRED_FALLBACK_TEXT = "刚才想晚点回你，但没能及时整理好；你刚才的问题我还没有回答。"


async def _deferred_sweep_once(*, now: datetime | None = None) -> dict[str, int]:
    """跑一轮延后回复扫描。**零模型、短事务**，返回统计。

    ## 三件事，顺序不能反

    1. **回收过期租约**（二分：`model_started_at` 空 → 回 pending；非空 → failed）。
       放在最前面，否则一条崩溃留下的 `claimed` 会永远占着，而它的租约过期后
       本可以被重新执行。
    2. **硬截止兜底**：到 `hard_deadline_at` 还没终结的 → `failed`。放在认领
       之前，否则一条已经过期的记录会被认领走、再白跑一次生成。
    3. **认领到期的**，交给调用方去生成。

    第 3 步不在这里做，因为生成要调模型（几十秒），不能待在扫描的短事务里。
    """
    from ling.domains.deferred import service as deferred
    from ling.infra.models import DeferredReply

    counts = {"requeued": 0, "failed": 0, "expired": 0}
    now = now or utcnow()
    async with session_scope() as session:
        # The bounded reconciliation batch may have skipped expired claims.
        # Expiry ends permission to send, but cannot disprove a commit or receipt.
        await session.execute(update(DeferredReply).where(
            DeferredReply.state == "claimed", DeferredReply.reason.in_(("turn_checking", "turn_dispatching")),
            (DeferredReply.lease_until <= now) | (DeferredReply.hard_deadline_at <= now),
        ).values(state="uncertain", lease_owner=None, lease_until=None))
        reclaimed = await deferred.reclaim_expired_leases(session, now=now)
        counts["requeued"] = reclaimed["requeued"]
        counts["failed"] = reclaimed["failed"]
    async with session_scope() as session:
        counts["expired"] = await deferred.expire_past_hard_deadline(session, now=now)
    return counts


async def _claim_one_deferred(*, now: datetime | None = None):
    """短事务认领一条到期的延后回复。抢不到返回 ``None``。

    认领即提交（出 `session_scope` 就提交），生成在**没有行锁**的事务外跑。
    """
    from ling.domains.deferred import service as deferred

    async with session_scope() as session:
        return await deferred.claim_due(session, lease_owner=WORKER_ID, now=now)


async def _deferred_input_preempted(window_id: str, input_sequence: int) -> bool:
    """抢占栅栏（认领后、生成前、外发前各调一次）。"""
    from ling.domains.deferred import service as deferred

    async with session_scope() as session:
        return await deferred.input_preempted(
            session, window_id=window_id, input_sequence=input_sequence
        )


async def _deferred_window_deliverable(window_id: str, subject_id: str | None) -> str:
    """到点后**重新取**受众与授权：返回空串表示可以投，否则返回原因码。

    ## 为什么必须重新取，不能复用原轮的缓存

    60 秒里场景可能已经变了：窗口被归档、会话主人变了、记忆被真删、授权被撤。
    原轮编译时成立的条件，到点不一定还成立。复用缓存等于"用 60 秒前的授权去
    说 60 秒后的话"——那正是本项目反复要防的那类越权。

    只查自己需要的三张表（窗口 / 授权不在这里判，由 `TurnCoordinator` 重新
    编译上下文时判），所以本函数不构成跨域依赖。
    """
    from sqlalchemy import select

    from ling.domains.deferred import service as deferred
    from ling.infra.models import Window

    async with session_scope() as session:
        row = await session.scalar(
            select(Window).where(Window.id == window_id, Window.archived.is_(False))
        )
    if row is None:
        return "window_gone"
    if str(row.channel or "") not in deferred.SUPPORTED_CHANNELS:
        # 外部渠道**当前不支持延后**，见 `service.SUPPORTED_CHANNELS` 的论证：
        # 外发闸拦的是"落库"，而 QQ 的投递发生在 `bridge._deliver`，绕开它。
        # 宁可在这里诚实拒绝（用户与日志都能看到 `channel_unsupported`），
        # 也不要静默走一条没被闸保护的投递路径。
        return "channel_unsupported"
    if subject_id is not None and str(row.subject_id or "") != subject_id:
        # 窗口换了主人：那句"等会儿"是对原来那个人说的，不能发给新的人。
        return "subject_changed"
    return ""


async def _onebot_deferred_reason(reply_id: str, claim_generation: int) -> str:
    from ling.domains.deferred import service as deferred
    from ling.infra.models import DeferredReply, Message
    from ling.kernel.onebot_deferred import current_onebot_target

    settings = get_settings()
    async with session_scope() as session:
        row = await session.get(DeferredReply, reply_id)
        now = utcnow()
        if (
            row is None or row.actor_id != settings.actor_id or row.state != "claimed"
            or row.lease_owner != WORKER_ID or row.claim_generation != claim_generation
            or row.lease_until is None or row.lease_until <= now or row.hard_deadline_at <= now
        ):
            return "claim_expired"
        source = await session.get(Message, row.source_message_id) if row.source_message_id else None
        if (
            source is None or source.retracted_at is not None or source.role != "user"
            or source.window_id != row.window_id or source.turn_id != row.source_turn_id
            or source.sender_subject_id != row.subject_id or source.sequence != row.input_sequence
        ):
            return "source_unavailable"
        target = await current_onebot_target(
            session, window_id=row.window_id, subject_id=str(row.subject_id or ""), settings=settings,
        )
        if target is None or target != row.delivery_target:
            return "target_changed"
        if await deferred.input_preempted(session, window_id=row.window_id, input_sequence=row.input_sequence):
            return deferred.PREEMPT_REASON_NEW_INPUT
    return ""


async def _discard_onebot_deferred_text(turn_id: str, *, cancelled: bool) -> None:
    from sqlalchemy import update

    from ling.contracts.v1 import TurnState
    from ling.domains.conversation.service import ConversationService
    from ling.infra.models import Message

    state = TurnState.stopped if cancelled else TurnState.failed
    async with session_scope() as session:
        turn = await session.get(Turn, turn_id, with_for_update=True)
        if not turn or turn.attempt != 1:
            return
        await ConversationService(session).set_turn_state(turn_id, state)
        await session.execute(
            update(Message).where(Message.turn_id == turn_id, Message.role == "actor", Message.attempt == 1)
            .values(state=state.value, handled_as="failed")
        )


async def _send_onebot_deferred(
    *, reply_id: str, claim_generation: int, turn_id: str, subject_id: str, text: str,
    target: dict[str, str], connector: ChannelConnector,
) -> tuple[str, str, str]:
    from ling.capabilities.delivery import DeliveryService
    from ling.infra.security import new_id
    from ling.ports.channel import OutboundMessage

    blocked = await _onebot_deferred_reason(reply_id, claim_generation)
    if blocked:
        return "cancelled", blocked, ""
    from ling.infra.models import Message
    from ling.kernel.pending_reply import pending_sources_current

    async with session_scope() as session:
        async def still_valid() -> bool:
            if await _onebot_deferred_reason(reply_id, claim_generation):
                return False
            row = await session.scalar(select(Message).join(Turn, Turn.id == Message.turn_id).where(
                Turn.id == turn_id, Turn.client_turn_id == f"deferred:{reply_id}",
                Turn.state == "completed", Turn.attempt == 1, Message.attempt == Turn.attempt,
                Message.window_id == Turn.window_id, Message.role == "actor", Message.state == "completed",
                Message.retracted_at.is_(None), Message.recalled_at.is_(None), Message.memory_hidden_at.is_(None),
                Message.recovery_record_only.is_(False), Message.output_modality == "text", Message.text == text,
            ).execution_options(populate_existing=True))
            return row is not None and (not row.context_sources or await pending_sources_current(
                session, row.window_id, row.id, subject_id, tuple(row.context_sources), connector,
            ))

        result = await DeliveryService(session, before_send=still_valid).deliver(
            connector=connector, actor_id=get_settings().actor_id, subject_id=subject_id,
            message=OutboundMessage(
                operation_id=new_id("op"), window_ref=target["window_ref"], text=text, is_group=False,
            ),
            plan_id=f"plan_{turn_id}", part_ordinal=1,
            payload_extra={"source": "onebot.deferred_reply", "deferred_reply_id": reply_id,
                           "claim_generation": claim_generation, "claim_owner": WORKER_ID,
                           "deferred_turn_id": turn_id, "reply_attempt": 1, "parts_total": 1,
                           **default_onebot_origin(connector, ("onebot", target["instance_id"]), target["window_ref"])},
        )
    if result.state.value == "uncertain":
        return "uncertain", "delivery_uncertain", ""
    if result.state.value == "cancelled":
        return "cancelled", "source_unavailable", ""
    if not result.delivered:
        return "failed", f"delivery_{result.state}", ""
    return "delivered", "", turn_id


async def _run_deferred_turn(
    *,
    reply_id: str,
    window_id: str,
    subject_id: str,
    input_sequence: int,
    claim_generation: int,
    delivery_target: dict[str, str] | None = None,
) -> tuple[str, str, str]:
    """到点后跑一个**新的逻辑轮次**并投递。返回 ``(结果, 原因, 消息 id)``。

    ``结果`` 是 ``delivered`` / ``cancelled`` / ``failed`` 之一。

    ## 本函数**不写终态**（只判定、只返回）

    终结只有一个写入点：:func:`_settle_deferred`。这不是风格问题——第一版把
    终态写在栅栏里，结果是"抢占"那条路径被写了两次（栅栏写 cancelled、结算又
    写 cancelled），而状态机的同态转移是**非法**的，于是真跑起来直接抛
    `InvalidDeferredTransition`，整条链断掉。测试当场抓到了它。

    一条记录从 `claimed` 到终态只经过一个写入点，才谈得上"终态吸收"。

    ## 为什么必须是新轮次

    原轮早已 `_finalize` 终结（`turn.completed` 已发、SSE 已关、停止标记已清）。
    往那条队列里塞消息等于向已关闭的流推 delta——前端收不到，而库里却有一条
    "她回了"。所以这里用 `ConversationService.create_turn` 建一条**新** turn，
    `client_turn_id = deferred:{reply_id}` 让它天然幂等（`turns.uq_turn_client`
    第二道闸），再交给 `TurnCoordinator` 重新编译上下文、重新取发言权。

    ## 三个时点各判一次（断言 10）

    - **生成前**：窗口还在吗、主人没变吗、渠道支持吗、没被新输入抢占吗
      （栅栏 1 + 2）；
    - **生成中**：`TurnCoordinator` 自己取发言权（拿不到就不外发，既有机制）；
    - **落库前**：`deliver_gate`（见下面 `_still_allowed`）——**这一道是关键**。

    为什么"落库前"这道不能用"生成后再判"代替：`_finalize` 里消息一旦落库，
    Web 路径上就等于送达了。生成完再判时消息已经在库里、`turn.completed` 也
    已经带着它发给前端了，判什么都拦不住。阶段 3 的变异测试抓到的就是这个：
    删掉外发闸后 9 个用例全绿，说明原来的用例只覆盖了"抢占发生之后"，没覆盖
    "抢占发生在生成期间"。

    任一次失败 → `cancelled`，**外发次数为 0**。
    """
    from ling.domains.conversation.service import ConversationService
    from ling.domains.deferred import service as deferred
    from ling.domains.deferred.state import HARD_DEADLINE_SECONDS
    from ling.infra.coordination import SpeakLeaseStore
    from ling.infra.security import SecretBox
    from ling.kernel.turn import CancelRegistry, TurnCoordinator
    from ling.settings.service import ConfigService
    from ling.settings.window_policy import (
        record_conversation_attempt_snapshot,
        runtime_window_snapshot,
    )

    settings = get_settings()
    router = _MEMORY_ROUTER
    if router is None:
        return "failed", "model_router_unavailable", ""

    # --- 栅栏 1：受众与窗口 ---
    connector = None
    if delivery_target is not None:
        blocked = await _onebot_deferred_reason(reply_id, claim_generation)
        if not blocked:
            connector = await _group_reply_connector(
                "onebot", delivery_target["window_ref"],
                instance_key=("onebot", delivery_target["instance_id"]),
            )
            namespace = delivery_target["window_ref"].rpartition(":private:")[0]
            if connector is None or connector.instance_id != namespace:
                blocked = "channel_unavailable"
    else:
        blocked = await _deferred_window_deliverable(window_id, subject_id)
    if blocked:
        return "cancelled", blocked, ""

    # --- 栅栏 2：新输入抢占（生成前）---
    if await _deferred_input_preempted(window_id, input_sequence):
        return "cancelled", deferred.PREEMPT_REASON_NEW_INPUT, ""

    # --- 建新轮次并提交（协调器跑在自己的会话里，看不到未提交的行）---
    async with session_scope() as session:
        config = ConfigService(
            session,
            SecretBox(settings),
            test_mode_default=settings.test_mode,
            persona_id=settings.persona_id,
        )
        snapshot = await runtime_window_snapshot(config, window_id)
        effective = snapshot.config
        conversation = ConversationService(session, actor_id=settings.actor_id)
        turn = await conversation.create_turn(
            window_id,
            client_turn_id=f"deferred:{reply_id}",
            config_revision=effective.revision,
        )
        await record_conversation_attempt_snapshot(
            session,
            turn_id=turn.id,
            attempt=int(turn.attempt or 1),
            snapshot=snapshot,
        )
        turn_id = turn.id

    # 模型调用**之前**单独提交 `model_started_at`：崩溃后靠它区分"还能重排"与
    # "可能已经收过费"。与 `media/jobs.py::mark_model_started` 同一语义。
    async with session_scope() as session:
        started = await deferred.mark_model_started(
            session,
            reply_id=reply_id,
            lease_owner=WORKER_ID,
            claim_generation=claim_generation,
        )
    if delivery_target is not None and not started:
        await _discard_onebot_deferred_text(turn_id, cancelled=True)
        return "cancelled", "claim_expired", ""

    async def _still_allowed() -> bool:
        """外发闸：**落库之前**再问一次"这条回复还算数吗"。

        单独一道闸而不复用下面栅栏 3 的检查，是因为它必须在 `_finalize`
        **内部**、消息落库之前被问到——生成已经跑完，但用户可能在这几十秒里
        又说话了。栅栏 3 在轮次结束后才判，那时消息早已落库、`turn.completed`
        已经带着它发给前端了，拦不住任何东西（阶段 3 的变异测试抓到了这一点）。
        """
        if delivery_target is not None:
            return not await _onebot_deferred_reason(reply_id, claim_generation)
        return not await _deferred_input_preempted(window_id, input_sequence)

    cancels = CancelRegistry()
    coordinator = TurnCoordinator(
        unified_actions=True,
        # No channel action resolver without a fresh inbound turn. Local tools still apply.
        settings=settings,
        router=router,  # type: ignore[arg-type]
        actor_id=settings.actor_id,
        persona_id=snapshot.persona,
        cancels=cancels,
        secret_reader=_SECRET_CACHE.get,
        speak_lease=SpeakLeaseStore(),
        deliver_gate=_still_allowed,
        allow_self_recall=False,  # 续发任务没有新的入站，不能再选择一次动作。
    )
    queue = await coordinator.run_turn(
        window_id=window_id,
        subject_id=subject_id,
        turn_id=turn_id,
        # 空串：这一轮**没有**新的用户输入，她回的是"之前那条还没答的话"。
        # 传原文会把旧输入再喂一遍，变成"她又说了一遍"。
        user_text="",
        config=effective,
        persona_id=snapshot.persona,
        # OneBot 晚回走文字投递。Web 保留自己的语音能力。
        channel_capabilities=None if delivery_target is not None else await _window_channel_capabilities(window_id),
    )

    reply_text = ""
    state = "unknown"
    voice = False
    from ling.domains.conversation.service import ReplyReceiptTarget
    from ling.kernel.platform_turn import platform_events

    target = ReplyReceiptTarget(window_id, turn_id, int(turn.attempt), None)
    async for event in platform_events(
        queue, target=target, actor_id=settings.actor_id, subject_id=subject_id, timeout=float(HARD_DEADLINE_SECONDS),
    ):
        name, data = event.event, cast(dict, event.data)
        if name == "turn.timeout":
            cancels.stop(turn_id)
        if name in {"turn.checking", "turn.timeout"}:
            return "checking", "turn_checking", ""
        if name == "turn.receipts":
            if data["parts_sent"] == data["parts_total"]:
                return "delivered", "", turn_id
            return "uncertain", "delivery_uncertain", ""
        if name in {"turn.superseded", "turn.deferred", "turn.stopped"}:
            return "cancelled", name, ""
        if data.get("decision") in {"silence", "recall", "deferred_by_floor"}:
            return "cancelled", data["decision"], ""
        if name in {"turn.completed", "turn.stopped", "turn.failed"}:
            state = str(data.get("state") or name)
            message = data.get("message") or {}
            reply_text = str(message.get("text") or "")
            logger.info(
                "延后回复轮次终态 state=%s modality=%s speech_state=%s has_text=%s",
                state,
                str(message.get("output_modality") or "text"),
                str(message.get("speech_state") or "none"),
                bool(reply_text.strip()),
            )
            if message.get("output_modality") == "voice":
                if delivery_target is not None:
                    voice = True
                    continue
                if message.get("speech_state") == "ready":
                    reply_text = "[语音]"
                else:
                    return "failed", "voice_not_delivered", ""
    # --- 抢占判定必须在"没有正文"判定**之前** ---
    #
    # 顺序反了会出一个很难看的 bug：外发闸拦下正文之后，下面把"没有正文"
    # 理解成生成失败，于是走兜底路径**又发了一句**进去——闸白装了。变异测试
    # 抓到的就是这个（阶段 3 的第二轮）。
    #
    # 语义上也该如此：被抢占的那一轮根本没有"失败"，它是**作废**了。作废
    # 不需要道歉，也不需要兜底。
    if delivery_target is not None and connector is not None:
        blocked = await _onebot_deferred_reason(reply_id, claim_generation)
        if blocked:
            result = ("cancelled", blocked, "")
        elif voice or state != "completed" or not reply_text.strip():
            result = ("failed", "voice_not_delivered" if voice else f"no_text:{state}", "")
        else:
            result = await _send_onebot_deferred(
                reply_id=reply_id, claim_generation=claim_generation, turn_id=turn_id,
                subject_id=subject_id, text=reply_text, target=delivery_target, connector=connector,
            )
        if result[0] not in {"delivered", "uncertain"}:
            await _discard_onebot_deferred_text(turn_id, cancelled=result[0] == "cancelled")
        return result

    if await _deferred_input_preempted(window_id, input_sequence):
        return "cancelled", deferred.PREEMPT_REASON_NEW_INPUT, ""

    if state != "completed" or not reply_text.strip():
        return "failed", f"no_text:{state}", ""

    return "delivered", "", turn_id


async def _recheck_deferred() -> None:
    """Revisit the same generated turn; never claim it as another model request."""
    from ling.domains.conversation.service import ReplyReceiptTarget
    from ling.domains.deferred import service as deferred
    from ling.domains.deferred.state import DeferredReplyState
    from ling.domains.goals.delivery_reconcile import RECONCILE_BATCH
    from ling.infra.models import DeferredReply
    from ling.kernel.platform_turn import saved_result

    async with session_scope() as session:
        jobs = list(await session.scalars(select(DeferredReply.id).where(
            DeferredReply.actor_id == get_settings().actor_id,
            DeferredReply.state.in_(("claimed", "uncertain")),
            DeferredReply.reason.in_(("turn_checking", "turn_dispatching")),
        ).order_by(DeferredReply.updated_at).limit(RECONCILE_BATCH)))
    for job_id in jobs:
        async with session_scope() as session:
            row = await session.scalar(select(DeferredReply).where(
                DeferredReply.id == job_id, DeferredReply.state.in_(("claimed", "uncertain")),
                DeferredReply.reason.in_(("turn_checking", "turn_dispatching")),
            ).with_for_update(skip_locked=True))
            if not row:
                continue
            turn_id = await session.scalar(select(Turn.id).where(
                Turn.window_id == row.window_id, Turn.client_turn_id == f"deferred:{job_id}",
            ))
            if not turn_id:
                row.updated_at = utcnow()
                continue
            # A deferred job creates exactly one new logical turn. Never borrow a retry.
            target = ReplyReceiptTarget(row.window_id, turn_id, 1, None)
            result = await saved_result(session, target, row.actor_id, subject_id=row.subject_id)
            data: dict = result.data
            message = data.get("message") or {}
            now = utcnow()
            live = bool(row.lease_until and now < min(row.lease_until, row.hard_deadline_at))
            row.updated_at = now
            if result.event == "turn.receipts" and data["parts_sent"] == data["parts_total"]:
                if await deferred.finish(session, reply_id=row.id, target=DeferredReplyState.delivered,
                                         delivered_turn_id=turn_id):
                    await queue_deferred(session, turn_id)
                continue
            if result.event == "turn.completed" and message and not row.delivery_target:
                ok = message["output_modality"] == "text" or message["speech_state"] == "ready"
                await deferred.finish(
                    session, reply_id=row.id,
                    target=DeferredReplyState.delivered if ok else DeferredReplyState.failed,
                    delivered_turn_id=turn_id if ok else None, reason=None if ok else "voice_not_delivered",
                )
                continue
            if result.event in {"turn.stopped", "turn.superseded", "turn.failed"} or data.get("decision") or data.get("deferred"):
                cancelled = row.state == "claimed" and result.event != "turn.failed"
                await deferred.finish(
                    session, reply_id=row.id, target=DeferredReplyState.cancelled if cancelled else DeferredReplyState.failed,
                    reason=data.get("decision") or result.event,
                )
                continue
            if not live:
                if row.state == "claimed":
                    await deferred.finish(session, reply_id=row.id, target=DeferredReplyState.uncertain,
                                          reason=row.reason)
                continue
            if not message or not row.delivery_target or row.reason == "turn_dispatching":
                continue
            # Commit the single right to dispatch before any I/O. A crash after this
            # point can only be resolved by evidence for the same operation.
            row.reason = "turn_dispatching"
            row.lease_owner = WORKER_ID
            destination = row.delivery_target
        blocked = await _onebot_deferred_reason(row.id, row.claim_generation)
        connector = None if blocked else await _group_reply_connector(
            "onebot", destination["window_ref"], instance_key=("onebot", destination["instance_id"]),
        )
        if (not connector or connector.instance_id != destination["window_ref"].rpartition(":private:")[0]
                or message["output_modality"] != "text"):
            outcome, reason, sent = "cancelled", blocked or "channel_unavailable", ""
        else:
            outcome, reason, sent = await _send_onebot_deferred(
                reply_id=row.id, claim_generation=row.claim_generation, turn_id=turn_id,
                subject_id=str(row.subject_id or ""), text=message["text"],
                target=destination, connector=connector,
            )
        await _settle_deferred(row, outcome=outcome, reason=reason, delivered_turn_id=sent)


@handler("deferred.reply.sweep")
async def handle_deferred_reply_sweep(payload: dict) -> None:  # noqa: ARG001
    """到点就把她答应过的回复真的回出去。

    ## 这个 handler 的三段，以及为什么是这个顺序

    1. **零模型扫描**（`:func:`_deferred_sweep_once`）：回收过期租约、硬截止兜底。
       这一步永远跑，即使下面没抢到东西。
    2. **认领一条**（短事务、条件更新、立即提交）。
    3. **在事务外生成并投递**（几十秒，绝不占行锁）。

    ## 为什么一次只处理一条

    与媒体 worker 同一理由：批量认领会把"还没开始跑"的行也标成 in_flight，
    等于用租约挡住别的 worker——锁是没了，吞吐却没恢复。一条一认领后，慢的那条
    只拖住它自己。

    ## 零模型的证明

    空扫描（没有任何到期行）时这个 handler **一次模型都不调**：`claim_due` 返回
    `None` 就直接返回。测试用 `behavior_model_calls` 行数为 0 断言这一点——它每
    5 秒跑一次，一旦因为某个 bug 每次调一次模型，账单会以 17280 次/天 烧。
    """

    await _recheck_deferred()
    counts = await _deferred_sweep_once()
    if counts["expired"]:
        logger.info("延后回复：%d 条到硬截止仍未交付，已终结", counts["expired"])
    if counts["requeued"] or counts["failed"]:
        logger.info(
            "延后回复租约回收：退回排队 %d，终结 %d",
            counts["requeued"],
            counts["failed"],
        )

    claimed = await _claim_one_deferred()
    if claimed is None:
        return

    outcome, reason, delivered_turn_id = await _run_deferred_turn(
        reply_id=claimed.id,
        window_id=claimed.window_id,
        subject_id=str(claimed.subject_id or ""),
        input_sequence=int(claimed.input_sequence),
        claim_generation=int(claimed.claim_generation),
        delivery_target=claimed.delivery_target,
    )
    await _settle_deferred(
        claimed, outcome=outcome, reason=reason, delivered_turn_id=delivered_turn_id
    )


async def _settle_deferred(  # noqa: ANN001
    claimed, *, outcome: str, reason: str, delivered_turn_id: str = ""
) -> None:
    """把生成结果落成终态；需要时补一句兜底短句。**绝不谎报送达**。

    ## 这是唯一写终态的地方

    `_run_deferred_turn` 只判定、只返回（见那里的注释）。一条记录从 `claimed`
    到终态只经过这里——否则"抢占"那条路径会被写两次，而同态转移在状态机里是
    非法的，真跑起来直接抛异常。
    """
    from ling.domains.deferred import service as deferred
    from ling.domains.deferred.state import DeferredReplyState

    if outcome == "checking":
        from ling.infra.models import DeferredReply

        # Preserve the existing claim and deadline, never requeue the model.
        async with session_scope() as session:
            await session.execute(update(DeferredReply).where(
                DeferredReply.id == claimed.id, DeferredReply.state == "claimed",
                DeferredReply.lease_owner == WORKER_ID, DeferredReply.claim_generation == claimed.claim_generation,
            ).values(reason="turn_checking"))
        return
    if outcome == "delivered":
        async with session_scope() as session:
            finished = await deferred.finish(
                session,
                reply_id=claimed.id,
                target=DeferredReplyState.delivered,
                lease_owner=WORKER_ID,
                claim_generation=int(claimed.claim_generation),
                # 交付结果要指回**真正说出那句话的新轮次**，否则"她回过没有"
                # 只能靠猜。
                delivered_turn_id=delivered_turn_id or None,
            )
            if finished and delivered_turn_id:
                await queue_deferred(session, delivered_turn_id)
        return
    if outcome == "cancelled":
        # 抢占/授权失效：**不发任何东西**。新轮已经把旧输入一起处理了，
        # 再补一句"刚才没能及时回你"就是插进新话题的迟到补话。
        async with session_scope() as session:
            await deferred.finish(
                session,
                reply_id=claimed.id,
                target=DeferredReplyState.cancelled,
                reason=reason,
                lease_owner=WORKER_ID,
                claim_generation=int(claimed.claim_generation),
            )
        return

    if reason == "voice_not_delivered" or claimed.delivery_target is not None:
        async with session_scope() as session:
            await deferred.finish(
                session,
                reply_id=claimed.id,
                target=(DeferredReplyState.uncertain if outcome == "uncertain" else DeferredReplyState.failed),
                reason=reason,
                lease_owner=WORKER_ID,
                claim_generation=int(claimed.claim_generation),
            )
        return

    # outcome == failed：到硬截止仍无可交付正文 → 发确定性短句。
    #
    # 这一句是**她确实说过"等会儿"之后**的交代，不是主动补话：内容只陈述
    # 可核实的事实，不承诺、不假装送达。
    delivered = await _deliver_deferred_fallback(
        window_id=claimed.window_id, subject_id=str(claimed.subject_id or "")
    )
    async with session_scope() as session:
        if delivered:
            await deferred.finish(
                session,
                reply_id=claimed.id,
                target=DeferredReplyState.delivered,
                reason=reason,
                lease_owner=WORKER_ID,
                claim_generation=int(claimed.claim_generation),
                fallback_used=True,
            )
        else:
            # 兜底也发不出去：**写 failed**，并且**不写** delivered_turn_id。
            # 状态 failed + 有轮次 id 是自相矛盾的记录，会让对账无从判断。
            await deferred.finish(
                session,
                reply_id=claimed.id,
                target=DeferredReplyState.failed,
                reason=f"{reason}+fallback_undeliverable",
                lease_owner=WORKER_ID,
                claim_generation=int(claimed.claim_generation),
            )
    emit_event(
        logger,
        logging.INFO if delivered else logging.WARNING,
        event_name="deferred_fallback_used" if delivered else "deferred_fallback_failed",
        message="延后回复没生成出正文，发了兜底短句" if delivered else "延后回复兜底也没发出去",
        attributes={
            "reply_id": claimed.id,
            "window_id": claimed.window_id,
            "reason": reason,
            "delivered": delivered,
            "cause": "system",
        },
    )


async def _deliver_deferred_fallback(*, window_id: str, subject_id: str) -> bool:
    """把兜底短句落成一条消息并（有渠道时）真的发出去。返回**是否确认送达**。

    没有渠道（纯 Web 会话）时：落库即算送达——Web 面板本身就是投递面，用户
    打开就能看到。有渠道时以平台回执为准，`uncertain` 一律按**没送达**处理
    （宁可下次不再发，也不要重复发一条）。
    """
    from sqlalchemy import select

    from ling.capabilities.chunking import plan_parts
    from ling.contracts.v1 import Origin
    from ling.domains.conversation.service import ConversationService
    from ling.infra.models import Window
    from ling.infra.security import new_id

    settings = get_settings()
    async with session_scope() as session:
        window = await session.scalar(select(Window).where(Window.id == window_id))
        if window is None:
            return False
        conversation = ConversationService(
            session, actor_id=settings.actor_id, persona_id=settings.persona_id
        )
        await conversation.add_message(
            window_id,
            role="actor",
            text=DEFERRED_FALLBACK_TEXT,
            # `model_inference`：这句话是**代码**生成的确定性文本，不是模型
            # 推出来的。用 `simulated` 会把它说成"模拟生成的内容"，而它其实
            # 是一条关于系统自身状态的事实陈述。
            origin=Origin.model_inference,
            handled_as="deferred",
            handled_reason="hard_deadline_fallback",
        )
        channel = str(window.channel or "")
        window_ref = window.platform_reference
        is_group = is_group_visibility(window.visibility)

    if channel in {"", "web"} or not window_ref:
        # 没有外部渠道：落库即送达（Web 面板就是投递面）。
        return channel in {"", "web"}

    connector = await _connector_for_window(window)
    if connector is None:
        return False
    caps = getattr(connector, "capabilities", None)
    limit = None
    if callable(caps):
        with contextlib.suppress(Exception):
            limit = int(caps().max_text_length) or None
    parts = plan_parts(DEFERRED_FALLBACK_TEXT, is_group=is_group, max_part_chars=limit)
    if not parts:
        return False

    from ling.capabilities.delivery import DeliveryService
    from ling.ports.channel import OutboundMessage

    async with session_scope() as session:
        service = DeliveryService(session)
        plan_id = f"plan_deferred_{new_id('dfr')}"
        for index, part in enumerate(parts, 1):
            try:
                outcome = await service.deliver(
                    connector=connector,  # type: ignore[arg-type]
                    message=OutboundMessage(
                        operation_id=new_id("op"),
                        window_ref=window_ref,
                        text=part,
                        is_group=is_group,
                    ),
                    actor_id=settings.actor_id,
                    subject_id=subject_id,
                    payload_extra={
                        "reply_plan": plan_id,
                        "part_ordinal": index,
                        "parts_total": len(parts),
                        "source": "deferred.reply.sweep",
                        "fallback": True,
                    },
                )
            except Exception as exc:  # noqa: BLE001 - 异常按"没送达"处理
                logger.warning("延后回复兜底投递异常：%s", type(exc).__name__)
                return False
            # `delivered` 是唯一判据。`uncertain` 绝不当作已送达。
            if not outcome.delivered:
                return False
    return True


async def _media_worker_loop(stop: asyncio.Event, *, poll_seconds: float = 2.0) -> None:
    """媒体 worker 的**循环本体**，转发视频读取和表情打标，并发固定为 1。

    ## 为什么把循环与"进程入口"拆开

    同一个进程里要跑两条线（主循环 + 媒体），共用一个 `stop` 事件。如果这里
    也自己 `init_engine` / `init_memory_router` / `wait_for_schema` / 装信号
    处理器，同进程跑两遍会：重复初始化连接池（两套 engine）、重复注册信号
    （后者覆盖前者）、以及两次 schema 等待。这些都只在"独立进程"语义下才对。

    所以：初始化与信号归 :func:`run_media_worker_forever`（独立进程入口），
    本函数只做循环，由调用方决定它跟谁一起停。

    ## 并发为什么是 1

    裁决明确"媒体并发先固定为 1"。第 4 步的预算账本落地之前，并发数直接等于
    "同时最多烧几次视觉模型"——在还没有持久账本时把它调大，就是绕过额度。

    ## 崩溃语义

    进程被杀时不留任何内存状态：作业停在 `running` 且带租约，由
    `media.read.cleanup` 按 `model_started_at` 分两路收敛（见
    `expire_overdue_jobs`）。所以这个循环**不需要**自己的恢复逻辑。
    """
    last_progress = None
    while not stop.is_set():
        try:
            # 回收过期 outbox 租约：上一次崩溃留下的 in_flight 事件要能被放回。
            # 主循环也会回收，但媒体 worker 不能依赖它——两边的轮询节奏不同，
            # 而这条事件只由媒体 worker 消费。
            await reclaim_expired_outbox_leases()
            count = 0
            for topic in MEDIA_CONSUMER_TOPICS:
                if stop.is_set():
                    break
                count += await drain_outbox(limit=1, only_topic=topic)
            if not stop.is_set():
                last_progress = _poll_progress("media_poll", last_progress)
            if count:
                logger.info("媒体 outbox 处理 %d 条", count)
        except asyncio.CancelledError:
            # 关停时 `wait_for` 会取消这里。**向上抛**，让取消语义完整。
            raise
        except Exception as exc:  # noqa: BLE001 - 不能因一次失败退出
            diag.record("service", "worker", "failed", stage="media_poll", code="poll_failed")
            logger.error("媒体 outbox 轮询异常: %s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=poll_seconds)
        except TimeoutError:
            continue


async def run_media_worker_forever(poll_seconds: float = 2.0) -> None:
    """**独立进程**入口：自己初始化、自己装信号，然后跑 :func:`_media_worker_loop`。

    ## 什么时候用它

    只有"把媒体单独跑成一个进程"时（例如将来给它单独一个容器/更多 CPU）。
    当前部署是**同进程双循环**（见 `run_forever` 里的 `create_task`），因为
    多一个容器还要同步改 compose、install 与健康检查，收益不足以支撑。

    保留这个入口的原因是**它必须能跑**：如果哪天有人把媒体拆出去，改的应该是
    compose，而不是重新写一遍初始化逻辑。

    ## 同进程时**不要**调用它

    它会重复 `init_engine` / `init_memory_router` / `wait_for_schema` 并抢信号
    处理器——同进程里那等于两套连接池、两次 schema 等待、后者覆盖前者的信号。
    同进程请用 `_media_worker_loop(stop)`。
    """
    dispatch_manifest()
    from ling.domains.media.jobs import MEDIA_READ_TOPIC as _TOPIC
    from ling.ops.event_archive import archive_events

    settings = get_settings()
    init_engine(settings)
    await init_memory_router()
    if not await wait_for_schema():
        logger.error("媒体 worker 等不到 schema，退出")
        await dispose_engine()
        raise SystemExit(1)

    stop = asyncio.Event()

    def _stop(*_: object) -> None:
        stop.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):  # pragma: no cover - 某些平台
            loop.add_signal_handler(sig, _stop)

    logger.info(
        "媒体 worker 启动 env=%s topic=%s 并发=1 handler=%s",
        settings.env,
        _TOPIC,
        _TOPIC in HANDLERS,
    )
    try:
        # 归档由进程入口持有。组合运行时两条循环共用 run_forever 的归档。
        async with archive_events("worker"):
            await _media_worker_loop(stop, poll_seconds=poll_seconds)
    finally:
        with contextlib.suppress(Exception):
            await release_outbox_leases()
        await dispose_engine()


@handler("media.describe")
async def handle_media_describe(payload: dict) -> None:
    """给待描述的媒体证据跑一遍视觉模型。

    拿不到内容时描述留空。下载临时失败限次退避，无效引用停止自动处理。
    """
    from ling.domains.media.describe import MediaDescriber
    from ling.domains.media.service import NON_IMAGE_KINDS, MediaEvidenceService
    from ling.infra.security import SecretBox
    from ling.settings.service import ConfigService

    router = _MEMORY_ROUTER
    if router is None:
        diag.record("media", "media_describe", "skipped", stage="prepare",
                    code="router_unavailable", called=False, owner_only=True)
        logger.info("媒体描述跳过：模型路由未就绪")
        return

    settings = get_settings()
    limit = int(payload.get("limit") or 5)
    described = failed = permanent = blocked = 0
    aborted = False
    async with session_scope() as session:
        service = MediaEvidenceService(session, actor_id=settings.actor_id)
        # 按图片队列的同一条件选窗口，避免纯语音或视频占满窗口名额。
        for window_id in await service.windows_with_pending(limit=10, exclude_kinds=NON_IMAGE_KINDS):
            async def source_connector(window_id: str = window_id) -> object | None:
                from ling.infra.models import Window

                async with session_scope() as lookup:
                    window = await lookup.get(Window, window_id)
                if window is None:
                    return None
                return await _connector_for_window(window)

            describer = MediaDescriber(
                service=service,
                before_io=session.commit,
                fetch_media=make_media_fetcher(
                    None, connector_loader=source_connector,
                    media_root=settings.data_dir / "media", max_bytes=settings.max_body_bytes,
                ),
                router=router,
                config_reader=ConfigService(
                    session, SecretBox(settings), test_mode_default=settings.test_mode,
                    persona_id=settings.persona_id,
                ),
            )
            outcome = await describer.describe_pending(window_id=window_id, limit=limit)
            described += outcome.described
            failed += outcome.failed
            permanent += outcome.permanent_failures
            blocked += outcome.blocked
            if outcome.last_error:
                logger.info("媒体描述部分失败 %d 条", outcome.failed)
            if outcome.aborted:
                # 模型/配置侧错误（401、密钥缺失、职责未绑定）：**换窗口也一样失败**，
                # 继续遍历只是把同样的调用再打一遍。整轮停在这里，证据都还在
                # 队列里，配置修好后的下一轮会自然重来。
                aborted = True
                break

    if described or failed:
        # Per-item errors are emitted by MediaDescriber. This is the batch
        # outcome after commit, including business refusals in failed.
        status = ("succeeded" if not failed else "partial" if described else
                  "denied" if blocked == failed else "failed")
        diag.record("media", "media_describe", status, stage="batch",
                    code="media_config_unavailable" if aborted else "",
                    count=described + failed, owner_only=True)
        logger.info("媒体描述：成功 %d 条，失败 %d 条", described, failed)
    if aborted:
        logger.warning(
            "媒体描述整轮中止：视觉模型不可用或配置有误（见上一条 WARNING）。"
            "证据**没有**被标成终态，仍留在队列里；修好配置后会重试。"
        )
    if permanent:
        logger.warning("媒体描述：%d 条引用不可用，已停止自动重试", permanent)
    if blocked:
        # 业务拒绝（撤权、过期）也落了终态，但**不是**引用不可用。
        # 不单独说一句的话，运维会把它当成"引用坏了"去查文件。
        logger.info(
            "媒体描述：%d 条因授权/过期被跳过并标记终态（重新授权后需要人工恢复）",
            blocked,
        )


@handler("proactive.dispatch")
async def handle_proactive_dispatch(
    payload: dict, *, continuation: ContactContinuation | None = None,
    contact_connector: Callable[..., Awaitable[ChannelConnector | None]] | None = None,
    only_opportunity_id: str | None = None,
) -> None:
    """按已发布配置和投递限制处理有草稿的主动候选。"""
    from ling.domains.proactive.dispatch import dispatch_pending
    from ling.infra.security import SecretBox
    from ling.kernel.continuity_sharing import share_decision
    from ling.settings.service import ConfigService

    settings = get_settings()
    async with session_scope() as session:
        config = ConfigService(
            session,
            SecretBox(settings),
            test_mode_default=settings.test_mode,
            persona_id=settings.persona_id,
        )
        # 时区**必须走同一份解析**（DB 偏好 > env > 默认）。多用户部署里
        # 每个人的"今天"不同：逐个 subject 的偏好放进 mapping，没设过的人
        # 回退到实例子级默认，绝不借用别人的时区。
        from ling.settings.user_preferences import (
            load_user_timezone,
            owner_subject_id,
            timezone_by_subject,
        )

        instance_timezone, _tz_source = await load_user_timezone(
            session,
            subject_id=await owner_subject_id(session),
            env=settings.user_timezone,
        )

        async def deliver_voice(opportunity, window, connector) -> str:
            from ling.capabilities.voice_reply import VoiceReplyService, record_voice_reply
            from ling.contracts.v1 import Origin
            from ling.domains.conversation.service import ConversationService
            from ling.domains.proactive.binding import target_fingerprint
            from ling.domains.proactive.dispatch import bound_delivery_target_allowed
            from ling.infra.models import Message, ProactiveDraftBinding

            binding = await session.get(ProactiveDraftBinding, opportunity.id)
            selected_target = target_fingerprint(window)
            selected_channel = str(window.channel)
            if binding is not None and not await bound_delivery_target_allowed(
                session, opportunity_id=opportunity.id, window_id=window.id, config_reader=config,
                channel=selected_channel, expected_target=selected_target,
            ):
                return "target_unavailable"

            effective = await config.effective()
            voice = VoiceReplyService(session, settings=settings)
            conversation = ConversationService(session, actor_id=settings.actor_id)
            script = str(opportunity.draft_text or "")
            source_bound = opportunity.target_window_id is not None
            view = await conversation.add_message(
                window.id,
                role="actor",
                text="" if source_bound else script,
                turn_id=f"proactive_{opportunity.id}",
                origin=Origin.simulated,
            )
            message = cast(Message, await session.get(Message, view.message_id))
            message.output_modality = "voice"
            message.speech_state = "pending"
            # The next authorization check locks this window in another transaction.
            # Commit first so this message's window update cannot block that check.
            await session.commit()
            prepared = await voice.prepare(effective, secret_reader=config.read_secret)
            if prepared is None:
                message.speech_state = "failed"
                await record_voice_reply(session, message)
                await session.commit()
                return "failed"

            async def allowed() -> bool:
                if connector is not None and getattr(connector, "_ling_runtime_active", True) is False:
                    return False
                valid = await _proactive_voice_allowed(
                    session,
                    opportunity_id=opportunity.id,
                    window_id=window.id,
                    subject_id=opportunity.subject_id,
                    config_reader=config,
                )
                if valid and source_bound:
                    block = await share_decision(session, opportunity, now=utcnow())
                    if block is not None:
                        if block.terminal:
                            opportunity.draft_text = None
                        opportunity.last_gate_allowed = False
                        opportunity.last_gate_reasons = [block.reason]
                        opportunity.last_gate_at = utcnow()
                        return False
                if valid and binding is not None:
                    return await bound_delivery_target_allowed(
                        session, opportunity_id=opportunity.id, window_id=window.id, config_reader=config,
                        channel=selected_channel, expected_target=selected_target,
                    )
                return valid

            try:
                if not await voice.synthesize(
                    message,
                    prepared=prepared,
                    subject_id=opportunity.subject_id,
                    allowed=allowed,
                    speech_text=script,
                ):
                    await record_voice_reply(session, message)
                    await session.commit()
                    return "failed"
                if not await allowed():
                    message.speech_delivery_state = "cancelled"
                    if message.audio_asset_id:
                        await voice.media.soft_delete(message.audio_asset_id, reason="reply_cancelled")
                        message.audio_asset_id = None
                    await record_voice_reply(session, message)
                    await session.commit()
                    return "failed"
                message.text = script
                if connector is None:
                    message.speech_delivery_state = "delivered"
                    await record_voice_reply(session, message)
                    await session.commit()
                    return "delivered"
                if getattr(connector, "_onebot_worker", False):
                    # Expose the completed, window-bound asset to the API. The API
                    # independently checks the current opportunity before dispatch.
                    await session.commit()
                delivered = await voice.deliver(
                    message,
                    connector=connector,
                    window_ref=window.platform_reference,
                    subject_id=opportunity.subject_id,
                    is_group=False,
                )
                await session.commit()
                return "delivered" if delivered else str(message.speech_delivery_state or "failed")
            except asyncio.CancelledError:
                await record_voice_reply(session, message)
                await session.commit()
                raise
            except Exception as exc:  # noqa: BLE001 - external send may have taken effect
                if message.speech_state != "ready":
                    message.speech_state = "failed"
                message.speech_delivery_state = (
                    "uncertain" if connector is not None else "failed"
                )
                await record_voice_reply(session, message)
                await session.commit()
                logger.warning(
                    "主动语音失败 opportunity=%s type=%s", opportunity.id, type(exc).__name__
                )
                return str(message.speech_delivery_state)

        stats = await dispatch_pending(
            session,
            actor_id=settings.actor_id,
            connector=None,
            connector_for_window=contact_connector or _group_reply_connector,
            deliver_to_web=True,
            config_reader=config,
            subject_timezone=instance_timezone,
            subject_timezones=await timezone_by_subject(session),
            voice_dispatch=deliver_voice,
            review_share=lambda row, moment: share_decision(
                session, row, now=moment, continuation=continuation,
            ),
            only_opportunity_id=continuation.action_id if continuation else only_opportunity_id,
            only_reason=payload.get("only_reason"),
        )
    if stats.get("skipped"):
        # 门控跳过要写清**为什么**：勿扰时段、日限额、没有会话…
        # 这些是"她今天没主动找你"的全部原因，不记就只能猜。
        emit_event(
            logger,
            logging.INFO,
            event_name="proactive_dispatch_skipped",
            message="主动投递被门控跳过",
            attributes={
                "reason_code": str(stats["skipped"])[:120],
                "considered": stats.get("considered"),
            },
        )
    elif stats.get("sent") or stats.get("failed") or stats.get("rejected"):
        emit_event(
            logger,
            logging.INFO if not stats.get("failed") else logging.WARNING,
            event_name="proactive_dispatched",
            message="主动投递完成",
            attributes={
                "sent": stats.get("sent"),
                "failed": stats.get("failed"),
                "rejected": stats.get("rejected"),
                "considered": stats.get("considered"),
            },
        )


@handler("proactive.draft")
async def handle_proactive_draft(
    payload: dict, *, continuation: ContactContinuation | None = None,
    model_router: ModelRouter | None = None,
    contact_connector: Callable[..., Awaitable[ChannelConnector | None]] | None = None,
    only_opportunity_id: str | None = None,
) -> None:
    """给主动候选生成开场白。**只生成、不发送。**

    主动联系的派发整段原本缺失。直接上线"发送"太冒险——用户没法判断
    "她今天为什么突然找我"。所以先让草稿可观察：生成出来存进 draft_text，
    让人看到"她会说什么"，确认之后再开真发送。
    """
    from ling.domains.proactive.bound_draft import draft_bound_pending
    from ling.infra.security import SecretBox
    from ling.settings.service import ConfigService

    router = model_router if model_router is not None else _MEMORY_ROUTER
    if router is None:
        emit_event(
            logger,
            logging.WARNING,
            event_name="proactive_draft_skipped",
            message="草稿生成跳过：模型路由未就绪",
            attributes={"reason_code": "model_router_unavailable"},
        )
        return

    settings = get_settings()
    async with session_scope() as session:
        config = ConfigService(
            session,
            SecretBox(settings),
            test_mode_default=settings.test_mode,
        )
        async def proactive_voice_help(window, snapshot, channel_audio) -> tuple[str, bool]:  # noqa: ANN001, ARG001
            from ling.capabilities.voice_reply import VoiceReplyService, voice_help

            if not channel_audio:
                return "当前没有语音投递渠道。只生成文字草稿，不得输出 [speak]。", False
            async with session_scope() as voice_session:
                reader = config.with_session(voice_session)
                prepared = await VoiceReplyService(voice_session, settings=settings).prepare(
                    snapshot.config,
                    secret_reader=reader.read_secret,
                )
            if prepared is None:
                return "语音合成未配置可用音色。只生成文字草稿，不得输出 [speak]。", False
            return voice_help(snapshot.config.dialogue.voice_willingness), True

        def interpret_proactive_draft(text: str) -> tuple[str, str, bool]:
            from ling.capabilities.expression_choice import parse_speak_choice

            choice = parse_speak_choice(text)
            return (
                choice.text,
                "voice" if choice.speak else "text",
                bool(choice.explicit and choice.rejected),
            )

        from functools import partial

        from ling.kernel.continuity_sharing import activity_draft_context
        from ling.kernel.intent_handoff import speech_source_available

        async def continuation_target(window: Window) -> ChannelConnector | None:
            if contact_connector is None:
                return await _connector_for_window(window)
            return await contact_connector(
                str(window.channel), window.platform_reference, instance_key=window.trusted_instance_key,
            )

        stats = await draft_bound_pending(
            intent_source_ok=speech_source_available,
            activity_input=partial(
                activity_draft_context, timezone=settings.user_timezone, continuation=continuation,
            ),
            only_opportunity_id=continuation.action_id if continuation else only_opportunity_id,
            only_reason=payload.get("only_reason"),
            actor_id=settings.actor_id,
            router=router,
            config=config,
            connector_for_window=continuation_target,
            limit=int(payload.get("limit") or 5),
            voice_help_for=proactive_voice_help,
            interpret_draft=interpret_proactive_draft,
        )
    if stats["drafted"] or stats["failed"]:
        logger.info(
            "主动草稿：生成 %d 条、失败 %d 条（候选 %d）",
            stats["drafted"],
            stats["failed"],
            stats["considered"],
        )


async def run_contact_continuation(
    continuation: ContactContinuation, *, model_router: ModelRouter | None = None,
    contact_connector: Callable[..., Awaitable[ChannelConnector | None]] | None = None,
) -> None:
    """A scoped private-turn caller uses the same draft/dispatch/receipt as the timer."""
    from ling.domains.proactive.sources import REASON_SCHEDULE_CONTACT
    from ling.infra.models import ProactiveOpportunity
    from ling.kernel.continuity_sharing import continuation_current

    async with session_scope() as session:
        row = await session.get(ProactiveOpportunity, continuation.action_id)
        if row is None or not await continuation_current(
            session, row, now=utcnow(), turn=continuation,
        ):
            return
    scope = {"only_reason": REASON_SCHEDULE_CONTACT, "limit": 1}
    await handle_proactive_draft(
        scope, continuation=continuation, model_router=model_router, contact_connector=contact_connector,
    )
    await handle_proactive_dispatch(scope, continuation=continuation, contact_connector=contact_connector)


@handler("proactive.scheduled")
async def handle_scheduled_contact(payload: dict) -> None:
    """Minute slots can end before the next two independent five-minute sweeps."""
    from ling.domains.proactive.sources import REASON_SCHEDULE_CONTACT
    from ling.infra.models import ProactiveOpportunity
    from ling.kernel.scheduled_contact import (
        collect_independent_contact_opportunities,
        select_public_contact_for_sweep,
    )

    now = utcnow()
    settings = get_settings()
    async with session_scope() as session:
        requires_pick = await collect_independent_contact_opportunities(session, settings=settings, now=now)
    async with session_scope() as session:
        now = utcnow()
        due = await session.scalar(select(ProactiveOpportunity.id).where(
            ProactiveOpportunity.actor_id == settings.actor_id,
            ProactiveOpportunity.reason_code == REASON_SCHEDULE_CONTACT,
            ProactiveOpportunity.state.in_(("candidate", "bound_candidate")),
            ProactiveOpportunity.not_before <= now,
            ProactiveOpportunity.expires_at > now,
        ).limit(1))
    scope = {"only_reason": REASON_SCHEDULE_CONTACT}
    if due:
        # Already-due short slots keep their existing path and priority.
        await handle_proactive_draft(scope)
        await handle_proactive_dispatch(scope)
    if requires_pick and (selected := await select_public_contact_for_sweep(
        settings=settings, clock=utcnow, router=_MEMORY_ROUTER, config_reader=_config_reader,
    )):
        await handle_proactive_draft(scope, only_opportunity_id=selected)
        await handle_proactive_dispatch(scope, only_opportunity_id=selected)



@handler("embedding.backfill")
async def handle_embedding_backfill(payload: dict) -> None:
    """Pick a bounded batch of still-missing, readable vectors across both pools."""
    from itertools import zip_longest

    from sqlalchemy import func

    from ling.domains.memory.providers import build_embedding
    from ling.domains.memory.service import active_source, store_embeddings
    from ling.infra.memory_privacy import open_purge_exists
    from ling.infra.models import MemoryEmbeddingRow, MemoryEpisode, MemoryRow
    from ling.ports.embedding import EmbeddingError

    # **必须和检索侧用同一个来源**：向量行按 `(memory_id, model_id)` 存，
    # 补算若用了环境变量那套、检索却用网页绑定的模型，补出来的向量会被
    # 检索当成"另一个模型的历史数据"直接忽略——补算白跑，而且谁都看不出来。
    async with session_scope() as session:
        config = await _published_config(session)
    embedder = build_embedding(config, secret_reader=_SECRET_CACHE.get)
    if embedder is None:
        diag.record("memory", "embedding_backfill", "skipped", stage="prepare",
                    code="embedding_unavailable", called=False, owner_only=True)
        logger.info("向量补算跳过：未配置 embedding 提供方（网页绑定或 LING_EMBEDDING_*）")
        return
    model_id = str(getattr(embedder, "model_id", "") or "")
    batch = max(1, int(payload.get("batch") or 32))

    def missing(model, content):  # noqa: ANN001, ANN202
        existing = select(MemoryEmbeddingRow.memory_id).where(
            MemoryEmbeddingRow.memory_id == model.id, MemoryEmbeddingRow.model_id == model_id,
        ).exists()
        query = select(model).where(
            ~existing, model.archived_at.is_(None), ~open_purge_exists(model.subject_id),
            func.btrim(content, " \t\r\n\f\v\u3000") != "", active_source(model),
        )
        if model is MemoryRow:
            query = query.where(MemoryRow.retracted.is_(False))
        return query.order_by(model.created_at, model.id).limit(batch)

    async with session_scope() as session:
        assertions = list(await session.scalars(missing(MemoryRow, MemoryRow.text)))
        episodes = list(await session.scalars(missing(MemoryEpisode, MemoryEpisode.summary)))

    # Keep the database connection available while waiting on the provider.
    pools = [assertions, episodes]
    if assertions and episodes and episodes[0].created_at < assertions[0].created_at:
        pools.reverse()
    targets = [
        row for pair in zip_longest(*pools) for row in pair if row is not None
    ][:batch]
    if not targets:
        diag.record("memory", "embedding_backfill", "skipped", stage="select",
                    code="no_candidates", count=0, called=False, owner_only=True)
        return
    diag.record("memory", "embedding_backfill", "started", stage="embed",
                count=len(targets), model_id=model_id, owner_only=True)
    try:
        vectors = await embedder.embed([
            row.text if isinstance(row, MemoryRow) else row.summary for row in targets
        ])
    except EmbeddingError:
        # The next periodic scan selects a new set. It is not a confirmed retry.
        diag.record("memory", "embedding_backfill", "failed", stage="embed",
                    code="embedding_failed", count=len(targets), model_id=model_id,
                    owner_only=True)
        logger.info("向量补算失败（可重试）")
        return
    # Recheck the original text, source, retention and purge state before writing.
    try:
        async with session_scope() as session:
            done = len(await store_embeddings(
                session, model_id=model_id, rows=targets, vectors=vectors,
            ))
    except Exception:
        diag.record("memory", "embedding_backfill", "failed", stage="store",
                    code="embedding_store_failed", model_id=model_id, owner_only=True)
        raise
    # store_embeddings returns eligible rows, including insert conflicts.
    # Do not claim an insert count or that a previous batch has been repaired.
    diag.record("memory", "embedding_backfill", "succeeded" if done else "skipped",
                stage="store", code="eligibility_changed" if done < len(targets) else "",
                model_id=model_id, count=done, owner_only=True)
    if done:
        logger.info("向量补算：复核通过 %d 条", done)


async def _channel_capabilities(
    channel: str, window_ref: str, *, instance_key: tuple[str, str] | None = None,
) -> CapabilityDescriptor | None:
    """这一轮所在渠道的能力声明（喂给 `ContextCompiler` 决定提示词能列哪些动作）。

    ``None`` 表示**没有外部渠道**（Web 面板 / 内部直发，见 `channel in {"", "web"}`
    那条分支：落库即送达，没有平台可调）。它不是"忘了传"——提示词据此不列任何
    渠道动作，因为那些动作在 Web 上无处执行。

    能力取自**连接器自己的声明**（`connector.capabilities()`），不是别处查表：
    查表就等于又维护一份"哪个渠道支持什么"，而那份表迟早和连接器漂移。
    """
    if instance_key is not None:
        connector = await _group_reply_connector(channel, window_ref, instance_key=instance_key)
    else:
        connector = await _group_reply_connector(channel, window_ref)
    if connector is None:
        return None
    caps = getattr(connector, "capabilities", None)
    return caps() if callable(caps) else None


async def _window_channel_capabilities(window_id: str) -> CapabilityDescriptor | None:
    """按 `window_id` 查出窗口渠道，再取该渠道的能力声明。

    只被"手里只有 window_id、没有 window 对象"的路径用（延后回复）。
    查不到窗口时返回 ``None``（按无渠道处理）——不能因此让整轮失败：
    能力只影响提示词**列什么**，不该影响这一轮能不能跑。
    """
    from ling.infra.models import Window

    try:
        async with session_scope() as session:
            window = await session.get(Window, window_id)
    except Exception:  # noqa: BLE001 - 取不到能力就按无渠道处理，不阻断本轮
        return None
    if window is None:
        return None
    return await _channel_capabilities(
        str(window.channel or ""), window.platform_reference,
        instance_key=window.trusted_instance_key,
    )


async def _group_reply_connector(
    channel: str, window_ref: str, *, instance_key: tuple[str, str] | None = None,
) -> ChannelConnector | None:
    """解析窗口所属的已发布连接器，历史窗口按命名空间查找。"""
    from ling.capabilities.channels import load_window_connector

    try:
        if instance_key is not None:
            return await load_window_connector(channel, window_ref, instance_key=instance_key)
        return await load_window_connector(channel, window_ref)
    except Exception:  # noqa: BLE001 - 单个实例不可用时保留任务，后续重试
        logger.warning("窗口连接器暂不可用 channel=%s", channel, exc_info=False)
        return None


async def _connector_for_window(window: Window) -> ChannelConnector | None:
    channel = str(window.channel or "")
    if window.trusted_instance_key is not None:
        return await _group_reply_connector(
            channel, window.platform_reference, instance_key=window.trusted_instance_key,
        )
    return await _group_reply_connector(channel, window.platform_reference)


def _group_account_matches(window: Window, connector: ChannelConnector) -> bool | None:
    """A legacy namespace alone cannot establish which account received the message."""
    configured = getattr(connector, "configured_account_id", None)
    if not window.platform_account_ref or not configured:
        return None
    return configured == window.platform_account_ref


async def _verified_group_source(session, window: Window, message_id: str | None) -> bool:
    """Check the worker's own sender as well as the API's current inbound connection."""
    from ling.infra.models import Message, OneBotRecoveryReceiver
    from ling.kernel.onebot_group_pilot import current_worker_source
    from ling.kernel.onebot_recovery import _account_digest

    if message_id and not await session.scalar(select(Message.id).where(
        Message.id == message_id, Message.window_id == window.id, Message.role == "user",
        Message.retracted_at.is_(None), Message.recalled_at.is_(None), Message.memory_hidden_at.is_(None),
        Message.recovery_record_only.is_(False),
    )):
        return False
    if not await current_worker_source(session, window, message_id):
        return False
    if window.channel != "onebot" or window.origin_instance_id is None:
        return True
    bound = await session.get(OneBotRecoveryReceiver, (window.actor_id, window.origin_instance_id))
    if bound is None:
        return True
    connector = await _connector_for_window(window)
    verify = getattr(connector, "verified_recovery_receiver", None)
    account = await verify(refresh=True) if callable(verify) else None
    return bool(account and _account_digest(account) == bound.account_digest
                and await current_worker_source(session, window, message_id))


async def _proactive_voice_allowed(
    session,
    *,
    opportunity_id: str,
    window_id: str,
    subject_id: str,
    config_reader: object,
) -> bool:
    from ling.infra.models import ProactiveOpportunity, Window

    opportunity = await session.get(ProactiveOpportunity, opportunity_id, populate_existing=True)
    window = await session.get(Window, window_id, populate_existing=True)
    expires_at = opportunity.expires_at if opportunity is not None else None
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    valid = bool(
        opportunity is not None
        and opportunity.state == "dispatching"
        and expires_at is not None
        and expires_at > utcnow()
        and window is not None
        and not window.archived
        and str(window.subject_id) == subject_id
    )
    if not valid:
        return False

    from typing import cast

    from ling.infra.db import short_session_scope
    from ling.settings.service import ConfigService
    from ling.settings.window_policy import lock_dialogue_config

    async with short_session_scope() as current_session:
        await lock_dialogue_config(current_session)
        current = await cast(ConfigService, config_reader).with_session(current_session).effective()
        return bool(current.dialogue.proactive_delivery_enabled)


async def _focused_reply_source(session, config, window, result):
    """Return the local platform id only if the full approved batch is still live."""
    from ling.domains.attention.focused import (
        FOCUSED_ACCOUNT_KEY,
        FOCUSED_PICKED,
        FOCUSED_SOURCE_TTL,
    )
    from ling.domains.conversation.service import PLATFORM_MESSAGE_ID_SCOPE
    from ling.infra.models import IdempotencyKey, Message, Window
    from ling.kernel.access import check_access
    from ling.kernel.group_focus import focused_mode
    from ling.kernel.visibility import group_id_from_window_ref

    if not await _group_reply_delivery_enabled(config):
        return None
    settings = get_settings()
    current = await session.get(Window, window.id, populate_existing=True)
    if (
        focused_mode(settings, current) != "on"
        or current is None or not current.platform_reference
        or not result.speaker_subject_id or result.target_message_id not in result.read_message_ids
    ):
        return None
    sources = (await session.scalars(select(Message).where(
        Message.window_id == current.id, Message.role == "user",
        Message.id.in_(result.read_message_ids), Message.attention_state == "seen",
        Message.retracted_at.is_(None), Message.memory_hidden_at.is_(None),
    ).execution_options(populate_existing=True))).all()
    if len(sources) != len(set(result.read_message_ids)):
        return None
    group_id = group_id_from_window_ref(current.platform_reference)
    if not group_id:
        return None
    accounts = dict((await session.execute(select(IdempotencyKey.key, IdempotencyKey.result_ref).where(
        IdempotencyKey.scope == FOCUSED_ACCOUNT_KEY,
        IdempotencyKey.key.in_(result.read_message_ids),
    ))).all())
    if any(not accounts.get(item.id) or not check_access(
        accounts[item.id], mode=settings.access_mode, allow_list=settings.access_list,
        group_id=group_id, allow_groups=settings.access_groups,
    ).allowed for item in sources):
        return None
    source = next((msg for msg in sources if msg.id == result.target_message_id), None)
    if (
        source is None or source.sender_subject_id != result.speaker_subject_id
        or source.handled_reason != FOCUSED_PICKED
        or source.created_at < utcnow() - FOCUSED_SOURCE_TTL
    ):
        return None
    return await session.scalar(select(IdempotencyKey.result_ref).where(
        IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE,
        IdempotencyKey.key == source.id,
    ))


async def _claim_focused_reply(session, window_id: str, message_id: str) -> bool:
    from sqlalchemy.dialects.postgresql import insert

    from ling.infra.models import IdempotencyKey
    from ling.infra.security import new_id

    claim = await session.scalar(insert(IdempotencyKey).values(
        id=new_id("idem"), scope="group_participation", key=message_id, result_ref=window_id,
    ).on_conflict_do_nothing(
        index_elements=[IdempotencyKey.scope, IdempotencyKey.key],
    ).returning(IdempotencyKey.id))
    # Persist before generation and any network send. Unknown outcomes never auto-retry.
    await session.commit()
    return claim is not None


@dataclass
class _GroupReplyEvidence:
    status: str = "generation_failed"
    reason: str = "no_deliverable_output"
    turn_id: str | None = None
    parts_sent: int | None = None
    parts_total: int | None = None

    def receipt_progress(self, sent: int, total: int, *, uncertain: bool = False) -> None:
        self.parts_sent, self.parts_total = sent, total
        if uncertain:
            self.status, self.reason = "delivery_unknown", "delivery_uncertain"
        elif sent == total:
            self.status, self.reason = "delivered", "delivery_confirmed"
        elif sent:
            self.status, self.reason = "send_failed", "delivery_partial"
        else:
            self.status, self.reason = "send_failed", "delivery_not_confirmed"


async def _deliver_focused_reaction(
    session, config, window, result, *, evidence: _GroupReplyEvidence | None = None,
) -> tuple[bool | None, str]:
    from ling.capabilities.delivery import DeliveryService
    from ling.contracts.v1 import EmojiLikeAction
    from ling.infra.security import new_id
    from ling.kernel.onebot_group_pilot import current_worker_source
    from ling.ports.channel import OutboundMessage

    if not await current_worker_source(session, window, result.target_message_id):
        return None, "group_reply_source_unavailable"
    platform_id = await _focused_reply_source(session, config, window, result)
    if not platform_id:
        return None, "focus_no_longer_available"
    connector = await _connector_for_window(window)
    if connector is None or not connector.capabilities().supports_emoji_like:
        return None, "reaction_unsupported"
    if not await _claim_focused_reply(session, window.id, result.target_message_id):
        return None, "participation_already_claimed"
    if await _focused_reply_source(session, config, window, result) != platform_id:
        return None, "focus_no_longer_available"
    outcome = await DeliveryService(session).deliver(
        connector=connector,
        message=OutboundMessage(
            operation_id=new_id("op"), window_ref=window.platform_reference,
            is_group=True, text="", actions=[EmojiLikeAction(message_ref=platform_id, emoji_id="👍")],
        ),
        actor_id=window.actor_id, subject_id=result.speaker_subject_id,
        plan_id=f"focus_{result.target_message_id}", part_ordinal=1,
    )
    if evidence is not None:
        evidence.receipt_progress(int(outcome.delivered), 1, uncertain=outcome.state.value == "uncertain")
    return outcome.delivered, "" if outcome.delivered else outcome.state.value


async def _reply_in_group_window(  # noqa: ANN001
    *,
    session,
    config,
    window,
    result,
    runtime_snapshot=None,
    evidence: _GroupReplyEvidence | None = None,
    qq_browse=None,
    allow_delivery: bool = True,
) -> tuple[bool, str]:
    """把「决定回了」变成「真的发出去了」：生成 → 投递。

    返回 ``(是否送达, 未送达原因)``。**任何一步没成都不返回 True**——
    调用方据此决定要不要记 `replied`，以及是否把记录改成 `reply_failed`。

    为什么生成/投递要放在这里而不是 attention 域：`poll_window` 的职责是
    "刷到没有、要不要接"，它跑在自己那个事务里、也受租约保护。生成要调模型
    （几十秒）、投递要拿平台回执，把这两件事塞进那条事务会让游标行一直
    `FOR UPDATE` 锁着，还会让"决策"和"结果"共用一个返回值。

    群聊的自然分段与接入器即时回复使用同一套规则。
    """
    from ling.domains.conversation.service import ConversationService, ReplyReceiptTarget
    from ling.infra.security import new_id
    from ling.kernel.turn import CancelRegistry, StagedReply, TurnCoordinator
    from ling.settings.window_policy import (
        record_conversation_attempt_snapshot,
        runtime_window_snapshot,
    )

    if not await _verified_group_source(session, window, getattr(result, "target_message_id", None)):
        if evidence is not None:
            evidence.status, evidence.reason = "rule_skip", "group_reply_source_unavailable"
        return False, "群消息来源已变化"
    settings = get_settings()
    router = _MEMORY_ROUTER
    if router is None:
        if evidence is not None:
            evidence.status, evidence.reason = "provider_failed", "provider_unavailable"
        return False, "模型路由未就绪"

    # 生成用的 subject 是**最近开口的那个人**：群窗口的 subject 是主人，
    # 拿它当"对谁"是错误归属（与决策侧取 speaker 保持一致）。
    is_focused = bool(getattr(result, "focused", False))
    focus_platform_id = None
    if is_focused:
        focus_platform_id = await _focused_reply_source(session, config, window, result)
        if not focus_platform_id or not await _claim_focused_reply(session, window.id, result.target_message_id):
            if evidence is not None:
                evidence.status, evidence.reason = "rule_skip", "group_reply_source_unavailable"
            return False, "接话对象已失效或这次参与已认领"
        subject_id = result.speaker_subject_id
    else:
        subject_id = result.speaker_subject_id or window.subject_id
    snapshot = runtime_snapshot or await runtime_window_snapshot(config, window.id)
    effective = snapshot.config
    from ling.kernel.qq_browse import QQBrowse

    qq_browse = await QQBrowse.for_group_batch(
        session, window, result, router, effective, qq_browse, _connector_for_window,
        settings=settings,
    )

    # Only the ordinary reply may use the current group's verified history.
    # A focused message or a browse-only turn has a narrower audience.
    reply_connector = await _connector_for_window(window) if allow_delivery and not is_focused else None
    group_history = None
    if (
        reply_connector is not None and getattr(result, "decision", None) in {"replied", "speak_selected"}
        and (not window.trusted_instance_key
             or getattr(reply_connector, "_ling_instance_key", None) == window.trusted_instance_key)
        and (not window.platform_account_ref or _group_account_matches(window, reply_connector) is True)
    ):
        from ling.kernel.group_history import verified_history

        group_history = await verified_history(
            session, window=window, window_ref=window.platform_reference,
            connector=reply_connector, policy=effective.memory,
        )

    conversation = ConversationService(session, actor_id=settings.actor_id)
    turn = await conversation.create_turn(
        window.id,
        client_turn_id=f"focus_{result.target_message_id}" if is_focused else new_id("attn"),
        config_revision=effective.revision,
    )
    if evidence is not None:
        evidence.turn_id = turn.id
    group_interest = getattr(result, "group_interest", None)
    if group_interest is not None:
        turn.group_interest = group_interest
    reply_attempt = int(turn.attempt or 1)
    await record_conversation_attempt_snapshot(
        session,
        turn_id=turn.id,
        attempt=reply_attempt,
        snapshot=snapshot,
    )
    # 轮次任务跑在**自己的会话**里（`TurnCoordinator._execute` 用 session_scope），
    # 必须先提交，否则它看不到刚建的 turn 行——与 `InboundBridge` 同一条约束。
    await session.commit()

    coordinator = TurnCoordinator(
        unified_actions=True,
        capability_resolver=_connector_for_window,
        settings=settings,
        router=router,
        actor_id=settings.actor_id,
        persona_id=snapshot.persona,
        cancels=CancelRegistry(),
        stage_reply_for_delivery=is_focused or not allow_delivery,
        stage_group_text=window.channel in {"onebot", "qqbot"},
        poll_target_message_id=result.target_message_id,
        deliver_gate=lambda: _verified_group_source(session, window, getattr(result, "target_message_id", None)),
        # 群聊自动回复同样走记忆检索：没有这个读取器就只能用环境变量那套。
        secret_reader=_SECRET_CACHE.get,
    )
    queue = await coordinator.run_turn(
        window_id=window.id,
        subject_id=subject_id,
        turn_id=turn.id,
        # 这一批消息在 poll 之前就已经落库，会作为窗口历史进上下文；
        # 这里把批次文本作为"她正在回什么"的输入。
        user_text=result.batch_text,
        focus_only=is_focused,
        recall_connector=reply_connector,
        group_history=group_history,
        current_message_platform_id=focus_platform_id,
        **({"qq_browse": qq_browse} if qq_browse is not None else {}),
        **({"jargon_audience": result.jargon_audience} if getattr(result, "jargon_audience", None) else {}),
        config=effective,
        persona_id=snapshot.persona,
        # 群回复发生在窗口所属渠道上，能力取自该渠道的连接器声明。
        channel_capabilities=await _channel_capabilities(
            str(window.channel or ""), window.platform_reference,
            instance_key=window.trusted_instance_key,
        ),
    )

    reply_text = ""
    staged_reply: StagedReply | None = None
    reply_message_id: str | None = None
    state = "unknown"
    expression: dict | None = None
    actions: list[LightInteractionAction] = []
    reply_target: ReplyTarget | None = None
    failure = ""
    from ling.kernel.marker_stream import read_light_interactions
    from ling.kernel.platform_turn import platform_events, remember_check

    target = ReplyReceiptTarget(window.id, turn.id, reply_attempt, None)
    async for event in platform_events(queue, target=target, actor_id=settings.actor_id, subject_id=subject_id, timeout=180.0):
        name, data = event.event, cast(dict, event.data)
        if name == "turn.receipts":
            if evidence is not None:
                evidence.receipt_progress(data["parts_sent"], data["parts_total"],
                                          uncertain=data["parts_sent"] != data["parts_total"])
            if data["parts_sent"] == data["parts_total"]:
                return True, ""
        if name in {"turn.checking", "turn.timeout", "turn.receipts"}:
            if evidence is not None:
                evidence.status, evidence.reason = "waiting", "turn_checking"
            await remember_check(
                session, target=target, actor_id=settings.actor_id, subject_id=subject_id, window=window,
                source_id=result.target_message_id, poll_id=getattr(result, "poll_log_id", None),
            )
            return False, "正在核对群聊回复"
        if name in {"turn.superseded", "turn.deferred"}:
            if evidence is not None:
                evidence.status, evidence.reason = "rule_skip", name
            return False, "群回复轮次已变化或延后"
        if name in {"turn.completed", "turn.stopped", "turn.failed"}:
            state = str(data.get("state") or name)
            message = data.get("message") or {}
            reply_text = str(message.get("text") or "")
            reply_message_id = message.get("message_id")
            draft = data.get("staged_reply")
            if isinstance(draft, StagedReply):
                if draft.attempt != reply_attempt:
                    return False, "群回复轮次已变化"
                staged_reply = draft
                reply_message_id = draft.message_id
                reply_text = draft.text
            expression = data.get("expression") or expression
            actions, reply_target = read_light_interactions(data)
            if name == "turn.completed" and data.get("decision") == "recall" and data.get("recall_result"):
                recall = data["recall_result"]
                if evidence is not None:
                    evidence.status, evidence.reason = "model_silence", f"self_recall_{recall['state']}"
                return False, recall["note"]
            if data.get("decision") == "deferred_by_floor":
                if evidence is not None:
                    evidence.status, evidence.reason = "rule_skip", "deferred_by_floor"
                return False, "本轮未取得发言权"
            if evidence is not None and data.get("decision") == "silence":
                action = getattr(qq_browse, "participation", None)
                evidence.status, evidence.reason = "model_silence", (
                    f"group_{action}" if action else "model_chose_silence"
                )
            if name == "turn.failed":
                if evidence is not None:
                    from ling.kernel.bridge import _PROVIDER_FAILURE_CODES

                    error = data.get("error")
                    code = error.get("code") if isinstance(error, dict) else None
                    if isinstance(code, str) and code in _PROVIDER_FAILURE_CODES:
                        evidence.status, evidence.reason = "provider_failed", code
                # 与入站桥同一段说明（`describe_turn_failure`）：``ModelError``
                # 那条路不填 ``detail``，只读 detail 会让日志只剩
                # 「失败：turn.failed |」——用户无从知道该改密钥、模型名还是额度。
                from ling.kernel.turn import describe_turn_failure

                failure = describe_turn_failure(data)
                logger.warning(
                    "群聊回应轮次 %s 失败（%s）：%s", turn.id, state, failure
                )
    if evidence is not None and evidence.status == "model_silence":
        return False, ""
    if state != "completed":
        return False, failure or "本轮没有完成"
    if qq_browse is not None and qq_browse.chosen_source:
        # The initial page anchor only determines what to show. The model may
        # explicitly address an earlier participant on the same admitted page.
        from dataclasses import replace

        chosen_id, subject_id = qq_browse.chosen_source
        result = replace(result, target_message_id=chosen_id, speaker_subject_id=subject_id)
    if not allow_delivery:
        if evidence is not None:
            evidence.status, evidence.reason = "rule_skip", "group_reply_delivery_disabled"
        return False, "本轮只查看，没有对外发送"
    if is_focused:
        if staged_reply is None:
            why = f"state={state}" + (f"，{failure}" if failure else "")
            return False, f"生成没有产出文本（{why}）"
        if staged_reply.chose_voice:
            return False, "试点轮询只支持文字"
        if await _focused_reply_source(session, config, window, result) != focus_platform_id:
            return False, "接话对象已经变化"
        # This pilot emits only a text reply or a separately chosen light action.
        # Never let generated markers redirect it to a different participant.
        expression = {}
        actions = []
        if reply_target is not None:
            if reply_target.message_ref != focus_platform_id:
                return False, "引用与选择对象不一致"
            reply_target = ReplyTarget(message_ref=focus_platform_id)

    if not await _verified_group_source(session, window, getattr(result, "target_message_id", None)):
        if evidence is not None:
            evidence.status, evidence.reason = "rule_skip", "group_reply_source_unavailable"
        return False, "群消息来源已变化"
    from ling.capabilities.voice_reply import VoiceReplyService
    from ling.infra.group_budget import reserve_turn, settle_turn
    from ling.infra.models import Message, Window

    def memory_gate(
        sources: list[str] | tuple[str, ...] | None, sender: object,
    ) -> Callable[[], Awaitable[bool]] | None:
        from ling.kernel.pending_reply import projections_current, uses_projection

        if not sources or not uses_projection(sources):
            return None
        refs, target_ref = tuple(sources), window.platform_reference

        async def still_visible() -> bool:
            # The speaker can remain visible even when a different input to a
            # shared recollection was withdrawn during typing or speech synthesis.
            current = await session.get(Window, window.id, populate_existing=True)
            if not current or current.platform_reference != target_ref:
                return False
            shared: frozenset[str] = frozenset()
            if group_history is not None and group_history.window_id == window.id:
                from ling.kernel.group_history import verified_history

                proof = await verified_history(
                    session, window=current, window_ref=target_ref, connector=sender, policy=effective.memory,
                )
                if proof:
                    shared = group_history.source_ids & proof.source_ids
            return await projections_current(
                session, sources=refs, subject_id=subject_id, window_id=window.id, group_sources=shared,
            )

        return still_visible

    async def admit_group_send(*, speaking: bool = True) -> bool:
        if not await session.scalar(select(Turn.id).where(
            Turn.id == turn.id, Turn.window_id == window.id, Turn.attempt == reply_attempt,
        )):
            return False
        # A stale poll must not take a newer message's receipt or another speaker's identity.
        target = getattr(result, "target_message_id", None)
        if (runtime_snapshot is not None and not await _group_reply_delivery_enabled(config)):
            if evidence is not None:
                evidence.status, evidence.reason = "rule_skip", "group_reply_delivery_disabled"
            return False
        if not is_focused and target and not await _claim_focused_reply(session, window.id, target):
            if evidence is not None:
                evidence.status, evidence.reason = "rule_skip", "group_reply_source_unavailable"
            return False
        limit = effective.dialogue.group_turn_budget
        if runtime_snapshot is not None:
            from ling.kernel.group_participation import same_group_persona

            latest = await runtime_window_snapshot(config, window.id)
            if (latest.resolved.persona_id.value != snapshot.resolved.persona_id.value
                    or not same_group_persona(snapshot, latest, revision=snapshot.persona_revision)
                    or latest.instance_id != snapshot.instance_id or latest.instance_scope != snapshot.instance_scope):
                if evidence is not None:
                    evidence.status, evidence.reason = "rule_skip", "group_identity_changed"
                return False
            limit = latest.config.dialogue.group_turn_budget
        if speaking and not await reserve_turn(session, window.id, turn.id, limit=limit):
            if evidence is not None:
                evidence.status, evidence.reason = "rule_skip", "group_budget_exceeded"
            return False
        return True

    receipt_target = ReplyReceiptTarget(window.id, turn.id, reply_attempt, reply_message_id)
    voice_message = await session.scalar(
        select(Message)
        .where(
            Message.turn_id == turn.id, Message.window_id == window.id, Message.role == "actor",
            Message.id == reply_message_id, Message.attempt == reply_attempt,
            Message.output_modality == "voice",
        )
        .order_by(Message.sequence.desc())
        .limit(1)
    )
    if voice_message is not None:
        if is_focused:
            return False, "试点轮询只支持文字"
        channel = str(window.channel or "")
        if channel in {"", "web"}:
            if evidence is not None and voice_message.speech_state == "ready":
                evidence.status, evidence.reason = "delivered", "group_reply_web_visible"
            return voice_message.speech_state == "ready", ""
        connector = await _connector_for_window(window)
        if connector is None:
            if evidence is not None:
                evidence.status, evidence.reason = "send_failed", "connector_unavailable"
            return False, "语音来源实例当前不可用"
        if window.trusted_instance_key is None and _group_account_matches(window, connector) is False:
            if evidence is not None:
                evidence.status, evidence.reason = "rule_skip", "group_reply_source_unavailable"
            return False, "群消息的接收账号与当前发送账号不一致"
        if evidence is not None:
            evidence.status, evidence.reason = "delivery_unknown", "group_voice_unconfirmed"
        if getattr(connector, "_onebot_worker", False):
            cast(Any, connector).group_voice_source = result.target_message_id
        if not await admit_group_send():
            return False, "群回复已失效或达到发言上限"
        delivered = await VoiceReplyService(session, settings=settings).deliver(
            voice_message,
            connector=connector,
            window_ref=window.platform_reference,
            subject_id=subject_id,
            is_group=is_group_visibility(window.visibility),
            before_send=memory_gate(voice_message.context_sources, connector),
            **cast(Any, {"actions": actions} if actions else {}),
            **cast(Any, {"reply_target": reply_target} if reply_target else {}),
        )
        pending_voice = voice_message.speech_delivery_state == "uncertain"
        await settle_turn(session, window.id, turn.id, confirmed=int(delivered), uncertain=pending_voice)
        if evidence is not None:
            evidence.receipt_progress(int(delivered), 1, uncertain=pending_voice)
        if delivered:
            await conversation.confirm_reply_delivery(receipt_target)
            await queue_for_target(session, receipt_target)
        return delivered, "" if delivered else "语音投递未确认"
    reply_text = reply_text.strip()
    if not reply_text and not actions:
        # 失败原因要回到调用方：它会被写成"她没开口"的理由，
        # 只留 ``state=`` 等于把可执行的线索丢掉。
        why = f"state={state}" + (f"，{failure}" if failure else "")
        return False, f"生成没有产出文本（{why}）"

    channel = str(window.channel or "")
    if channel in {"", "web"}:
        if is_focused:
            return False, "试点轮询需要平台投递回执"
        # Web 面板本身就是投递面：轮次已经把她的话写进 messages，
        # 用户下次打开就能看到。没有外部渠道可发，也不算失败。
        if evidence is not None:
            evidence.status, evidence.reason = "delivered", "group_reply_web_visible"
        return True, ""

    window_ref = window.platform_reference
    try:
        connector = await _connector_for_window(window)
    except Exception as exc:  # noqa: BLE001 - 构造失败按"没发出去"处理
        if evidence is not None:
            evidence.status, evidence.reason = "send_failed", "connector_unavailable"
        return False, f"渠道 {channel} 连接器构造失败：{type(exc).__name__}"
    if connector is None:
        if evidence is not None:
            evidence.status, evidence.reason = "send_failed", "connector_unavailable"
        return False, f"渠道 {channel} 没有可用的连接器"

    window_ref = window.platform_reference
    if not window_ref:
        if evidence is not None:
            evidence.status, evidence.reason = "rule_skip", "group_reply_source_unavailable"
        return False, "窗口缺少平台标识（window_ref），无法投递"

    from ling.capabilities.chunking import PART_DELAY_SECONDS, part_typing_seconds, plan_parts
    from ling.capabilities.delivery import DeliveryService, group_reply_budget
    from ling.capabilities.expression_choice import parse_speak_choice
    from ling.ports.channel import OutboundMessage

    caps = getattr(connector, "capabilities", None)
    limit = None
    if callable(caps):
        with contextlib.suppress(Exception):
            limit = int(caps().max_text_length) or None
    is_group = is_group_visibility(window.visibility)
    # ---- 语音出站：`[speak]` 决策的**唯一**消费点 -----------------------------
    #
    # 接线之前这条链上每一节都写好了，却**没有一节调用下一节**（REQ-10）：
    # `parse_speak_choice` 零调用点、`SpeechOrchestrator.synthesize` 零生产调用点、
    # `SpeechDelivery.deliver_speech` 零生产调用点。这里把四节接起来。
    #
    # ## 判断只做一次
    #
    # "发文字还是发语音"由 `deliver_speech` 裁决（它自己的注释写了这条纪律）。
    # 本处只负责**把事实交给它**：意图来自 `parse_speak_choice`，合成结果来自
    # 编排层。任何一处再判一遍 `speak`/"合成了吗"，迟早会与它分叉。
    #
    # ## 没写 `[speak]` 时连装配都不碰
    #
    # 不读 TTS 绑定、不建媒体服务、不碰合成幂等表——纯文字路径与接线前相同，
    # 不会留下任何"语音降级"的痕迹。
    #
    # ## 必须在 `plan_parts` **之前**剥掉标签
    #
    # 分段规则里写着"各段按序拼接必须等于原文本"，所以带 `[speak]` 的原文切出来
    # 的段也会带标签。先剥、再分段，否则：① 第一段之后的段会把 `[speak]` 念出来；
    # ② 超长回复被切开时，标签留在中间某一段而不是开头。`SpeakChoice.text`
    # 正是为此提供的字段——"调用方必须用这个，不能用原始文本"。
    speak_choice = parse_speak_choice(reply_text)
    speech = None
    if speak_choice.speak and not is_focused:
        speech = await _prepare_speech_reply(effective=effective, session=session)
    # 只在她**真的选了语音**时才用剥过的正文：没写 `[speak]` 时 `text` 与原文
    # 逐字节相同（`parse_speak_choice` 只在匹配到起始控制区时才改它），所以
    # 纯文字路径的分段结果与接线前完全一致。
    body = speak_choice.text if speak_choice.speak else reply_text
    budget = group_reply_budget(connector, window_ref, window.group_reply_max_parts)
    parts = plan_parts(
        body,
        is_group=is_group,
        max_part_chars=limit,
        max_group_parts=budget,
        legacy_group_plan=speech is not None,
    )
    if not parts and actions:
        parts = [""]
    if not parts:
        return False, "回复文本为空"

    if not await admit_group_send(speaking=bool(body)):
        return False, "群回复已失效或达到发言上限"
    refs = staged_reply.context_sources if staged_reply is not None else await session.scalar(
        select(Message.context_sources).where(
            Message.turn_id == turn.id, Message.window_id == window.id, Message.role == "actor",
            Message.id == reply_message_id, Message.attempt == reply_attempt,
        ).order_by(Message.sequence.desc()).limit(1)
    )
    before_send = memory_gate(refs, connector)
    service = DeliveryService(session, before_send=before_send)
    plan_id = f"focus_{result.target_message_id}" if is_focused else f"plan_{turn.id}"
    sent = 0
    confirmed = 0
    sendable = parts[:budget] if is_group and speech is None else parts
    for index, part in enumerate(sendable, 1):
        if index > 1 and PART_DELAY_SECONDS > 0:
            # 上一段已经拿到回执才走到这里。停顿只是节奏，不是回执。
            typing_seconds = part_typing_seconds(part, snapshot.persona.typing_chars_per_second)
            await asyncio.sleep(max(PART_DELAY_SECONDS, typing_seconds))
        # Keep legacy single-account windows usable when either field is missing.
        # Once a different account is known, it must not deliver this reply.
        if window.trusted_instance_key is None and _group_account_matches(window, connector) is False:
            await settle_turn(session, window.id, turn.id, confirmed=confirmed, uncertain=False)
            if evidence is not None:
                if confirmed:
                    evidence.receipt_progress(confirmed, len(parts))
                else:
                    evidence.status, evidence.reason = "rule_skip", "group_reply_source_unavailable"
            return False, "群消息的接收账号与当前发送账号不一致"
        if (not await _verified_group_source(session, window, getattr(result, "target_message_id", None))
                or (runtime_snapshot is not None and not await _group_reply_delivery_enabled(config))):
            await settle_turn(session, window.id, turn.id, confirmed=confirmed, uncertain=False)
            if evidence is not None:
                evidence.status, evidence.reason = "rule_skip", "group_reply_source_unavailable"
            return False, "群回复来源或投递许可发生变化"
        if is_focused and await _focused_reply_source(session, config, window, result) != focus_platform_id:
            await settle_turn(session, window.id, turn.id, confirmed=confirmed, uncertain=False)
            if evidence is not None:
                if confirmed:
                    evidence.receipt_progress(confirmed, len(parts))
                else:
                    evidence.status, evidence.reason = "rule_skip", "group_reply_source_unavailable"
            return False, "接话对象已经变化"
        part_expression = {} if is_group and index > 1 else (expression or {})
        mentions = list(part_expression.get("at") or [])
        reply_to = part_expression.get("quote")
        if speech is not None and index == 1:
            # **只有首段**走语音裁决：一条语音对应一条消息。第二段起走下面的纯文字段
            # （降级时同理——`deliver_speech` 也只发一段）。
            if evidence is not None:
                evidence.status, evidence.reason = "delivery_unknown", "group_voice_unconfirmed"
            ok, uncertain_voice = await _deliver_speech_reply(
                speech=speech,
                before_synthesis=before_send,
                session=session,
                service=service,
                connector=connector,
                turn_id=turn.client_turn_id,
                group_turn_id=turn.id,
                actor_id=settings.actor_id,
                subject_id=subject_id,
                window_ref=window_ref,
                is_group=is_group,
                mentions=mentions,
                reply_to=reply_to,
                part=part,
                **cast(Any, {"actions": actions} if actions else {}),
                **cast(Any, {"reply_target": reply_target} if reply_target else {}),
            )
            if evidence is not None:
                evidence.receipt_progress(int(ok), len(parts), uncertain=uncertain_voice)
            if not ok:
                await settle_turn(session, window.id, turn.id, confirmed=0, uncertain=uncertain_voice)
                return False, "语音投递待核对" if uncertain_voice else "语音未送达"
            sent += 1
            confirmed += 1
            await settle_turn(session, window.id, turn.id, confirmed=confirmed, uncertain=False)
            continue
        if evidence is not None:
            evidence.receipt_progress(confirmed, len(parts), uncertain=True)
        try:
            outcome = await service.deliver(
                connector=connector,  # type: ignore[arg-type]
                message=OutboundMessage(
                    operation_id=new_id("op"),
                    window_ref=window_ref,
                    text=part,
                    is_group=is_group,
                    # 她自己在生成时选的表达方式（@/引用/拍一拍）
                    mentions=mentions,
                    reply_to=reply_to,
                    poke_targets=list(part_expression.get("poke") or []),
                    actions=actions if index == 1 else [],
                    reply_target=reply_target if index == 1 else None,
                ),
                actor_id=settings.actor_id,
                subject_id=subject_id,
                plan_id=plan_id,
                part_ordinal=index,
                payload_extra={
                    "parts_total": len(parts),
                    "source": "attention.tick",
                    "group_turn_id": turn.id,
                    **({"group_max_parts": budget, "group_part_max_chars": limit, "group_paragraphs": True}
                       if is_group and speech is None else {}),
                    **({"reply_message_id": reply_message_id, "reply_attempt": reply_attempt} if reply_message_id else {}),
                    "attention_source_id": getattr(result, "target_message_id", None),
                },
            )
        except Exception as exc:  # noqa: BLE001
            # 逃出 `deliver` 的异常可能发生在"平台已经收下"之后（连接器断流、
            # 回执写库失败）。和 uncertain 一样按**没有确认送达**处理：
            # 记失败、不重发——重复发一条比漏发更难收拾。
            return False, f"投递异常：{type(exc).__name__}"
        # `delivered` 是唯一判据，不在这里另写一种拼法。
        if not outcome.delivered:
            if evidence is not None:
                evidence.receipt_progress(confirmed, len(parts), uncertain=outcome.state.value == "uncertain")
            await settle_turn(session, window.id, turn.id, confirmed=confirmed,
                              uncertain=outcome.state.value == "uncertain")
            return False, f"投递失败：{outcome.detail or str(outcome.state)}"
        sent += 1
        confirmed += 1
        if body:
            await settle_turn(session, window.id, turn.id, confirmed=confirmed, uncertain=False)
        if evidence is not None:
            evidence.receipt_progress(confirmed, len(parts))
        if staged_reply is not None:
            # Store only what the peer acknowledged. A later recall, timeout, or
            # rejected part must not expose the unsent remainder as history.
            await coordinator.record_confirmed_reply_part(
                conversation, window_id=window.id, turn_id=turn.id,
                draft=staged_reply, part=part,
            )
            await queue_for_target(session, receipt_target)
            await session.commit()
    if sent < len(parts):
        return False, f"达到群聊回复条数上限，已发 {sent}/{len(parts)} 段"
    if not is_focused:
        await conversation.confirm_reply_delivery(receipt_target)
        await queue_for_target(session, receipt_target)
        if (
            getattr(result, "single_reply_source", False) and result.target_message_id
            and not reply_target and not (expression or {}).get("at")
            and not (expression or {}).get("quote")
        ):
            from ling.domains.attention.exchange import remember_poll_reply

            await remember_poll_reply(session, turn_id=turn.id, source_id=result.target_message_id)
            # The turn already fenced the speaker's deletion generation. Do not mint a
            # new generation for a reply delivered after that speaker requested erasure.
            original = await session.scalar(select(OutboxEvent).where(
                OutboxEvent.topic == "relationship.update", OutboxEvent.subject_id == subject_id,
                OutboxEvent.payload["turn_id"].as_string() == turn.id,
                OutboxEvent.payload["poll_target_message_id"].as_string() == result.target_message_id,
            ))
            if original:
                session.add(OutboxEvent(
                    id=new_id("obx"), topic="memory.extract", subject_id=subject_id,
                    forget_generation=original.forget_generation,
                    payload={**original.payload, "source_visibility": window.visibility,
                             "read_confirmed_reply": True, "actor_text": ""},
                ))
    return True, ""


@dataclass(frozen=True)
class _SpeechReply:
    """`[speak]` 这一轮装配出来的东西。**构造本对象就等于"这次要发语音"。**

    ## 为什么不放进一个 `bool` + 一堆 `object | None`

    三态字段（"有/没有/不知道"）是最容易写错的一类：`getattr(..., None)` 与
    "真的没有"长得一样。这里一共只有两种状态，且**只有一种**能构造成功——
    装配失败的结论由调用方 `_prepare_speech_reply` 返回 `None` 表达，并顺手
    记一条日志。于是下面四个字段全部非空，没有"猜哪个 None 是什么意思"。
    """

    intent: ExpressionIntent
    orchestrator: SpeechOrchestrator
    media: GeneratedMediaService
    tts_provider_id: str
    tts_kind: str
    voice: TtsVoice
    model_id: str


async def _prepare_speech_reply(*, effective: EffectiveConfig, session) -> _SpeechReply | None:  # noqa: ANN001
    """只在她写了 `[speak]` 时调用：装配 TTS / 媒体 / 编排三件。

    **任何一步失败都返回 `None`，不抛。** 抛出去会被调用方的 `try` 记成
    "生成/投递异常"，而"没绑 TTS"不是投递故障——它必须**降级发文字**。

    失败原因一律进日志（`logger.info`，不 `warning`）：她写了 `[speak]` 却
    没有可用的 TTS，是配置状态而不是运行故障，用户侧的正文照常送达。
    """
    try:
        return await _build_speech_reply(effective=effective, session=session)
    except Exception as exc:  # noqa: BLE001 - 装配失败 = 降级，不是回复失败
        logger.info("语音本轮降级为文字：装配失败（%s）", type(exc).__name__)
        return None


async def _build_speech_reply(*, effective: EffectiveConfig, session) -> _SpeechReply | None:  # noqa: ANN001
    """装配语音出站运行时。返回 `None` = 这一轮发不了语音（**不是故障**）。

    ## 音色是**唯一**还没接上的一环，这里不猜

    `SpeechOrchestrator._run_synthesis` 在 `request.voice is None` 时直接抛
    `not_configured`；而三家音色是**三家各自的值对象**（§17.2 撤销了跨厂商
    映射表）。当前 `EffectiveConfig` 里没有任何音色字段，`src/` 里也没有一处
    构造 `MiniMaxVoice` / `FishAudioVoice` / `MimoReferenceVoice`。

    所以这里**不给一个"听起来还行"的默认嗓音**：那等于替她选了声音，而日志里
    看不出任何异常——正是 `ports/speech.py` 反复要防的那类自我欺骗。缺音色时
    明确返回 `None`，正文照发，并说清缺的是哪一环。
    """
    from ling.domains.media.assets import GeneratedMediaService
    from ling.domains.speech.orchestration import SpeechOrchestrator
    from ling.domains.speech.providers import build_tts_provider
    from ling.infra.security import load_signing_root_key
    from ling.ports.speech import ExpressionIntent

    settings = get_settings()
    tts = await build_tts_provider(effective, secret_reader=_published_secret_reader())
    if not tts.ok:
        # 没绑 / 没密钥 / kind 不对：降级。`reason` 是给用户看的中文。
        logger.info("语音本轮降级为文字：TTS 未就绪（%s）", tts.reason)
        return None

    voice = await _voice_for_tts(tts.kind, effective=effective)
    if voice is None:
        logger.info(
            "语音本轮降级为文字：没有可用的音色配置（kind=%s，"
            "配置里没有任何 voice 字段，代码也不替她选嗓音）",
            tts.kind,
        )
        return None

    # `data_dir` 取 `settings.data_dir`（**不是** `_media_root_default()`）：
    # 存储层自己会在它下面拼 `generated_media/`，传错一层会让产物落进
    # `data/media/generated_media/`，而导出接口按另一处根目录读——表现成
    # "合成成功、投递说找不到"。与会话一起用的还有 `window_id`（见下）。
    media = GeneratedMediaService(
        session,
        data_dir=settings.data_dir,
        root_key=load_signing_root_key(settings),
        actor_id=settings.actor_id,
    )
    intent = ExpressionIntent(
        output_modality="voice",
        source="model",
        config_revision=int(getattr(effective, "revision", 0) or 0),
    )
    return _SpeechReply(
        intent=intent,
        # `MediaSink` 把 `save_bytes` 声明成带裸 `**kwargs` 的 `async def`，而
        # `GeneratedMediaService` 用的是**显式关键字参数**——mypy 判两者不兼容，
        # 运行期却是对的（编排层只用关键字调它）。端口与实现由
        # `tests/unit/test_speech_media_contracts.py` 守着，这里只压掉静态检查。
        # 要根治得改 `MediaSink` 的签名，那是端口契约变更，不在本次接线范围内。
        orchestrator=SpeechOrchestrator(
            session,
            tts=tts.provider,
            media=media,  # type: ignore[arg-type]
        ),
        media=media,
        tts_provider_id=tts.provider_id,
        tts_kind=tts.kind,
        voice=voice,
        model_id=tts.model_id,
    )


async def _voice_for_tts(kind: str, *, effective: EffectiveConfig) -> TtsVoice | None:
    """这一轮用什么音色。**解析不出来就返回 `None`（降级发文字），不抛。**

    ## 不跨厂商猜

    `kind` 是**这一轮TTS 供应商**的 kind（来自 `build_tts_provider()`），
    配置里的 `voice.kind` 是**用户为哪家准备的音色**。两者必须一致：

    - 不一致 → `None` + 一条说清两边的日志。绝不拿用户给 MiniMax 的音色
      去喂 FishAudio，也不"顺手换一家"——§17.2 撤销了跨厂商映射表，同一个
      "温柔"在三家是三个不同的值，猜出来的声音"听起来完全变了"却不会报错。
    - 代码里**没有** `voice_key` 这类翻译，也没有任何默认嗓音。

    ## MiMo 要把素材读成字节

    配置里只有 `reference_asset_id`（**不是字节**：把字节存进配置库会让配置
    体积失控，也会让"授权"变成"字节还在就算有权限"）。这里用媒体服务把它
    换成 `AudioInput`。读取失败（素材被清理、过期、文件缺失、库不可用）
    **一律 `None`**：那是一个可预期的降级，不是运行时故障。

    ## 授权

    参考素材是用**她自己的身份**读的（`actor_id`），不是"配置里写了 id 就
    有权限"。资产层的可见性判定（ready / 未删除 / 未过期）照常生效——见
    `_load_reference_audio`。
    """
    # 延迟导入（与本文件其它语音路径一致）：不用 `[speak]` 的部署
    # 不该因为这几个符号被拉进来就付出导入代价。
    from ling.ports.config import voice_requirement_issue
    from ling.ports.model import normalize_provider_kind
    from ling.ports.speech import FishAudioVoice, MimoReferenceVoice, MiniMaxVoice

    voice = effective.dialogue.voice
    issue = voice_requirement_issue(voice)
    if issue is not None:
        logger.info("语音本轮没有可用音色：%s", issue)
        return None
    if voice.kind is None:
        logger.info("语音本轮降级为文字：还没配置音色（dialogue.voice.kind 为空）")
        return None

    if voice.kind != normalize_provider_kind(kind):
        # 两边的值都记下来：只说"不匹配"的话，用户看不出是改了 TTS 供应商
        # 还是改了音色类型。
        logger.info(
            "语音本轮降级为文字：音色配的是 %s，而这一轮 TTS 是 %s（不跨厂商猜音色）",
            voice.kind,
            kind,
        )
        return None

    if voice.kind == "minimax_tts":
        assert voice.voice_id is not None  # `voice_requirement_issue` 已保证
        return MiniMaxVoice(
            voice_id=voice.voice_id,
            speed=voice.speed,
            vol=voice.vol,
            pitch=voice.pitch,
            emotion=voice.emotion,
        )
    if voice.kind == "fishaudio_tts":
        assert voice.voice_id is not None
        # FishAudio **没有** speed/vol/pitch 那套参数，值对象里也没有这些字段。
        # 配置里存着它们不影响：它们不会被发到这一家去。
        return FishAudioVoice(reference_id=voice.voice_id)

    asset_id = voice.reference_asset_id
    assert asset_id is not None  # `voice_requirement_issue` 已保证
    audio = await _load_reference_audio(asset_id)
    if audio is None:
        return None
    return MimoReferenceVoice(audio=audio)


async def _load_reference_audio(asset_id: str) -> AudioInput | None:
    """`reference_asset_id` → **已授权**的 `AudioInput`。读不到返回 `None`。

    ## 为什么不用 `read_for_window`

    那条路是给"窗口里的产物"用的，它按 `window_id` / `actor_id` 判可见性；
    而音色参考素材是**配置**，不属于任何一个会话窗口。用她自己的身份
    （`settings.actor_id`）直接读库：

    - `_load_live` 仍然生效——**未 ready / 已删除 / 已过期**的素材读不到，
      这正是"授权"里"还有没有权"的那一半；
    - 文件缺失（记录在、文件没了 = 存储损坏）也按"读不到"处理，但**记 error**
      （`logger.error` 而不是 `info`）：那是故障，不是配置缺失。

    字节上限与 MiMo 适配器一致（`MAX_VOICE_BYTES`）：适配器自己也会拦，但
    在这里拦能少读几百 MB 进内存——一个误传的整段录音就是这种情况。
    """
    from ling.domains.media.assets import load_asset
    from ling.domains.media.storage import GeneratedMediaStorage, MediaStorageError
    from ling.infra.db import session_scope
    from ling.ports.speech import AudioInput, AudioSpec

    settings = get_settings()
    try:
        async with session_scope() as session:
            row = await load_asset(session, asset_id)
            if (row is None or row.actor_id != settings.actor_id
                    or (asset_id.startswith("asset_") and row.purpose != "tts_reference")):
                logger.info(
                    "语音本轮降级为文字：参考素材 %s 不存在或已失效（未就绪/已删除/已过期）",
                    asset_id[:12],
                )
                return None
            if int(row.size_bytes or 0) > MAX_VOICE_BYTES:
                logger.info(
                    "语音本轮降级为文字：参考素材 %s 太大（%d 字节，上限 %d）",
                    asset_id[:12],
                    row.size_bytes,
                    MAX_VOICE_BYTES,
                )
                return None
            blob_digest = row.digest
            data_dir = settings.data_dir
            mime_type = str(row.mime_type or "")
            format_ = str(row.format or "")
            sample_rate = row.sample_rate
    except Exception as exc:  # noqa: BLE001 - 读不到 = 降级，不是投递故障
        logger.info("语音本轮降级为文字：读取参考素材失败（%s）", type(exc).__name__)
        return None

    # 字节在会话之外读：读文件是同步 IO，不该占着数据库事务。
    # `GeneratedMediaStorage` 的 `absolute_path_of` 会做越界检查（库里那串
    # 相对路径终究是个字符串），所以这里不在 worker 里再拼路径。
    storage = GeneratedMediaStorage(data_dir)
    try:
        content = storage.read(blob_digest)
    except (MediaStorageError, OSError) as exc:
        logger.error(
            "生成媒体记录存在但文件缺失：digest=%s err=%s（音色参考素材读不到，本轮降级）",
            asset_id[:12],
            exc,
        )
        return None
    if not content:
        logger.info("语音本轮降级为文字：参考素材 %s 是空文件", asset_id[:12])
        return None

    # 规格从**库里那一行**来，不从文件名猜：资产写好时就记过 mime / format /
    # sample_rate。容器与 codec 分开（`ports/speech.AudioSpec` 的要求）。
    # MiMo 适配器仍会按字节嗅探一次 mime，这里的声明只是兜底。
    spec = AudioSpec(
        mime_type=mime_type or "application/octet-stream",
        container=format_ or "raw",
        codec=_VOICE_CODEC_BY_CONTAINER.get(format_, "unknown"),
        sample_rate_hz=sample_rate,
        channels=1,
    )
    # 文件名由服务端生成，带真实容器扩展名——不用用户上传的原始文件名
    # （可能含路径，见 `AudioInput.filename` 的注释）。
    return AudioInput(
        content=content,
        filename=f"reference.{format_ or 'bin'}",
        spec=spec,
    )


def _published_secret_reader() -> Callable[[str], Awaitable[str | None]]:
    """密钥**现读库**的读取器（与 `GET /v1/speech` 同一条理由）。

    进程内 `_SECRET_CACHE` 里可能还是轮换前的旧值；拿一把废密钥去碰供应商，
    比一次明确的降级更糟。这里开**旁路会话**读，不占用调用方那条事务。
    """

    async def reader(provider_id: str) -> str | None:
        from ling.infra.security import SecretBox
        from ling.settings.service import ConfigService

        settings = get_settings()
        async with session_scope() as sidecar:
            return await ConfigService(
                sidecar,
                SecretBox(settings),
                test_mode_default=settings.test_mode,
                persona_id=settings.persona_id,
            ).read_secret(provider_id)

    return reader


def _speech_transport() -> str:
    """音频交给渠道的形态。与 `connectors/onebot/voice.py` 的三种 transport 对应。

    默认 `signed_url`：NapCat 与本进程不共享文件系统时唯一可行的形态。
    `LING_SPEECH_TRANSPORT` 可覆盖（`asset` / `base64` / `shared_file`）。
    **没有"自动选择"分支**——猜错会静默发不出去。
    """
    return str(os.environ.get("LING_SPEECH_TRANSPORT") or "signed_url")


async def _deliver_speech_reply(
    *,
    speech: _SpeechReply,
    session,  # noqa: ANN001 - `AsyncSession`；本文件统一不在这里标注
    service: object,
    connector: object,
    turn_id: str,
    group_turn_id: str,
    actor_id: str,
    subject_id: str | None,
    window_ref: str,
    is_group: bool,
    mentions: list[str],
    reply_to: str | None,
    part: str,
    before_synthesis: Callable[[], Awaitable[bool]] | None = None,
    actions: list[LightInteractionAction] | None = None,
    reply_target: ReplyTarget | None = None,
) -> tuple[bool, bool]:
    """返回语音是否已确认、是否仍需对账。

    ## 这里**不判** `speak`，也不判"合成了吗"

    判断归 `deliver_speech`：它拿意图与合成结果自己决定发语音还是降级。
    这里只把事实摆过去——这正是"重复判断迟早会分叉"那条纪律要求的形状。

    ## 合成为什么走 `deliver_speech` 而不是自己发文字

    降级（没合成出来）时由它发文字，且**不复用**语音那条的幂等键；自己再发一遍
    会变成两条正文相同的消息。
    """
    from ling.capabilities.speech_delivery import (
        SpeechDelivery,
        SpeechDeliveryRequest,
        SpeechDeliveryState,
        resolve_fallback,
    )
    from ling.domains.speech.orchestration import SynthesisRequest

    # 幂等键 `(turn_id, message_id)`：同一段回复重跑不会重复合成（不重复花钱）。
    # `message_id` 必须是**稳定**的派生值，不能是 `new_id()`——那每次重跑都
    # 是一次新的合成，等于"幂等键每次都不同"。
    message_id = f"attn:{window_ref}:1"
    outcome = await speech.orchestrator.synthesize(
        SynthesisRequest(
            turn_id=turn_id,
            message_id=message_id,
            text=part,
            window_id=window_ref,
            actor_id=actor_id,
            subject_id=subject_id,
            intent=speech.intent,
            voice=speech.voice,
            model_id=speech.model_id,
            producer="tts",
            before_synthesis=before_synthesis,
        )
    )
    delivery = SpeechDelivery(
        session,
        delivery=service,
        media=speech.media,
        connector=connector,
    )
    result = await delivery.deliver_speech(
        request=SpeechDeliveryRequest(
            turn_id=turn_id,
            group_turn_id=group_turn_id,
            message_id=message_id,
            window_ref=window_ref,
            text=part,
            is_group=is_group,
            reply_to=reply_to,
            mentions=tuple(mentions),
            actions=tuple(actions or ()),
            reply_target=reply_target,
        ),
        outcome=outcome,
        intent=speech.intent,
        actor_id=actor_id,
        subject_id=subject_id,
        # 缺失一律取 `DEFAULT_FALLBACK`（= `silent`，§17.5「合成／转码／投递失败
        # 默认不把原话改发文字」）。`resolve_fallback` 目前**没有配置读点**：
        # 全仓没有 `speech_fallback` 字段，这里恒传 `None`。把 `text` / `notice`
        # 接到 `settings/` 是另一步的工作。
        fallback=resolve_fallback(None),
        transport=_speech_transport(),
    )
    logger.info(
        "语音投递：provider=%s state=%s digest=%s detail=%s",
        speech.tts_provider_id,
        result.state,
        (result.digest or "")[:12],
        result.detail,
    )
    # 此入口使用 silent 降级，text_only 没有外发。partial 只能留给对账。
    return result.state == SpeechDeliveryState.delivered, result.state == SpeechDeliveryState.partial


async def _group_reply_delivery_enabled(config) -> bool | None:  # noqa: ANN001
    """读取已发布配置中的群聊回复许可。

    读不到配置时返回 None，与关闭一样不发；诊断仍区分显式关闭和读取失败。
    """
    try:
        effective = await config.effective()  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001 - 读不到配置就不发
        logger.warning("群聊回复跳过：配置不可用（%s）", type(exc).__name__)
        return None
    return bool(effective.dialogue.group_reply_delivery_enabled)


@dataclass
class _ReceiptRun:
    """仅在当前 worker 调度期间存在。停机时可以中断查证，不能打断正在续发的动作。"""

    query: bool
    recover: bool
    stop: asyncio.Event
    lookup: asyncio.Task[None] | None = None


@handler("delivery.reconcile")
async def handle_delivery_reconcile(payload: dict) -> None:
    """把"结果未知"和"该发未发"两种投递推进到确定的结局。

    独立计时只核对已经发出的操作。恢复轮次、续发和其他可能外发的动作
    仍由主循环在串行边界执行。直接调用默认保持完整流程。

    两件事：
    1. `state='uncertain'` 的投递 → 问平台（`get_msg` / 回显 / 历史内容比对）；
    2. `kind='delivery.pending'`（生成超时留下的）→ 正文落库之后续发。

    **绝不因为对账失败就重发**：查不到 ≠ 没发出去。
    """
    run = payload.get("_receipt_run")
    if not isinstance(run, _ReceiptRun):
        await _reconcile_phase("all")
        return
    if run.query and not run.stop.is_set():
        run.lookup = asyncio.create_task(_reconcile_phase("receipts"), name="receipt-lookup")
        try:
            await run.lookup
        except asyncio.CancelledError:
            if not run.stop.is_set():
                raise
        finally:
            run.lookup = None
    if run.recover and not run.stop.is_set():
        await _reconcile_phase("pending")


async def _reconcile_phase(phase: Literal["all", "receipts", "pending"]) -> None:
    from ling.domains.goals.delivery_reconcile import reconcile_deliveries
    from ling.domains.goals.service import GoalsService
    from ling.domains.proactive.dispatch import settle_reconciled_opportunity
    from ling.infra.models import CommitmentRow, DeliveryReceiptRow, Message, Operation

    if phase != "receipts":
        await recover_dangling_turns()

    async def _connector_for(channel: str, window_ref: str):  # noqa: ANN202
        try:
            return await _group_reply_connector(channel, window_ref)
        except Exception as exc:  # noqa: BLE001 - 构造失败只影响这一条
            logger.warning("对账连接器构造失败（%s）：%s", channel, type(exc).__name__)
            return None

    async def _connector_for_target(channel: str, window_ref: str, instance_id: str) -> ChannelConnector | None:
        return await _group_reply_connector(channel, window_ref, instance_key=(channel, instance_id))

    async def _settle_outcome(session: AsyncSession, operation: Operation, receipt: DeliveryReceiptRow) -> None:
        from ling.kernel.group_receipts import settle_reconciled_turn
        from ling.kernel.private_receipts import settle_private_receipt

        await settle_reconciled_turn(session, operation, receipt)
        await settle_private_receipt(session, operation, receipt, box)
        if receipt.state in {"sent", "delivered"}:
            message_id = operation.payload.get("reply_message_id") or operation.payload.get("message_id")
            if isinstance(message_id, str) and (retained := await session.get(Message, message_id)):
                await queue_confirmed(session, retained)
        if operation.payload.get("source") == "proactive":
            await settle_reconciled_opportunity(session, operation, receipt)
        elif operation.payload.get("source") == "onebot.deferred_reply":
            from ling.domains.deferred import service as deferred
            from ling.domains.deferred.state import DeferredReplyState
            from ling.infra.models import DeferredReply

            reply = await session.get(DeferredReply, operation.payload.get("deferred_reply_id"),
                                      with_for_update=True, populate_existing=True)
            turn_id = operation.payload.get("deferred_turn_id")
            turn = await session.get(Turn, turn_id, populate_existing=True) if turn_id else None
            if (reply and turn and turn.window_id == reply.window_id and turn.client_turn_id == f"deferred:{reply.id}"
                    and turn.attempt == operation.payload.get("reply_attempt", 1)
                    and operation.payload.get("reply_plan") == f"plan_{turn.id}"
                    and receipt.operation_id == operation.id and receipt.channel == "onebot"
                    and reply.delivery_target and operation.payload.get("window_ref") == reply.delivery_target["window_ref"]
                    and reply.state == "uncertain" and reply.actor_id == operation.actor_id
                    and reply.subject_id == operation.subject_id
                    and reply.claim_generation == operation.payload.get("claim_generation")):
                ok = receipt.state in {"sent", "delivered"}
                finished = await deferred.finish(
                    session, reply_id=reply.id,
                    target=DeferredReplyState.delivered if ok else DeferredReplyState.failed,
                    delivered_turn_id=operation.payload.get("deferred_turn_id") if ok else None,
                    reason=None if ok else "delivery_failed",
                )
                if ok and finished:
                    await queue_deferred(session, turn.id)
        elif operation.payload.get("source") == "commitment":
            row = await session.scalar(select(CommitmentRow).where(
                CommitmentRow.id == operation.payload.get("commitment_id"),
                CommitmentRow.actor_id == operation.actor_id, CommitmentRow.subject_id == operation.subject_id,
                CommitmentRow.delivery_operation_id == operation.id, CommitmentRow.state == "uncertain",
            ).with_for_update().execution_options(populate_existing=True))
            if row is not None:
                await GoalsService(session, actor_id=row.actor_id).mark_delivery(
                    row.id, operation_id=operation.id, delivery_state=receipt.state,
                )

    from ling.infra.security import SecretBox
    from ling.kernel.onebot_group_pilot import current_worker_source
    from ling.kernel.pending_reply import pending_sources_current
    from ling.kernel.platform_turn import reconcile_checks

    if phase != "receipts":
        await reconcile_checks()
    settings = get_settings()
    box = SecretBox(settings) if settings.root_key or settings.secret_key_path.exists() else None
    report = await reconcile_deliveries(
        connector_for=lambda _channel: None, connector_for_window=_connector_for,
        pending_authorized=pending_sources_current, reply_box=box, on_confirmed=queue_confirmed,
        group_authorized=current_worker_source,
        connector_for_target=_connector_for_target, settle_outcome=_settle_outcome, phase=phase,
    )
    if not report.touched:
        return
    emit_event(
        logger,
        logging.INFO,
        event_name="delivery_reconciled",
        message=(
            f"投递对账：{report.scanned} 条不确定 / {report.pending_scanned} 条待续发"
        ),
        attributes={
            "scanned": report.scanned,
            "delivered": report.delivered,
            "still_uncertain": report.still_uncertain,
            "query_errors": report.query_errors,
            "settlement_errors": report.settlement_errors,
            "failed": report.failed,
            "pending_scanned": report.pending_scanned,
            "resumed": report.resumed,
        },
    )


async def _recheck_group_interest(session, window, snapshot, batch, *, target):
    from ling.infra.models import IdempotencyKey
    from ling.kernel.cadence import GroupInterestPlan
    from ling.kernel.inbound_intake import (
        GROUP_INTEREST_SPEAKER_SCOPE,
        group_jargon_audience,
        plan_group_interest,
        record_group_interest,
    )
    from ling.kernel.visibility import group_id_from_window_ref

    group_id = group_id_from_window_ref(window.connector_window_ref) if window.channel == "onebot" else None
    if group_id is None or window.archived:
        return GroupInterestPlan("ignore", 0, "window_unavailable"), None
    if target.created_at < utcnow() - timedelta(seconds=60):
        plan = GroupInterestPlan("ignore", 0, "watch_expired")
        record_group_interest(plan, window_id=window.id)
        return plan, None
    original = await session.scalar(select(IdempotencyKey.result_ref).where(
        IdempotencyKey.scope == GROUP_INTEREST_SPEAKER_SCOPE,
        IdempotencyKey.key == target.message_id,
    ))
    relevant = [
        message.text for message in batch
        if message.sender_subject_id == target.sender_subject_id
        and message.created_at >= target.created_at - timedelta(seconds=12)
    ]
    text = "\n".join(relevant[-6:])
    connector = await _connector_for_window(window) if original else None
    audience = await group_jargon_audience(
        session, connector, account_ref=original, group_id=group_id, text=target.text, direct=False,
    )
    # The exact speaker's current message alone can match foreign vocabulary.
    # The rest of the batch may contribute local vocabulary and topic signals.
    plan = await plan_group_interest(
        session, window, group_id=group_id, text=text, addressed=False,
        budget=snapshot.resolved.group_turn_budget.value,
        policy=snapshot.config.dialogue, env_timezone=get_settings().user_timezone,
        audience=audience, recheck=True,
        can_react=bool(connector and connector.capabilities().supports_emoji_like),
    )
    record_group_interest(plan, window_id=window.id)
    return plan, audience


async def _deliver_watched_reaction(
    session, window_id: str, result, *, evidence: _GroupReplyEvidence | None = None,
) -> bool:
    from ling.capabilities.delivery import DeliveryService
    from ling.contracts.v1 import EmojiLikeAction, OperationState
    from ling.domains.conversation.service import PLATFORM_MESSAGE_ID_SCOPE
    from ling.infra.models import IdempotencyKey, Message, Window
    from ling.infra.security import new_id
    from ling.ports.channel import OutboundMessage

    window = await session.get(Window, window_id)
    if window is None or window.archived or not result.speaker_subject_id:
        return False
    from ling.kernel.onebot_group_pilot import current_worker_source

    if not await current_worker_source(session, window, result.target_message_id):
        return False
    platform_id = await session.scalar(
        select(IdempotencyKey.result_ref).join(Message, Message.id == IdempotencyKey.key).where(
            IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE,
            Message.id == result.target_message_id, Message.window_id == window_id,
            Message.retracted_at.is_(None), Message.memory_hidden_at.is_(None),
        )
    )
    if not platform_id:
        return False
    connector = await _connector_for_window(window)
    if connector is None or not connector.capabilities().supports_emoji_like:
        return False
    receipt = await DeliveryService(session).deliver(
        connector=connector,
        message=OutboundMessage(
            operation_id=new_id("op"), window_ref=window.platform_reference, is_group=True, text="",
            actions=[EmojiLikeAction(message_ref=platform_id, emoji_id="👍")],
        ),
        actor_id=window.actor_id, subject_id=result.speaker_subject_id,
        plan_id=f"interest_{result.target_message_id}", part_ordinal=1,
    )
    await session.commit()
    delivered = receipt.state is OperationState.succeeded
    if evidence is not None:
        evidence.receipt_progress(int(receipt.delivered), 1, uncertain=receipt.state is OperationState.uncertain)
    return delivered


@handler("attention.tick")
async def handle_attention_tick(payload: dict) -> None:
    """群聊轮询。普通 QQ 群先合并选择一次查看机会，打开后才决定是否发言。

    生成和发送受已发布的 group_reply_delivery_enabled 及当前账号范围限制。
    决策记录只反映她的选择，真正送达以平台回执为准。

    这个开关**不再从 payload 读**。之前周期任务写死过 `{"shadow": True}`
    （只决策不发送，"决定回了"永远停在日志里），后来又写死成
    `{"shadow": False}`——两次都是硬编码，用户没有开关可选。现在唯一的
    来源是已发布配置；`payload` 里即使带了 `shadow` 也不生效。

    关键成本事实：这里省的是**决策次数**。"说什么"的生成是另一次调用，
    发生在决定要回之后。把两者混成一个数字会让"省了成本"变成空话。
    """
    from ling.domains.attention.service import (
        GroupAttentionScheduler,
        make_group_chooser,
    )
    from ling.inbound_diagnostics import REASONS, publish_inbound
    from ling.infra.security import SecretBox
    from ling.kernel.group_focus import (
        focused_mode,
        make_focused_chooser,
        make_focused_readiness,
    )
    from ling.settings.service import ConfigService

    actor_id = get_settings().actor_id
    router = _MEMORY_ROUTER
    if router is None:
        emit_event(
            logger,
            logging.WARNING,
            event_name="attention_tick_skipped",
            message="群聊轮询跳过：模型路由未就绪",
            attributes={"reason_code": "model_router_unavailable"},
        )
        return

    settings = get_settings()
    polls = calls = baseline = replied = reply_failed = 0
    diagnostic_updates: list[dict[str, Any]] = []
    async with session_scope() as session:
        from ling.domains.attention.participation import expire_intentions
        from ling.infra.group_budget import expire_reservations
        from ling.infra.group_claims import eligible_for_group_poll

        await expire_intentions(session)
        await expire_reservations(session)
        scheduler = GroupAttentionScheduler(session, actor_id=actor_id)
        from sqlalchemy import literal
        from sqlalchemy.dialects.postgresql import insert

        from ling.infra.models import AttentionCursorRow, Message, Window

        # Seed only missing group cursors, without touching focus, due times
        # or leases of existing windows. Concurrent inbound inserts are fine.
        missing = select(Message.window_id, literal(utcnow())).join(
            Window, Window.id == Message.window_id,
        ).where(
            Window.actor_id == actor_id, Window.visibility == GROUP_VISIBILITY,
            Window.archived.is_(False), Window.contact_unavailable_reason.is_(None),
            Message.role == "user",
            Message.attention_state == "unseen", eligible_for_group_poll(),
            ~select(AttentionCursorRow.window_id).where(
                AttentionCursorRow.window_id == Message.window_id,
            ).exists(),
        ).distinct()
        await session.execute(insert(AttentionCursorRow).from_select(
            ["window_id", "next_due_at"], missing,
        ).on_conflict_do_nothing(index_elements=[AttentionCursorRow.window_id]))

        config = ConfigService(
            session,
            SecretBox(settings),
            test_mode_default=settings.test_mode,
            persona_id=settings.persona_id,
        )
        # 上限由 attention 域统一管（MAX_WINDOWS_PER_TICK）：
        # 单次 tick 里串行打太多次模型调用会拖慢整个循环。
        from ling.kernel.phone_attention import record_qq_view, select_phone_window

        due_windows, notice = await select_phone_window(
            session, scheduler=scheduler, due=await scheduler.due_windows(unread_only=True),
            config=config, settings=settings, router=router,
        )
        # 是否真的发出去看**已发布配置**，不看 payload。
        # 只在真有窗口到期时读一次：tick 每 5 秒一次，空轮询不该多一次查询。
        reply_delivery_enabled: bool | None = False
        if due_windows:
            reply_delivery_enabled = await _group_reply_delivery_enabled(config)
        from ling.settings.window_policy import FixedConfigReader, runtime_window_snapshot

        for window_id in due_windows:
            selected = notice if notice and notice.window_id == window_id else None
            if selected and not await selected.authorized(session, actor_id):
                await scheduler.defer_claim(window_id, now=utcnow())
                continue
            snapshot = None
            try:
                snapshot = await runtime_window_snapshot(config, window_id)
            except Exception as exc:  # noqa: BLE001 - 配置不可读时保留未读消息
                logger.exception("群聊配置快照读取失败 window=%s", window_id)

                async def _snapshot_unavailable(
                    *_args, error=exc, **_kwargs
                ):  # noqa: ANN002, ANN003, ANN202
                    raise error

                _chooser = _snapshot_unavailable
            else:
                # 决策上下文由 attention 域统一构造。当前窗口的策略和人格
                # 固定在一次短读取中，生成阶段复用同一快照。
                _chooser = make_group_chooser(
                    session=session,
                    actor_id=actor_id,
                    window_id=window_id,
                    router=router,
                    config_reader=FixedConfigReader(snapshot.config),
                    persona_id=snapshot.persona,
                )

            async def _recheck(batch, *, target, window_id=window_id, snapshot=snapshot):
                window = await session.get(Window, window_id)
                if window is None or snapshot is None:
                    raise RuntimeError("等待重判的群窗口不可用")
                return await _recheck_group_interest(session, window, snapshot, batch, target=target)

            window = await session.get(Window, window_id)
            diagnostic_channel = str(window.channel or "") if window is not None else ""
            mode = focused_mode(settings, window) if snapshot is not None else "off"
            selection = readiness = None
            if mode != "off" and snapshot is not None and window is not None:
                readiness = make_focused_readiness(
                    session=session, window=window, policy=snapshot.config.dialogue,
                    timezone=settings.user_timezone, life_policy=snapshot.config.life,
                )
                selection = make_focused_chooser(
                    session=session, window_id=window_id, router=router, config=snapshot.config,
                    persona_id=snapshot.persona, readiness=readiness, live=mode == "on",
                )
            browse = None
            if window is not None and window.channel == "onebot" and snapshot is not None and mode == "off":
                from ling.kernel.qq_browse import QQBrowse

                connector = await _connector_for_window(window)
                identity = getattr(connector, "verified_recovery_receiver", None)
                if callable(identity) and QQBrowse.profile_encodes_tools(router, snapshot.config, "dialogue.fast"):
                    try:
                        receiver = await identity()
                        browse = QQBrowse.create(
                            window, receiver, connector, router, snapshot.config,
                            secret_box=SecretBox(settings), timezone=settings.user_timezone,
                        )
                    except Exception as exc:  # noqa: BLE001 - another live window must still be polled
                        logger.info("QQ window view unavailable type=%s", type(exc).__name__)
            from ling.kernel.onebot_group_pilot import current_worker_source
            from ling.models.call_evidence import collect_calls, record_delivery

            endpoint = snapshot.config.for_window(window).speech_endpoint if snapshot and window else None
            with collect_calls("group_choice", endpoint) as selection_calls:
                result = await scheduler.poll_window(
                    window_id, chooser=_chooser, recheck_interest=_recheck,
                    focused_chooser=selection, focused_readiness=readiness,
                    browse_current=browse is not None,
                    phone_sources=selected.message_ids if selected else None,
                    phone_authorized=partial(selected.authorized, session, actor_id) if selected else None,
                    exchange_authorized=partial(current_worker_source, session, window) if window else None,
                )
            if selected and result.read_count:
                await record_qq_view(session, actor_id=actor_id, message_count=result.read_count)
            can_send = bool(reply_delivery_enabled) and (not result.focused or mode == "on")
            delivery_evidence = _GroupReplyEvidence()
            watched_reaction = (getattr(result, "group_interest", None) or {}).get("decision") == "light_react"
            was_selected = result.decision in {
                "replied", "speak_selected", "reaction_selected", "browse",
            } or watched_reaction
            polls += 1
            calls += result.llm_calls
            baseline += result.baseline_calls
            failure = ""
            text_delivered: bool | None = None
            if result.decision == "browse" and browse is not None and window is not None:
                try:
                    delivered, failure = await _reply_in_group_window(
                        session=session, config=config, window=window, result=result,
                        runtime_snapshot=snapshot, evidence=delivery_evidence,
                        qq_browse=browse, allow_delivery=can_send,
                    )
                    text_delivered = None if delivery_evidence.status in {"model_silence", "rule_skip", "waiting"} else delivered
                    replied += int(delivered)
                except Exception as exc:  # noqa: BLE001 - this window must not interrupt other looks
                    await session.rollback()
                    logger.info("QQ window turn failed type=%s", type(exc).__name__)
                    delivery_evidence.status = "generation_failed"
            elif result.decision in {"replied", "speak_selected"}:
                if not can_send:
                    # 默认路径：决策即止（不花生成调用）。`replied` 在这里
                    # 表示"她决定回"，与"真的发出去了"靠 reply_delivery_enabled
                    # / reply_failure 区分。
                    replied += 1
                else:
                    delivered, failure = False, ""
                    try:
                        window = await session.get(Window, window_id)
                        if window is None:
                            delivered, failure = False, "窗口不存在"
                            delivery_evidence.status, delivery_evidence.reason = "rule_skip", "group_reply_source_unavailable"
                        else:
                            delivered, failure = await _reply_in_group_window(
                                session=session,
                                config=config,
                                window=window,
                                result=result,
                                runtime_snapshot=snapshot,
                                evidence=delivery_evidence,
                            )
                    except Exception as exc:  # noqa: BLE001 - 一个窗口失败不能拖垮整轮
                        logger.exception("群聊回应生成/投递异常 window=%s", window_id)
                        delivered, failure = False, f"生成/投递异常：{type(exc).__name__}"
                    text_delivered = delivered
                    if delivered:
                        if result.focused:
                            result = await scheduler.confirm_focused_action(result)
                        replied += 1
                    elif ((delivery_evidence.status == "model_silence"
                           and not delivery_evidence.reason.startswith("self_recall_"))
                          or delivery_evidence.reason in {"turn.superseded", "turn.deferred", "deferred_by_floor"}):
                        text_delivered = None
                        result = await scheduler.mark_reply_inactive(result, reason=delivery_evidence.reason)
                    elif delivery_evidence.status == "waiting":
                        text_delivered = None
                        result = await scheduler.mark_reply_inactive(result, reason="turn_checking", waiting=True)
                    elif delivery_evidence.reason.startswith("self_recall_"):
                        result = await scheduler.mark_self_recall(result, reason=failure)
                    else:
                        reply_failed += 1
                        # **如实反映"决定回但没发出去"**：消息的 handled_as
                        # 和轮询日志的 decision 都要改，不能留着 replied。
                        with contextlib.suppress(Exception):
                            result = await scheduler.mark_reply_failed(
                                result, reason=failure or "未送达"
                            )
            if result.decision == "browse" and browse is not None:
                if browse.chosen_source:
                    from dataclasses import replace

                    chosen_id, chosen_author = browse.chosen_source
                    result = replace(result, target_message_id=chosen_id, speaker_subject_id=chosen_author)
                result = await scheduler.finish_browse(
                    result, read_ids=browse.read_group_ids, action=browse.participation,
                    delivered=bool(text_delivered), status=delivery_evidence.status,
                    reason=delivery_evidence.reason,
                )
                calls += result.llm_calls
            light_delivered = None
            reaction_delivery: bool | None = None
            if result.focused_action == "react" and can_send and window is not None:
                await session.commit()
                try:
                    delivery_evidence.status, delivery_evidence.reason = "rule_skip", "group_reaction_unavailable"
                    reaction_delivery, failure = await _deliver_focused_reaction(
                        session, config, window, result, evidence=delivery_evidence,
                    )
                except Exception:  # noqa: BLE001 - channel outcome may be unknown
                    await session.rollback()
                    reaction_delivery, failure = False, "focused_reaction_unconfirmed"
                    delivery_evidence.status, delivery_evidence.reason = "delivery_unknown", "delivery_uncertain"
                    logger.exception("群聊轻互动投递异常 window=%s", window_id)
                if reaction_delivery is True:
                    result = await scheduler.confirm_focused_action(result)
            elif watched_reaction:
                light_delivered = False
                if reply_delivery_enabled:
                    # Persist the watch verdict before performing the network action.
                    await session.commit()
                    try:
                        delivery_evidence.status, delivery_evidence.reason = "rule_skip", "group_reaction_unavailable"
                        light_delivered = await _deliver_watched_reaction(
                            session, window_id, result, evidence=delivery_evidence,
                        )
                    except Exception:  # noqa: BLE001 - a single delivery cannot abort the tick
                        await session.rollback()
                        delivery_evidence.status, delivery_evidence.reason = "delivery_unknown", "delivery_uncertain"
                        logger.exception("延后轻互动投递异常 window=%s", window_id)
                    reaction_delivery = light_delivered
            if diagnostic_channel:
                common = {"channel": diagnostic_channel, "is_group": True, "observed_at": utcnow()}
                if result.diagnostic_expired:
                    diagnostic_updates.append(dict(
                        common, message_ids=result.diagnostic_expired,
                        status="rule_skip", reason="group_poll_expired",
                    ))
                candidates = result.diagnostic_candidates
                target = result.target_message_id if was_selected else None
                if selection_calls.rows and candidates:
                    await selection_calls.save(
                        delivery_evidence.turn_id or target or candidates[-1],
                        sources=candidates, attempt=1 if delivery_evidence.turn_id else None,
                    )
                if target and target in candidates:
                    setting = ([{"key": "dialogue.group_reply_delivery_enabled", "source": "global",
                                 "value": reply_delivery_enabled}] if reply_delivery_enabled is not None else None)
                    if not can_send and delivery_evidence.status != "model_silence":
                        delivery_evidence.status = "rule_skip" if reply_delivery_enabled is not None else "unknown"
                        delivery_evidence.reason = (
                            "group_reply_config_unavailable" if reply_delivery_enabled is None else
                            "group_reply_delivery_disabled" if not reply_delivery_enabled else "group_focus_shadow"
                        )
                    if delivery_evidence.turn_id:
                        await record_delivery(delivery_evidence.turn_id, delivery_evidence.status, attempt=1)
                    diagnostic_updates.append(dict(
                        common, message_ids=(target,), status=delivery_evidence.status,
                        reason=delivery_evidence.reason, turn_id=delivery_evidence.turn_id,
                        parts_sent=delivery_evidence.parts_sent, parts_total=delivery_evidence.parts_total,
                        settings=setting,
                    ))
                others = tuple(message_id for message_id in candidates if message_id != target)
                if others:
                    reason = str(result.diagnostic_reason)
                    status = (
                        "waiting" if result.diagnostic_next_check else
                        "model_silence" if reason in {
                            "model_chose_silence", "group_listen", "group_wait", "group_leave",
                        } else
                        "generation_failed" if reason == "group_poll_invalid_decision" else "rule_skip"
                    )
                    if target:
                        reason, status = "group_poll_not_selected", "rule_skip"
                    elif reason not in REASONS:
                        reason = "group_poll_pass"
                    setting = None
                    if reason == "group_poll_not_ready" and snapshot is not None:
                        rest = snapshot.resolved.rest_may_skip
                        setting = [{"key": "dialogue.rest_may_skip", "source": rest.source, "value": rest.value}]
                    diagnostic_updates.append(dict(
                        common, message_ids=others, status=status, reason=reason,
                        next_check_at=result.diagnostic_next_check, settings=setting,
                    ))
            # **每个窗口都记一条**，包括"没回"。
            # 只记"决定回应"的话，"她为什么在群里不吭声"就查不到了——
            # 而那才是绝大多数情况。decision/reason 与私聊用同一套语义。
            emit_event(
                logger,
                logging.INFO,
                event_name="attention_window_polled",
                message="群聊轮询：窗口决策完成",
                attributes={
                    "window_id": window_id,
                    "decision": result.decision,
                    "reason": result.reason or "",
                    "unseen_count": result.unseen_count,
                    "llm_calls": result.llm_calls,
                    "baseline_calls": result.baseline_calls,
                    "reply_failure": failure,
                    "reply_delivery_enabled": bool(reply_delivery_enabled),
                    "focus_strategy": mode if result.focused else "legacy",
                    **result.observation(text_delivered=text_delivered, light_delivered=reaction_delivery),
                    **({"light_delivered": light_delivered} if light_delivered is not None else {}),
                },
            )

    # The owning session_scope has committed. This observability-only write
    # can neither publish a rolled back choice nor own delivery authorization.
    for diagnostic in diagnostic_updates:
        await publish_inbound(**diagnostic)

    # **无条件记一条**，但空轮询降到 DEBUG。
    #
    # 无条件：否则"轮询跑了但没窗口到期"和"轮询压根没跑"在日志里长得一样，
    # 而那正是排查"她为什么几小时没在群里说话"时的第一个岔路口。
    # 降级：tick 间隔只有几秒，空轮询全记 INFO 会把日志刷满（实测部署实例上
    # 每 6 秒一条），真正的信号就被淹了。要排查时把级别调到 DEBUG 即可。
    saved = max(0, baseline - calls)
    emit_event(
        logger,
        logging.INFO if polls else logging.DEBUG,
        event_name="attention_tick_completed",
        message="群聊轮询完成",
        attributes={
            "windows_polled": polls,
            "llm_calls": calls,
            "baseline_calls": baseline,
            "saved_calls": saved,
            "replied": replied,
            "reply_failed": reply_failed,
            "reply_delivery_enabled": bool(reply_delivery_enabled),
        },
    )


@handler("intent.tick")
async def handle_intent_tick(payload: dict) -> None:
    """Atomically hand each due intent to exactly one owner."""
    from ling.kernel.independent_activity import reconcile_desktop
    from ling.kernel.intent_handoff import handoff_due

    async with session_scope() as session:
        await reconcile_desktop(session, actor=get_settings().actor_id, now=utcnow())
        await handoff_due(session, actor_id=get_settings().actor_id, now=utcnow(),
                          limit=int(payload.get("limit") or 20))


@handler("proactive.collect")
async def handle_proactive_collect(payload: dict) -> None:
    """收集主动候选。**只登记，不发送。**

    这条 handler 从来没有"影子模式"开关：收集本身就只有一种行为——把候选
    写进库里。原来那个 `shadow` 只被原样抄进返回值、不参与任何逻辑，
    用户改它毫无作用，还容易让人以为"关掉影子就会真发"。

    真正发送由 `proactive.dispatch` 负责，开关是配置项
    `proactive_delivery_enabled`。是否要发、过不过门控，
    在 `ProactivityService.gate` 与 `DeliveryService` 里，这里不重复实现。
    """
    from ling.domains.proactive.service import ProactivityService
    from ling.kernel.continuity_sharing import activity_candidates

    actor_id = get_settings().actor_id
    now = utcnow()
    async with session_scope() as session:
        service = ProactivityService(session, actor_id=actor_id)
        result = await service.collect_candidates(
            now=now, additional=await activity_candidates(session, actor_id=actor_id, now=now),
        )
        await service.expire_stale(now)
    if result["created"] or result["skipped_duplicate"]:
        logger.info(
            "主动候选：新增 %d 条、去重跳过 %d 条",
            result["created"],
            result["skipped_duplicate"],
        )



# 活动类别的中文说法。给用户看的文案里不该出现 `reading` 这种槽位名——
# 那是内部标识，漏到回复里会立刻显得机械。
_ACTIVITY_LABELS = {
    "reading": "读书",
    "writing": "写东西",
    "resting": "休息",
    "cooking": "做饭",
    "walking": "散步",
}


def _activity_label(kind: str) -> str:
    return _ACTIVITY_LABELS.get(str(kind), "手头的事")


async def _plan_window_ended(session, plan_id: str, *, now):  # noqa: ANN001, ANN202
    """这条计划的时间窗是否已经结束。"""
    from ling.domains.agenda.service import _aware as _as_aware
    from ling.infra.models import AgendaPlanRow

    plan_row = await session.get(AgendaPlanRow, plan_id)
    return plan_row is not None and _as_aware(plan_row.end_at) <= now


# 旧路径的周期（600 秒）**已不再使用**：`life.plan` 移出 `PERIODIC_JOBS`，
# 只剩手工触发。留着这个数字是为了让"它原本多久跑一次"在代码里可查，
# 而不是让人以为它还在按时跑。
LIFE_PLAN_SECONDS = 600.0
# 今天是否已经尝试排过日程（进程内）。多副本会各自尝试一次，
# 但 `max_live_plans` 是硬上限，不会排爆。
#
# 注意：**它不是权威**。进程内状态一重启就归零，所以"旧路径该不该跑"
# 由 `_new_timeline_owns()` 查 DB 判断；这里只防同一进程内重复排。
_LAST_PLAN_DATE: str = ""


def parse_plan_json(text: str) -> list[dict]:
    """从模型输出里抠出日程数组。**宽容但不猜**。

    模型经常加解释、用 ```json 包裹、或者只写一个对象。这里只接受
    带 title 的条目，其它一律丢弃——宁可她今天少做一件，也不要写进
    一条看不出是什么的日程。
    """
    import json
    import re

    if not text:
        return []
    cleaned = text.strip()
    fenced = re.search(r"```(?:json)?\s*(.+?)```", cleaned, re.S)
    if fenced:
        cleaned = fenced.group(1).strip()
    start = cleaned.find("[")
    end = cleaned.rfind("]")
    if start >= 0 and end > start:
        cleaned = cleaned[start : end + 1]
    try:
        data = json.loads(cleaned)
    except ValueError:
        return []
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return []
    out: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        start_at = str(item.get("start") or "").strip()
        if not title or not re.fullmatch(r"\d{1,2}:\d{2}", start_at):
            continue
        try:
            minutes = int(item.get("minutes") or 60)
        except (TypeError, ValueError):
            minutes = 60
        minutes = max(15, min(180, minutes))
        out.append({"title": title[:120], "start": start_at, "minutes": minutes})
    return out[:3]


async def _new_timeline_owns(session, *, actor_id: str) -> bool:  # noqa: ANN001
    """新时间轴是否已经接管这个 actor（= 旧 `life.plan` 是否必须停手）。

    判据取**数据**而不是开关：`day_plans` 有行，说明新时间轴真的为这个 actor
    产出过计划（21:00 的 due、凌晨的 catch-up，或醒点后的 late 兜底都会建行）。
    在这种情况下再让旧路径自动排 1–3 件小事，就是同一段时间轴上两份安排，
    谁读哪一份取决于读者，没法解释也没法撤。

    不能只看"代码里注册了 life.schedule"：那是**能力**，不是**事实**。
    也不能看进程内变量：worker 重启后它归零，旧路径会偷偷复活。
    """
    from ling.infra.models import DayPlanRow

    row = (
        await session.execute(
            select(DayPlanRow.id).where(DayPlanRow.actor_id == actor_id).limit(1)
        )
    ).first()
    return row is not None


@handler("life.plan")
async def handle_life_plan(payload: dict) -> None:
    """**旧**路径：让她自己排今天的 1–3 件小事（已退出自动调度）。

    为什么曾经需要它：`life.tick` 只在"有到点的计划"时才开活动，而计划
    从来没有来源——于是活动表永远是空的，界面上"她此刻在做什么"永远
    "没有登记中的活动"。她因此没有生活，只有一个能聊天的空壳。

    设计取舍：
    - 一天只排一次（醒来之后、且当天还没有在手的计划）
    - 只安排"与人格相符的日常小事"，吃饭睡觉这类不需要记录
    - 模型给不出可用结果就**不排**，绝不硬编"她在看书"

    ## 为什么它不再是周期任务

    新时间轴（`life.schedule` + `schedule.outline`）已经接管"今天/明天做什么"。
    两套一起跑就是**两份日程**：`agenda_plans` 一套、`day_plans` 一套，界面
    与 `life.tick` 都会各看一半，谁也不知道哪份算数。所以它从
    `PERIODIC_JOBS` 移出，列进 :data:`LEGACY_MANUAL_TOPICS`——只留手工触发。

    另外还有一道**数据闸**：一旦这个 actor 已经有 `day_plans` 行（新时间轴
    确实产出过计划），即使有人手工/旧配置把它调起来，也不会再自动生成。
    旧 `agenda_plans` 仍然可读，手工小事仍走 `AgendaService.propose_plan`，
    不经过这里。确需重建旧行为时传 ``{"force": true}``——**默认关闭**。
    """
    global _LAST_PLAN_DATE

    from ling.domains.agenda.service import AgendaService
    from ling.domains.persona.service import PersonaService
    from ling.infra.security import SecretBox
    from ling.ports.model import ChatMessageIn
    from ling.settings.service import ConfigService

    settings = get_settings()

    # 数据闸放在模型路由检查**之前**：新时间轴接管后，这里该记的是"旧路径
    # 已停用"，而不是一条会把人带偏的"模型路由未就绪"。
    if not payload.get("force"):
        async with session_scope() as session:
            if await _new_timeline_owns(session, actor_id=settings.actor_id):
                emit_event(
                    logger,
                    logging.INFO,
                    event_name="life_plan_retired",
                    message="旧日程生成已停用：新时间轴已接管",
                    attributes={
                        "reason_code": "new_timeline_active",
                        "hint": "手工小事走 AgendaService.propose_plan；确需旧路径传 force=true",
                    },
                )
                return

    router = _MEMORY_ROUTER
    if router is None:
        emit_event(
            logger,
            logging.WARNING,
            event_name="life_plan_skipped",
            message="日程未生成：模型路由未就绪",
            attributes={"reason_code": "model_router_unavailable"},
        )
        return

    actor_id = settings.actor_id
    async with session_scope() as session:
        agenda = AgendaService(session, actor_id=actor_id)
        routine = await agenda.routine()
        now = utcnow()
        from ling.domains.agenda.service import _tz

        local = now.astimezone(_tz(routine.timezone))
        today = local.date().isoformat()

        if today == _LAST_PLAN_DATE:
            return
        if not routine.is_awake(now):
            return
        # 离休息时间不足 40 分钟就不排了：排了也没时间做完，
        # 只会让"她正在做一件马上要被打断的事"。
        minutes_now = local.hour * 60 + local.minute
        if 0 <= routine.rest_minute - minutes_now < 40:
            _LAST_PLAN_DATE = today
            emit_event(
                logger,
                logging.DEBUG,
                event_name="life_plans_proposed",
                message="今日日程未生成：临近休息时间",
                attributes={"created": 0, "reason_code": "too_close_to_rest"},
            )
            return
        if await agenda.upcoming():
            # 已经有在手的计划（可能是昨天排的、还没做完），不重复排
            _LAST_PLAN_DATE = today
            return

        # 排日程时"她是谁"用当前激活的人格；没人格时用一个空视图
        # （下面的代码只读 `display_name` / `traits`，空就是"没有设定"）。
        from ling.domains.persona.service import empty_persona_view

        persona = await PersonaService(session).get_or_none() or empty_persona_view()
        config = ConfigService(
            session,
            SecretBox(settings),
            test_mode_default=settings.test_mode,
        )
        effective = await config.effective()
        # 旧版日程任务与时间线共用同一选择，停用后也不能另找对话模型。
        profile = "life.plan"
        if not effective.resolve_profile(profile).usable:
            return
        # **必须告诉它现在几点**。不说的话模型会顺着"今天"排上午的时间，
        # 而此刻已经是下午/晚上——那些时段全被"过去不排"的规则丢掉，
        # 结果是"parsed=3 但 created=0"（实测在部署实例上就是这样）。
        now_local = local.strftime("%H:%M")
        prompt = (
            f"你是{persona.display_name}。你的人设片段：\n"
            f"{(persona.system_prompt or '')[:1200]}\n\n"
            f"今天是 {today}，现在已经是 {now_local}。\n"
            "请为**今天剩下的时间**安排 1-3 件你会做的日常小事。\n"
            "要求：\n"
            f"- 所有时间必须**晚于 {now_local}**，且早于夜里休息\n"
            "- 只安排符合你性格与身份的小事（看书、散步、收拾、做手工之类）\n"
            "- 时间用 24 小时制 HH:MM，每件 30-120 分钟\n"
            "- 不要安排吃饭睡觉这种不需要记录的\n"
            "只输出 JSON 数组，不要解释：\n"
            '[{"title":"看两章小说","start":"10:30","minutes":60}]'
        )
        chunks: list[str] = []
        try:
            async for chunk, _outcome in router.stream(  # type: ignore[attr-defined]
                effective,
                profile=profile,
                messages=[ChatMessageIn(role="user", content=prompt)],
                allow_fallback=allows_model_fallback(effective, profile),
            ):
                if chunk.delta:
                    chunks.append(chunk.delta)
        except Exception as exc:  # noqa: BLE001 - 排不出日程不该影响别的任务
            kind = getattr(getattr(exc, "kind", None), "value", "") or type(exc).__name__
            emit_event(
                logger,
                logging.WARNING,
                event_name="life_plan_skipped",
                message="日程未生成：模型调用失败",
                attributes={"reason_code": "model_error", "error_kind": kind},
            )
            return

        plans = parse_plan_json("".join(chunks))
        created = 0
        for item in plans:
            hour, minute = (int(x) for x in item["start"].split(":"))
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                continue
            start_at = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
            end_at = start_at + timedelta(minutes=item["minutes"])
            if end_at <= now.astimezone(_tz(routine.timezone)):
                continue  # 已经过去的时间段不排
            try:
                view = await agenda.propose_plan(
                    kind="simulated",
                    title=item["title"],
                    start_at=start_at.astimezone(UTC),
                    end_at=end_at.astimezone(UTC),
                    commitment_level="tentative",
                )
            except ValueError:
                continue
            if view is not None:
                created += 1

        _LAST_PLAN_DATE = today
        emit_event(
            logger,
            logging.INFO if created else logging.WARNING,
            event_name="life_plans_proposed",
            message="今日日程已安排" if created else "今日日程未生成",
            attributes={
                "created": created,
                "parsed": len(plans),
                "date": today,
                "reason_code": "" if created else "model_returned_no_usable_plan",
            },
        )


# ---------------------------------------------------------------- 新时间轴的段边界（阶段 2）
#
# 新时间轴分别记录段内模拟动作和完成结果。只走到时段结束的活动仍暂停待复核。
#
# 旧 clock-only 路径只对旧 `agenda_plans` 的活动生效（它自己的证据闸
# `ling.domains.evidence` 也仍然兜底）；新时间轴的段整条不走那条路。

# 段类别 → 场景状态。没列到的一律 focus（"手头有事在做"）。
# `rest` 只给计划里的休息段；`free` 是"没定"，所以场景回 unknown 而不是编一个。
SCENE_STATE_BY_KIND: dict[str, str] = {
    "rest": "rest",
    "social": "chat",
    "errand": "errand",
    "walk": "errand",
    "commute": "errand",
    "exercise": "errand",
    "free": "unknown",
}


def _scene_state_for_kind(kind: str) -> str:
    return SCENE_STATE_BY_KIND.get(str(kind), "focus")


async def _advance_timeline_boundaries(
    session, *, actor_id: str, now: datetime  # noqa: ANN001
) -> list[str]:
    """把新时间轴的段边界推进一格（幂等；返回人读的短标签，仅供日志）。

    各时段沿用同一个时钟：

    1. 来源段结束时结算已有的段内模拟动作，取消的段单独收尾，剩下的段交给复核；
    2. 覆盖 ``now`` 的睡眠锚点 → 暂停仍在跑的模拟活动、场景 ``rest``；
       **不创建睡眠活动**（睡眠锚点只是预计休息，不是"她睡着了"）；
    3. 覆盖 ``now`` 的叶段 → 按 ``schedule_segment_id`` **唯一去重**起活动，
       场景跟随它；TTL 只在"真实边界事件"或"活动仍 running"时续（设计 §3）；
    4. 没有覆盖段 → 场景回 ``unknown``（不硬编"我在看书"）。
    """
    from ling.domains.activity.service import ActivityService
    from ling.domains.agenda.timeline import boundary_view
    from ling.domains.presence.service import (
        SCENE_REFRESH_REASON_SEGMENT,
        SCENE_REFRESH_REASON_SLEEP,
        PresenceService,
    )
    from ling.kernel.desktop_activity import offer_activity
    from ling.settings.service import published_life_policy

    activity = ActivityService(session, actor_id=actor_id)
    presence = PresenceService(session, actor_id=actor_id, policy=await published_life_policy(session))
    await presence.settle_rest_boundary(now=now)
    view = await boundary_view(session, actor_id=actor_id, now=now)
    from ling.domains.presence.body import rest
    from ling.kernel.simulated_life import offer_bedtime

    resting = await rest(session, actor_id, now)
    if not resting.occupied:
        await offer_activity(session, actor_id=actor_id, view=view, now=now)
    actions: list[str] = []

    scheduled = await activity.scheduled()
    for item in scheduled:
        if item.schedule_segment_id and not view.covers_segment(item.schedule_segment_id):
            settled = await activity.advance_simulation(item.schedule_segment_id, now=now, active=False)
            if settled is None and item.state != "paused":
                ended = await activity.end_schedule_window(item.schedule_segment_id, now=now)
                settled = ended.action
            if settled:
                actions.append(f"end:{item.schedule_segment_id}:{settled}")
        elif item.plan_id and not item.schedule_segment_id and item.state == "running" and await _plan_window_ended(session, item.plan_id, now=now):
            await activity.transition(item.activity_id, "paused", now=now)
            actions.append(f"end_legacy:{item.activity_id}")

    if view.sleep is not None:
        await offer_bedtime(session, actor_id, view.sleep, now)
        for item in await activity.scheduled():
            if item.state == "running":
                await activity.transition(item.activity_id, "paused", now=now)
                actions.append(f"sleep_pause:{item.activity_id}")
        scene = await presence.scene(now=now)
        # Awake rest carries an activity id; sleep must not inherit it when
        # two adjacent segments happen to share the same scene label.
        if scene.state != "rest" or scene.activity_id is not None:
            await presence.commit_scene(state="rest", origin="simulated", now=now)
            actions.append("scene:rest")
        elif await presence.refresh_scene_ttl(
            reason=SCENE_REFRESH_REASON_SLEEP, now=now
        ):
            actions.append("scene:rest_ttl")
        return actions

    if resting.occupied:
        return actions

    # ③ 覆盖此刻的叶段：按段唯一去重起活动（重启/重复 tick 不会各开一个）。
    if view.active_leaf is not None:
        segment = view.active_leaf
        # 活动可见范围**只许收窄**：段哪怕是 public，"她此刻在做什么"也只是
        # subject_private；段更严时跟着段走（未知取值按最严处理）。
        from ling.domains.agenda.intents import strictest_visibility

        started = await activity.start_for_segment(
            segment_id=segment.segment_id,
            kind=segment.kind,
            place_id=segment.place_id,
            visibility=strictest_visibility(segment.visibility, "subject_private"),
            origin="simulated",
            source_event_ids=[
                f"schedule_segment:{segment.segment_id}",
                f"plan:{segment.plan_id}",
            ],
            now=now,
        )
        if started.created:
            from ling.kernel.independent_activity import offer

            # Only reading snapshots during a quiet week keeps projecting from the
            # same high-energy row, so a later recovery never has a low starting point.
            # Settle once on the actual transition, not on every read or repeated tick.
            await presence.settle(now=now)
            await offer(session, actor=actor_id, activity_id=started.activity.activity_id, now=now)
        if started.action == "existing":
            progressed = await activity.advance_simulation(segment.segment_id, now=now, active=True)
            if progressed:
                actions.append(f"{progressed}:{segment.segment_id}")
        if started.action in {"created", "resumed"}:
            actions.append(f"{started.action}:{segment.segment_id}")
        if started.activity.state != "running":
            # 这一段的活动已经收尾（取消/已暂停到终态）：不再拿它当"此刻在做什么"。
            return actions
        target_scene = _scene_state_for_kind(segment.kind)
        scene = await presence.scene(now=now)
        if (
            scene.state != target_scene
            or scene.activity_id != started.activity.activity_id
        ):
            await presence.commit_scene(
                state=target_scene,
                origin="simulated",
                activity_id=started.activity.activity_id,
                place_id=segment.place_id,
                source_event_ids=[f"schedule_segment:{segment.segment_id}"],
                now=now,
            )
            actions.append(f"scene:{target_scene}")
        # 真实边界事件（段仍覆盖此刻）+ 活动仍在 running：允许续 TTL。
        # 写成单个 `if … and …` 而不是 `elif …:` 里再套 `if`：`and` 短路，
        # `refresh_scene_ttl` 仍只在活动还在 running 时才被调用；`elif` 与上面
        # `commit_scene` 分支的互斥关系也不变，合并只是去掉一层缩进。
        elif started.activity.state == "running" and await presence.refresh_scene_ttl(
            reason=SCENE_REFRESH_REASON_SEGMENT,
            activity_running=True,
            now=now,
        ):
            actions.append("scene:ttl")
        return actions

    # ④ 此刻没有任何覆盖段：场景回 unknown，别拿旧场景自述。
    # 只有"她还声称在做事、但其实没有活动在跑"时才清：对话场景（chat）由
    # 对话路径维护，不在这里踩掉。
    if not any(item.state == "running" for item in await activity.scheduled()):
        scene = await presence.scene(now=now)
        if scene.state not in {"unknown", "chat"}:
            await presence.clear_scene(now=now)
            actions.append("scene:unknown")
    return actions


@handler("activity.notice.recognize")
async def handle_activity_notice(payload: dict) -> None:
    from ling.kernel.activity_notices import recognize

    await recognize(get_settings(), _MEMORY_ROUTER, **payload)


@handler("work.notice.recognize")
async def handle_work_notice(payload: dict) -> None:
    from ling.domains.result_notices import recognize
    from ling.kernel.independent_activity import _decision

    await recognize(get_settings(), _MEMORY_ROUTER, payload, decide=_decision)


@handler("life.bedtime")
async def handle_bedtime(payload: dict) -> None:
    from ling.kernel.simulated_life import bedtime

    await bedtime(get_settings(), _MEMORY_ROUTER, **payload)


@handler("activity.intent.consider")
async def handle_activity_intent_consider(payload: dict) -> None:
    from ling.kernel.independent_activity import consider

    if "life_boundary_id" in payload:
        from ling.kernel.solitude import reflect_gap

        if _MEMORY_ROUTER is not None and isinstance(payload["life_boundary_id"], str):
            await reflect_gap(
                get_settings(), _MEMORY_ROUTER, boundary_id=payload["life_boundary_id"], now=utcnow(),
            )
        return
    if "request_id" in payload:
        from ling.kernel.desktop_activity import decide_activity

        await decide_activity(get_settings(), _MEMORY_ROUTER, clock=utcnow, **payload)
        return
    await consider(
        get_settings(), _MEMORY_ROUTER, source_activity_id=payload["source_activity_id"], now=utcnow(),
        reflection_generation=payload.get("reflection_generation"),
    )


@handler("qq.action.check_claim")
async def handle_qq_action_claim_check(payload: dict) -> None:
    from ling.kernel.channel_actions import check_dispatch_claim
    if payload.get("contract") == 1 and isinstance(payload.get("operation_id"), str):
        await check_dispatch_claim(get_settings(), payload["operation_id"])


@handler("qq.action.observed")
async def handle_qq_action_observed(payload: dict) -> None:
    from ling.kernel.channel_actions import resume_observed_activity
    if payload.get("contract") == 1 and isinstance(payload.get("operation_id"),str):
        await resume_observed_activity(get_settings(),payload["operation_id"])


@handler("qq.action.reserved")
async def handle_reserved_qq_action(payload: dict) -> None:
    from ling.kernel.channel_actions import dispatch
    from ling.kernel.onebot_ipc import route_tool
    if payload.get("contract") == 1 and isinstance(payload.get("operation_id"),str):
        if await route_tool(get_settings(), payload["operation_id"]):
            return
        await dispatch(get_settings(),payload["operation_id"],_connector_for_window,decision="execute")


@handler("activity.intent.step")
async def handle_activity_intent_step(payload: dict) -> None:
    from ling.kernel.independent_activity import step
    from ling.models.call_evidence import track_calls

    async with track_calls("activity", payload["activity_id"], attempt=int(payload["step"])):
        await step(get_settings(), _MEMORY_ROUTER, activity_id=payload["activity_id"],
                   revision=int(payload["step"]), clock=utcnow, capability_resolver=_connector_for_window)


@handler("private_practice.run")
async def handle_private_practice(payload: dict) -> None:
    from ling.kernel.private_practice import perform

    await perform(get_settings(), _MEMORY_ROUTER, clock=utcnow, **payload)


@handler("desktop.activity.decide")
async def handle_desktop_activity_decide(payload: dict) -> None:
    from ling.kernel.desktop_activity import decide_activity

    await decide_activity(get_settings(), _MEMORY_ROUTER, clock=utcnow, **payload)


@handler("life.tick")
async def handle_life_tick(payload: dict) -> None:
    """生活推进：只在**时段边界或到点计划**时动手。

    为什么不能每分钟跑：那会让角色不断生成"完美日记"，
    既烧模型又不真实。真实的人是按事件推进的——起床、被打断、
    手头这件事做完了。

    两条路径**互斥**（按数据判定，不看开关）：

    - **新时间轴已接管**（`day_plans` 有行）→ 交给
      :func:`_advance_timeline_boundaries`，按段推进活动。有段内模拟动作时可结算模拟结果；
    - 否则走旧 `agenda_plans` 路径（下面这段逻辑保持不变）：醒着且有到点的
      计划 → 开模拟活动；该歇了 → 暂停；旧计划时段结束 → 旧的 clock-only
      收尾（它的证据种类仍是 `clock_only`，事实读侧（`ling.domains.evidence`）
      照旧排除它，所以不会因为这条旧路径产生新的"经历"）。
    """
    from ling.domains.activity.service import ActivityService
    from ling.domains.agenda.service import AgendaService
    from ling.domains.presence.service import PresenceService
    from ling.kernel.life_boundary import offer_if_free

    settings = get_settings()
    actor_id = settings.actor_id
    now = utcnow()
    async with session_scope() as session:
        agenda = AgendaService(session, actor_id=actor_id)
        routine = await agenda.routine()
        activity = ActivityService(session, actor_id=actor_id)

        if await _new_timeline_owns(session, actor_id=actor_id):
            actions = await _advance_timeline_boundaries(
                session, actor_id=actor_id, now=now
            )
            if actions:
                logger.info("时间轴边界推进: %s", ", ".join(actions))
            await offer_if_free(session, settings, now=now)
            return

        from ling.settings.service import published_life_policy

        presence = PresenceService(session, actor_id=actor_id, policy=await published_life_policy(session))
        await presence.settle_rest_boundary(now=now)
        awake = routine.is_awake(now)
        # Legacy plans advance independently of both attention and the newer segment timeline.
        scheduled = [a for a in await activity.scheduled() if a.plan_id and not a.schedule_segment_id]
        if not awake:
            for item in scheduled:
                if item.state == "running":
                    await activity.transition(item.activity_id, "paused")
            await presence.commit_scene(state="rest", origin="simulated")
            return

        for item in scheduled:
            if item.state == "running" and item.plan_id and await _plan_window_ended(session, item.plan_id, now=now):
                await activity.transition(
                    item.activity_id, "completed", completion_evidence=f"模拟活动「{item.kind}」的计划时段已结束",
                )
                await agenda.on_activity_completed(item.plan_id)
        due = await agenda.due_plans(now=now)
        for plan in due:
            if plan.end_at and plan.end_at <= now:
                continue
            existing = next((item for item in scheduled if item.plan_id == plan.plan_id), None)
            if existing and existing.state == "running":
                continue
            if existing is None:
                existing = await activity.propose(kind=plan.kind, plan_id=plan.plan_id, origin="simulated",
                                                  source_event_ids=[f"plan:{plan.plan_id}"])
                await agenda.set_state(plan.plan_id, "active")
            await activity.transition(existing.activity_id, "running")
            await presence.commit_scene(state="focus", activity_id=existing.activity_id, origin="simulated")
        if not due:
            await presence.clear_scene()
            await offer_if_free(session, settings, now=now)


@handler("memory.archive")
async def handle_memory_archive(payload: dict) -> None:
    """把保留期到期的记忆归档（不物理删除）。

    由 worker 定期触发（运维可投递本 topic，或由 schedule 循环产生）。
    归档不是删除：superseded_by 链与 Episode.source_event_ids 都引用 id，
    物理删除会断链，且备份恢复可能让已删内容复活。
    """
    from ling.domains.memory.service import MemoryService
    from ling.settings.service import published_memory_policy

    settings = get_settings()
    episode_days = int(payload.get("episode_days") or 180)
    async with session_scope() as session:
        # 归档判定要跟着已发布策略走：`max_retention_days` 是硬上限，
        # 行内 retention_days 只能更短（裁决见 docs/SETTINGS-TAXONOMY.md ④）。
        service = MemoryService(session, policy=await published_memory_policy(session))
        archived_rows = await service.archive_expired()
        archived_episodes = await service.archive_episodes(older_than_days=episode_days)
        from ling.domains.memory.gist_store import expire_projections
        from ling.domains.understanding.motives import expire

        # Disabling new decisions is not a reason to retain old private bodies past their limit.
        now = utcnow()
        await expire(
            session, actor=settings.actor_id, now=now,
            before=now - timedelta(days=service.policy.max_retention_days),
        )
        await expire_projections(session, policy=service.policy)
        # 压缩级联：同槽位的多条低价值记忆并成一条高层摘要。
        # 参照实现把它放在"睡眠维护"里——不压缩的话，用几个月后
        # 证据车道会被一堆"用户喜欢过 X"的碎片占满。
        compacted = await service.compact_low_value()
        # **媒体沉降**：把"她真的看过、但描述即将过期"的媒体，经筛选后
        # 写进长期记忆。用户原话：「看过的视频完整的解析留存一小段时间，
        # 过了一段时间之后……经过筛选，走记忆入库流程」。
        #
        # 不沉降的话，媒体描述只有最近 3 条能进上下文（`context.py:749`），
        # 三轮之后她就彻底忘了自己看过什么——用户问"上次那个视频"
        # 只能答不知道。
        sediment = None
        try:
            from ling.kernel.media_sediment import sediment_expired_evidence

            sediment = await sediment_expired_evidence(
                session, actor_id=settings.actor_id
            )
        except Exception as exc:  # noqa: BLE001 - 沉降失败不能拖垮归档
            logger.info("媒体沉降失败：%s", type(exc).__name__)
    if sediment is not None and sediment.written:
        logger.info(
            "memory.archive 媒体沉降：扫描 %d 条、写入 %d 条记忆、跳过 %d 条",
            sediment.scanned,
            sediment.written,
            sediment.skipped,
        )
    if compacted["groups"]:
        logger.info(
            "memory.archive 压缩级联：合并 %d 组、归档 %d 条",
            compacted["groups"],
            compacted["archived"],
        )
    if archived_rows or archived_episodes:
        logger.info(
            "memory.archive 完成：归档 %d 条记忆、%d 条情节",
            archived_rows,
            archived_episodes,
        )


_SUMMARY_SCOPE = "window.summary.rewrite"


def _summary_revision():
    """同一窗口只记最近一次成功结果的指纹。正文、来源或覆盖范围变化都需要重算。"""
    from sqlalchemy import Text, func

    from ling.infra.models import WindowContext

    material = func.json_build_array(
        WindowContext.id, WindowContext.summary_through_sequence, WindowContext.summary_message_count,
        WindowContext.context_sources, WindowContext.summary,
    ).cast(Text)
    return func.encode(func.sha256(func.convert_to(material, "UTF8")), "hex")


def _summary_pending():
    from ling.infra.models import IdempotencyKey, WindowContext

    return ~select(IdempotencyKey.id).where(
        IdempotencyKey.scope == _SUMMARY_SCOPE,
        IdempotencyKey.key == WindowContext.window_id,
        IdempotencyKey.result_ref == _summary_revision(),
    ).correlate(WindowContext).exists()


@handler("window.summary")
async def handle_window_summary(payload: dict) -> None:
    """用模型把确定性摘要在后台换成更连贯的版本（可选，失败不影响主链）。

    分工是刻意的：
    - 主链上的 ``_rollup_summary`` 做**确定性压缩**（逐条截取要点）。
      每轮调模型做摘要会让首字延迟和费用都翻倍，而摘要只需要"接上话题"。
    - 这里在后台把它换成更连贯的版本，用 ``memory.extract`` 职责。

    三条不变式：
    1. **不推进 ``through_sequence``**。这个处理器只改善措辞，
       不改变"摘要覆盖到第几条"。推进了会跳过没进摘要的消息。
    2. **拿不到就保留原摘要**。模型不可用、返回空、抛错——一律不写。
       丢掉旧摘要换一段空话，比不改更糟。
    3. **重写后长度不能明显缩水**。模型很容易把十条压成一句"聊了聊近况"，
       那等于悄悄丢信息；缩到 40% 以下就不采纳。
    """
    from sqlalchemy import func, select, update
    from sqlalchemy.dialects.postgresql import insert

    from ling.domains.conversation.context_sources import context_sources_available
    from ling.infra.models import IdempotencyKey, WindowContext, utcnow
    from ling.infra.security import SecretBox, new_id
    from ling.settings.service import ConfigService

    window_id = str(payload.get("window_id") or "")
    if not window_id:
        return

    router = _MEMORY_ROUTER
    if router is None:
        logger.info("window.summary 跳过：模型路由未就绪 window=%s", window_id)
        return

    settings = get_settings()
    async with session_scope() as session:
        # 两天的任务、重放和过期租约可能撞在一起。只互斥同窗口的改写，
        # 不拿窗口行锁等待模型，保留聊天、撤回与更正的写入机会。
        key = f"{_SUMMARY_SCOPE}:{window_id}"
        if not await session.scalar(select(func.pg_try_advisory_xact_lock(func.hashtextextended(key, 0)))):
            return
        current = (
            await session.execute(
                select(WindowContext, _summary_revision()).where(
                    WindowContext.window_id == window_id, _summary_pending(),
                    context_sources_available(WindowContext),
                )
            )
        ).one_or_none()
        if current is None:
            return
        ctx, revision = current
        original = ctx.summary or ""
        if not original.strip():
            return

        config = ConfigService(
            session,
            SecretBox(settings),
            test_mode_default=settings.test_mode,
            persona_id=settings.persona_id,
        )
        try:
            effective = await config.effective()
            rewritten = await _rewrite_summary(router, effective, original)
        except Exception as exc:  # noqa: BLE001 - 摘要失败不影响主链
            logger.info("window.summary 失败，保留原摘要 window=%s: %s", window_id, type(exc).__name__)
            return

        if not rewritten:
            return
        if len(rewritten) < len(original) * 0.4:
            logger.info(
                "window.summary 重写后明显缩水（%d -> %d），保留原摘要 window=%s",
                len(original),
                len(rewritten),
                window_id,
            )
            return

        saved = await session.scalar(
            update(WindowContext).where(
                WindowContext.id == ctx.id,
                WindowContext.updated_at == ctx.updated_at,
                _summary_revision() == revision,
                context_sources_available(WindowContext),
            ).values(summary=rewritten[:8000], updated_at=utcnow()).returning(_summary_revision())
        )
        if saved is None:
            return
        # 同事务记录改写后的版本。模型失败或来源已变化时不消费这次机会。
        await session.execute(
            insert(IdempotencyKey).values(
                id=new_id("idem"), scope=_SUMMARY_SCOPE, key=window_id, result_ref=saved,
            ).on_conflict_do_update(
                index_elements=["scope", "key"], set_={"result_ref": saved, "created_at": utcnow()},
            )
        )
        logger.info("window.summary 已重写 window=%s（%d -> %d 字）", window_id, len(original), len(rewritten))


SUMMARY_PROMPT = (
    "下面是一段对话的压缩摘要草稿。请把它改写得更连贯、更像回忆："
    "保留所有人名、时间、约定和用户明确说过的偏好，不要新增原文没有的内容，"
    "不要评论，不要分点，直接给出改写结果。中文。"
)


async def _rewrite_summary(router: object, effective: object, original: str) -> str:
    """调 memory.extract 职责重写摘要。

    只用这一个职责，**不做跨职责回退**——用 dialogue 模型顺手重写摘要，
    会让对话预算被摘要任务吃掉，而且摘要质量与对话质量是两回事。
    """
    return await stream_memory_extract(router, effective, SUMMARY_PROMPT, original[:6000])


async def recover_dangling_turns() -> int:
    """把**确实悬空**的轮次标记为 failed（可重试）。

    此前实现的真实缺陷：原实现无条件把所有 pending/streaming 轮次标为
    failed——多副本部署时 worker 启动会误杀另一个实例正在处理的轮次，
    用户看到"生成中"突然变失败。

    修正：只处理 ``updated_at`` 早于阈值的。活跃轮次每次落库都会刷新它。
    """
    from datetime import timedelta

    from ling.capabilities.voice_reply import recover_synthesis_jobs

    cutoff = utcnow() - timedelta(minutes=DANGLING_TURN_MINUTES)
    async with session_scope() as session:
        recovered_speech = await recover_synthesis_jobs(session, cutoff=cutoff)
        result = await session.execute(
            update(Turn)
            .where(
                Turn.state.in_(["pending", "streaming", "stopping"]),
                Turn.updated_at < cutoff,
            )
            .values(
                state="failed",
                error_code="cancelled",
                error_detail=f"超过 {DANGLING_TURN_MINUTES} 分钟无更新，判定为中断",
            )
        )
        count = int(getattr(result, "rowcount", 0) or 0)
    if count:
        logger.warning("恢复 %d 个长时间无更新的轮次为 failed", count)
    if recovered_speech:
        logger.warning("恢复 %d 个中断语音作业为 uncertain", recovered_speech)
    return count


async def replay_dead_events() -> int:
    """把 dead 状态的事件重新入队（运维接口，不做自动重试）。

    为什么要人工：连续失败通常意味着规则或数据有问题，
    自动重放只会反复失败并刷日志。修好原因后再调用本函数。
    """
    async with session_scope() as session:
        result = await session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.state == "dead")
            .values(state="pending", attempts=0, available_at=utcnow())
        )
        count = int(getattr(result, "rowcount", 0) or 0)
    if count:
        logger.info("已重新入队 %d 条 dead 事件", count)
    return count


async def check_and_notify_alerts() -> dict:
    """检查运维状态并在需要时推送告警。

    由 worker 定期调用。不做这一步的话 `/v1/health/ops` 只是一个
    "要主动去看才有用"的端点——而无人值守时没人会去看。
    """
    from ling.ops.notify import notify_if_needed

    settings = get_settings()
    url = getattr(settings, "alert_webhook_url", "") or ""
    try:
        from ling.api.routes.ops import collect_status

        async with session_scope() as session:
            status = await collect_status(session, data_dir=settings.data_dir)
            if not url:
                # 没配推送目标也要留下痕迹：日志里能看出"当时有告警"
                if status.get("status") != "ok":
                    logger.warning(
                        "运维告警（未配置 LING_ALERT_WEBHOOK_URL，仅记日志）: %s",
                        ", ".join(
                            f"{i['name']}({i['reason']})" if i.get("reason") else i["name"]
                            for i in status["items"]
                            if i.get("severity") != "ok"
                        ),
                    )
                return {"sent": [], "skipped": [], "cleared": []}
            result = await notify_if_needed(
                session, status=status, webhook_url=url, base_url="ling-worker"
            )
        if result.get("sent"):
            logger.info("已推送告警: %s", ", ".join(result["sent"]))
        return result
    except Exception as exc:  # noqa: BLE001 - 告警检查失败不能拖垮 worker
        logger.info("告警检查失败: %s", type(exc).__name__)
        return {"sent": [], "skipped": [], "cleared": []}


async def enqueue_maintenance() -> int:
    """把周期性维护任务投递到 outbox。

    此前实现的缺口：memory.archive handler 写好但**没有调度来源**，
    永远不会自动运行（只能手工触发），到期记忆就不会被归档。

    这里由 worker 主循环定期投递。为什么用 outbox 而不是直接调用：
    - 与 设计文档 §4.3 的"同库任务 + outbox worker"一致
    - 多副本时靠 outbox 状态机去重（同一维护任务不会并行跑）
    - 失败可重试、可审计

    幂等：维护任务带日期桶（如 ``archive:2026-10-27``），
    同一桶已存在（pending/done）就不重复投递。
    """
    from datetime import UTC, datetime

    bucket = datetime.now(UTC).strftime("%Y-%m-%d")
    # 承诺投递用小时桶：到期提醒需要比每日归档更及时，
    # 但也不必每分钟扫；一小时粒度对"提醒"够用。
    hour_bucket = datetime.now(UTC).strftime("%Y-%m-%dT%H")
    task_id = f"maint_archive_{bucket}"

    created = 0
    async with session_scope() as session:
        existing = await session.get(OutboxEvent, task_id)
        if existing is None:
            session.add(
                OutboxEvent(
                    id=task_id,
                    topic="memory.archive",
                    payload={"bucket": bucket, "episode_days": 180},
                )
            )
            created += 1
        # 到期承诺：每小时扫一次，避免"能创建但永远不触发"
        dispatch_id = f"maint_commitment_{hour_bucket}"
        if await session.get(OutboxEvent, dispatch_id) is None:
            session.add(
                OutboxEvent(
                    id=dispatch_id,
                    topic="commitment.dispatch",
                    payload={"bucket": hour_bucket},
                )
            )
            created += 1
    if created:
        logger.info("已投递维护任务 %d 条（归档/承诺投递）", created)
    return created


async def enqueue_window_summaries(limit: int = 20) -> int:
    """给最近有摘要的窗口投递 ``window.summary``。

    为什么需要这个："handler 写好了但没有调度来源"已经犯过一次
    （``memory.archive`` 的注释里记着）。树倒不响没人听见——
    处理器写得再好，没人投递就等于不存在。

    筛选条件刻意保守：
    - 只取 24 小时内更新过的窗口摘要。历史窗口的摘要不会再变，
      反复重写只是白花钱。
    - 每次最多 ``limit`` 个，避免一次投递把 outbox 刷满。
    - 用日期桶做幂等键：同一天同一个窗口只投一次。

    已成功改写的同一份材料跨日跳过。重放旧任务时，处理器会再核对一次。
    """
    from sqlalchemy import case, func, select
    from sqlalchemy.dialects.postgresql import insert

    from ling.domains.conversation.context_sources import context_sources_available
    from ling.infra.models import WindowContext

    now = utcnow()
    bucket = now.date().isoformat()
    # 保留已有日桶键。超长窗口 ID 另用短键，以免单个窗口阻断整批投递。
    prefix = f"maint_summary_{bucket}_"
    task_id = case(
        (func.length(WindowContext.window_id) <= 64 - len(prefix), prefix + WindowContext.window_id),
        else_=f"sum_{bucket}_" + func.md5(WindowContext.window_id),
    )
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(task_id, WindowContext.window_id)
                .where(
                    WindowContext.updated_at >= now - timedelta(hours=24),
                    func.btrim(WindowContext.summary, " \t\r\n") != "",
                    _summary_pending(), context_sources_available(WindowContext),
                    ~select(OutboxEvent.id).where(OutboxEvent.id == task_id).correlate(WindowContext).exists(),
                )
                .order_by(WindowContext.updated_at.desc(), WindowContext.window_id)
                .limit(limit)
            )
        ).all()
        if not rows:
            return 0
        created_ids = await session.scalars(
            insert(OutboxEvent).values([
                {"id": event_id, "topic": "window.summary", "payload": {"window_id": window_id, "bucket": bucket}}
                for event_id, window_id in rows
            ]).on_conflict_do_nothing(index_elements=["id"]).returning(OutboxEvent.id)
        )
        created = len(created_ids.all())
    if created:
        logger.info("已投递窗口摘要重写 %d 条", created)
    return created


# 维护任务投递间隔（秒）。归档是低频操作，1 小时检查一次足够。
MAINTENANCE_INTERVAL_SECONDS = 3600


# 告警检查间隔：比维护任务密得多——"它不回话了"要尽快知道
ALERT_CHECK_SECONDS = 300.0
# 生活推进间隔。注意：这**不是**"每 5 分钟生成一份日记"——
# handler 只在时段边界或计划到点时真的动作，其余时候一次查询就返回。
LIFE_TICK_SECONDS = 300.0
# 主动候选收集间隔。影子模式，只记录不发送。
PROACTIVE_COLLECT_SECONDS = 300.0

# 注意力轮询的**调度**间隔。必须显著小于轮询器自己的间隔
# （基础 30 秒 / 聚焦 8 秒），否则那些间隔只是纸面数字。
# 原先它挂在 300 秒的收集器块里，等于"聚焦 8 秒"永远不会发生。
ATTENTION_TICK_SECONDS = 5.0

# 向量预计算可以慢：它是后台补积压，早几秒晚几秒无所谓。
EMBEDDING_BACKFILL_SECONDS = 300.0

# 媒体描述：给待描述的媒体证据跑视觉模型。拿不到就留空、下次再试。
MEDIA_DESCRIBE_SECONDS = 60.0
# 媒体读取作业的清理周期。裁决要求"清理周期固定 ≤60 秒"，所以它不能跟着
# 其它小时级的周期走。60 秒也是"非终态作业最迟在 deadline + 一个清理周期后
# 终结"这条验收的量化依据。
MEDIA_READ_CLEANUP_SECONDS = 60.0

# 自我时间线：把已完成且有证据的活动派生为"我做过这件事"。
SELF_TIMELINE_SECONDS = 300.0

# 延后回复的到期扫描。**必须明显小于她可能选择的最短延后时长**，否则"她选了
# 5 秒"会变成"实际 20 秒后才动"。
#
# 为什么是 5 秒而不是 1 秒：扫描本身零模型、只查一次索引的短事务，但每秒醒一次
# 在空转上纯属浪费（同一进程还有别的循环）。5 秒的最坏误差对"她自己说等 90 秒"
# 这种量级完全可接受，对她可能选择的最小值也不至于明显违约。
DEFERRED_REPLY_SWEEP_SECONDS = 5.0

# 过期登录会话清理。小时级足够：过期会话多留一小时没有任何风险，
# 而清理本身没有业务价值，不该占更密的节奏。
SESSION_PURGE_SECONDS = 3600.0

# 记忆真删的清理阶段。用户点了"删除"之后，请求阶段已同步完成（代次 +1、
# 墓碑、取消在途事件），这一步只是把库里剩下的行物理删掉。
#
# 30 秒：删除是用户主动发起、正在等待结果的动作，"过一会儿才真正消失"
# 会让用户怀疑没生效；但也不能放到请求里同步跑（数据量可能几十万行）。
MEMORY_PURGE_SECONDS = 30.0

# 主动草稿：给候选生成开场白（只生成不发送）。
# 跟收集器同节奏即可——刚收集到的候选下一轮就有草稿。
PROACTIVE_DRAFT_SECONDS = 300.0

# 主动投递：看配置项 proactive_delivery_enabled。
PROACTIVE_DISPATCH_SECONDS = 300.0

# 出站投递对账：把 `operations.state='uncertain'` 与
# `kind='delivery.pending'`（生成超时留下的"该发未发"）推向收敛。
#
# 工程初值 60 秒：uncertain 的投递最晚一分钟内会被查一次；令牌桶式的
# 每轮上限与条间间隔在 `domains/goals/delivery_reconcile.py` 里
# （`RECONCILE_BATCH` / `RECONCILE_PAUSE_SECONDS`），这里只管节奏。
# **独立 topic，不动 `life.schedule` 的主体**：它们互不依赖。
DELIVERY_RECONCILE_SECONDS = 60.0


def _should_run_maintenance(last: float, now: float, *, interval: float | None = None) -> bool:
    return (now - last) >= (interval or MAINTENANCE_INTERVAL_SECONDS)


async def refresh_memory_router_if_stale() -> None:
    """配置变更后重载 worker 侧的模型路由与密钥缓存。

    worker 只在启动时预热一次（`init_memory_router`）。不重载的话，
    在网页里换了密钥后，记忆提炼会一直用旧密钥静默失败并退回正则——
    用户看到的是"换了模型它还是记不住话"。
    """
    global _MEMORY_ROUTER, _SECRET_CACHE_REVISION
    if _MEMORY_ROUTER is None:
        return
    try:
        from ling.settings.refresh import current_revision

        async with session_scope() as session:
            latest = await current_revision(session)
        if latest == _SECRET_CACHE_REVISION:
            return
    except Exception as exc:  # noqa: BLE001
        logger.info("worker 配置版本检查失败: %s", type(exc).__name__)
        return
    # 走与 API 相同的重建路径
    await init_memory_router()


# ---------------------------------------------------------------- 生活调度（life.schedule）
#
# 设计 §3：扫描**只查 DB 到期边界**，一次模型调用都不做。真正干活的在
# `schedule.outline` / `schedule.seam` / `dream.generate` / `sleep.settle`
# 四个 outbox handler 里——它们各自在自己的连接、自己的事务边界里跑模型。
#
# 为什么必须这样切：
# - 扫描 60 秒一次，拿它调模型会把"每 60 秒"变成"每 60 秒一次的 60 秒调用"；
# - 到期判断必须能在没有模型、没有出网的进程里回答"该不该跑"；
# - 投递走 outbox，重启后由 DB 状态补投（进程内计数器 `_LAST_PLAN_DATE`
#   那种做法一重启就归零，旧路径会偷偷复活）。

# 扫描周期：设计 §3 的工程初值（健康运行时在 21:00–21:01 投递）。
LIFE_SCHEDULE_SECONDS = 60.0

# 醒前 catch-up 的退避（秒）：只有**可恢复**原因才补试，且同一目标日最多
# 投递 `OUTLINE_SCHEDULE_MAX_ATTEMPTS` 次（大纲预算本身最多 2 次调用）。
OUTLINE_SCHEDULE_RETRY_BACKOFF_SECONDS = 900.0
OUTLINE_SCHEDULE_MAX_ATTEMPTS = 3

# 醒后多久之内还值得补记一条 `missed`（零模型）：只补最近这一晚，
# 不为几天前没生成的梦翻旧账。
DREAM_MISSED_MARK_HOURS = 6

#: 预计入睡后多久开始整理记忆。给"睡前那几句话"留出落库时间：
#: 她可能在 bed_at 前刚说完什么，太早整理会漏掉。
CONSOLIDATION_DELAY_MINUTES = 30

#: 窗口过去多久之后不再补整理。停机一整天后恢复时，对同一批记忆做一次
#: "补课式"归档没有收益，用户看起来还莫名其妙。
CONSOLIDATION_CATCHUP_HOURS = 3


def _config_reader(session):  # noqa: ANN001, ANN202
    """构造"已发布配置"读取器（worker 侧唯一来源）。

    单独抽出来是为了让四个 handler 用同一份口径（test_mode/persona 一致），
    也让集成测试能只替换这一处就拿到可用的模型职责解析结果。
    """
    from ling.infra.security import SecretBox
    from ling.settings.service import ConfigService

    settings = get_settings()
    return ConfigService(
        session,
        SecretBox(settings),
        test_mode_default=settings.test_mode,
        persona_id=settings.persona_id,
    )


def _aware_moment(value: datetime | None) -> datetime | None:
    """Normalize naive timestamps as UTC before doing time arithmetic."""
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _wake_minute_or_none(routine) -> int | None:  # noqa: ANN001
    """`outline_due_decision` 要的 wake_minute；没有有效睡眠窗时是 ``None``。

    ``wake == rest`` 在作息里的语义是"没有有效睡眠窗"，不是"睡了 24 小时"。
    把它当 08:00 传下去，会让"午夜之后就算晚到"变成"等到 08:00 才算晚到"。
    """
    wake = int(routine.wake_minute) % (24 * 60)
    rest = int(routine.rest_minute) % (24 * 60)
    return None if wake == rest else wake


async def _enqueue_once(
    session,  # noqa: ANN001
    *,
    event_id: str,
    topic: str,
    payload: dict,
    now: datetime,
) -> bool:
    """按主键幂等投递一条 outbox 事件；已经存在（任何状态）就不投。

    幂等键就是**事件 id 本身**：`outbox_events.id` 是主键，重复扫描时
    先查后插，再加上嵌套事务兜住"两个 worker 同时插"的竞态。
    """
    from sqlalchemy.exc import IntegrityError

    if await session.get(OutboxEvent, event_id) is not None:
        return False
    try:
        async with session.begin_nested():
            session.add(
                OutboxEvent(
                    id=event_id,
                    topic=topic,
                    payload=payload,
                    available_at=now,
                    created_at=now,
                )
            )
            await session.flush()
    except IntegrityError:
        # 另一个 worker 同时投了同一条：主键兜底，这不是错误。
        return False
    return True


async def _stale_outline_call_days(
    session, *, actor_id: str, now: datetime  # noqa: ANN001
) -> list[date]:
    """有"过期模型租约"的目标日：那一版大纲预留了预算但没提交。

    预算不退款（设计 §3），但**目标日本身需要补跑**——不补的话这一天永远
    停在 `pending`，直到醒点后由 late 相位兜底。这里只读，不改那行：
    过期 attempt 的最终状态归调用它的服务，worker 不替别人写状态。
    """
    from ling.domains.agenda.timeline import OUTLINE_KIND
    from ling.infra.models import BehaviorModelCallRow

    rows = (
        await session.execute(
            select(BehaviorModelCallRow.plan_day)
            .where(
                BehaviorModelCallRow.actor_id == actor_id,
                BehaviorModelCallRow.kind == OUTLINE_KIND,
                BehaviorModelCallRow.state == "reserved",
                BehaviorModelCallRow.lease_until.is_not(None),
                BehaviorModelCallRow.lease_until < now,
            )
            .distinct()
        )
    ).scalars()
    return [item for item in rows if item is not None]


def _like_prefix(value: str) -> str:
    """把字面量变成 LIKE 前缀模式（转义 ``%`` / ``_`` / ``\\``）。

    实现搬到了 :func:`ling.kernel.outbox.like_prefix`：手动生成日程
    （`domains/agenda/outline_jobs.py`）也要按"同一天的 outbox 事件"判断在途，
    而跨模块 import 一个下划线私有名，改它的形状时不会有任何调用点报错。
    这里保留同名薄封装，本文件内的既有调用点不用改。
    """
    from ling.kernel.outbox import like_prefix

    return like_prefix(value)


async def _schedule_outline(
    session,  # noqa: ANN001
    *,
    actor_id: str,
    plan_day: date,
    phase: str,
    now: datetime,
    timezone: str,
    timezone_source: str,
    routine_revision: int,
) -> bool:
    """按"目标日 + 相位"投递一次大纲作业（同一天重复扫描不重复投）。

    幂等键 = 目标日 + 快照版本（tz_rev/routine_rev）+ 尝试号：
    - 快照没变时 key 稳定 → 重复扫描只看到已有事件，不会再投；
    - 快照（时区/作息）变了 → 新 key，需要重排（`ensure_day_plan` 自己会
      判断"快照没变就返回 unchanged"，所以不会白烧模型）；
    - 可恢复失败（模型暂不可用/超时/报错）→ 醒前最多再补两次，带 15 分钟
      退避；醒后时段补排走独立的幂等键。
    """
    from ling.domains.agenda.outline_jobs import job_like_prefix
    from ling.domains.agenda.timeline import (
        FINAL_REASON_CODES,
        PHASE_LATE,
        RETRYABLE_REASON_CODES,
        load_day_plan,
    )

    row = await load_day_plan(session, actor_id=actor_id, plan_day=plan_day)
    tz_rev = int(row.timezone_revision) if row is not None else 0
    routine_rev = int(row.routine_revision) if row is not None else routine_revision
    prefix = job_like_prefix(actor_id=actor_id, plan_day=plan_day)
    base = f"{prefix}t{tz_rev}:r{routine_rev}"
    jobs = list(
        (
            await session.execute(
                select(OutboxEvent)
                .where(OutboxEvent.id.like(_like_prefix(prefix), escape="\\"))
                .order_by(OutboxEvent.created_at, OutboxEvent.id)
            )
        ).scalars()
    )
    if any(str(event.state) in ("pending", "in_flight") for event in jobs):
        return False  # 已有在途作业：等它跑完再说
    prior = [event for event in jobs if event.id.startswith(f"{base}:")]

    snapshot_same = (
        row is not None
        and str(row.timezone) == timezone
        and int(row.routine_revision) == routine_revision
    )
    if row is None:
        if phase == PHASE_LATE:
            # 这一天**从来没跑过作业**（例如刚部署、或者已经过去很久）。
            # late 相位不会调模型，但凭空造一份"从中午开始的半日时间轴"
            # 不是补跑，是把"系统当时不在"伪装成"她今天就这样过"。
            # 真正的晚到是"夜里跑过但没成"——那种行一定存在，见下面分支。
            return False
        needs = True
    elif str(row.state) == "ready":
        needs = not snapshot_same
    elif str(row.state) == "degraded":
        reason = str(row.last_error_code or "")
        if reason in FINAL_REASON_CODES:
            needs = False
        elif not snapshot_same:
            needs = True
        else:
            needs = reason in RETRYABLE_REASON_CODES
    else:  # pending：占了行但一版都没提交（崩溃/中断）
        needs = True
    if not needs:
        return False

    attempt = len(prior) + 1
    if attempt > OUTLINE_SCHEDULE_MAX_ATTEMPTS:
        return False
    if prior:
        last = prior[-1]
        last_at = _aware_moment(last.processed_at or last.created_at)
        if (
            str(last.state) == "done"
            and phase != PHASE_LATE
            and last_at is not None
            and now - last_at
            < timedelta(seconds=OUTLINE_SCHEDULE_RETRY_BACKOFF_SECONDS)
        ):
            return False  # 退避窗口内不补试
    return await _enqueue_once(
        session,
        event_id=f"{base}:a{attempt}",
        topic="schedule.outline",
        payload={
            "actor_id": actor_id,
            "plan_day": plan_day.isoformat(),
            "phase": phase,
            "timezone": timezone,
            "timezone_source": timezone_source,
            "attempt": attempt,
            "scanned_at": now.isoformat(),
        },
        now=now,
    )


async def _schedule_outline_recovery(
    session,  # noqa: ANN001
    *, actor_id: str, plan_day: date, boundary: datetime, now: datetime,
) -> bool:
    from ling.domains.agenda.outline_jobs import job_like_prefix
    from ling.domains.agenda.timeline import load_day_plan, outline_needs_recovery

    row = await load_day_plan(session, actor_id=actor_id, plan_day=plan_day)
    if not outline_needs_recovery(row):
        return False
    prefix = job_like_prefix(actor_id=actor_id, plan_day=plan_day)
    inflight = await session.scalar(
        select(OutboxEvent.id).where(
            OutboxEvent.id.like(_like_prefix(prefix), escape="\\"),
            OutboxEvent.topic == "schedule.outline",
            OutboxEvent.state.in_(("pending", "in_flight")),
        ).limit(1)
    )
    if inflight is not None:
        return False
    return await _enqueue_once(
        session,
        event_id=f"{prefix}recover:{int(boundary.timestamp())}",
        topic="schedule.outline",
        payload={
            "actor_id": actor_id, "plan_day": plan_day.isoformat(),
            "recovery_before": boundary.isoformat(),
        },
        now=now,
    )


async def _schedule_seam(
    session, *, actor_id: str, plan_day: date, now: datetime  # noqa: ANN001
) -> bool:
    """投递一次午夜接缝校验（零模型，一天一次，幂等键 = 目标日）。"""
    from ling.domains.agenda.timeline import load_day_plan

    row = await load_day_plan(session, actor_id=actor_id, plan_day=plan_day)
    if row is None:
        # 还没有这一天的计划：没有"现有段"可复核。等 late/catch-up 建了行，
        # 下一轮扫描（60 秒后）自然会补上这一遍。
        return False
    window_start = _aware_moment(row.window_start_at)
    if window_start is not None and now < window_start:
        return False  # 窗口还没开始，接缝无从谈起
    return await _enqueue_once(
        session,
        event_id=f"seam:{actor_id}:{plan_day.isoformat()}",
        topic="schedule.seam",
        payload={
            "actor_id": actor_id,
            "plan_day": plan_day.isoformat(),
            "scanned_at": now.isoformat(),
        },
        now=now,
    )


async def _schedule_refine(
    session, *, actor_id: str, now: datetime, timezone: str | None = None
) -> str | None:
    """投递一次近窗细化（幂等键 = ``refine:{plan_id}:{revision}:{window_start}``）。

    父段开始后窗口起点会随分钟变化。入队前只读检查额度，避免生成已知
    无法执行的新任务。执行时仍由 refine_work 核对目标、预算和租约。
    """
    from ling.domains.agenda.timeline import can_enqueue_refinement, load_refine_target

    target = await load_refine_target(
        session, actor_id=actor_id, now=now, timezone=timezone
    )
    if target is None or not await can_enqueue_refinement(
        session, actor_id=actor_id, plan_day=target.plan_day, now=now
    ):
        return None
    key = target.idempotency_key
    enqueued = await _enqueue_once(
        session,
        event_id=key,
        topic="schedule.refine",
        payload={
            "actor_id": actor_id,
            "plan_day": target.plan_day.isoformat(),
            "parent_id": target.parent.segment_id,
            "window_start": target.window_start.isoformat(),
            "idempotency_key": key,
            "scanned_at": now.isoformat(),
        },
        now=now,
    )
    if not enqueued:
        return None
    return f"schedule.refine:{target.parent.segment_id}"


async def _schedule_dream(
    session, *, actor_id: str, window, now: datetime  # noqa: ANN001
) -> bool:
    """梦窗口内投递一次生成（一晚一条，幂等键 = sleep_date）。

    只投"还在窗口里"的：`generate_from`（醒前 60 分钟）到 `late_after`
    （醒后 30 分钟）。窗口**结束后**还会补一条 `missed` 的投递，限
    `DREAM_MISSED_MARK_HOURS` 之内——那是为了把"昨晚没生成"记成事实
    （`status=missed`），不是重试模型；`DreamService.generate` 在这个分支
    里 0 次调用就直接落行。
    """
    from ling.infra.models import DreamReportRow

    existing = (
        await session.execute(
            select(DreamReportRow.id)
            .where(
                DreamReportRow.actor_id == actor_id,
                DreamReportRow.sleep_date == window.sleep_date,
            )
            .limit(1)
        )
    ).first()
    if existing is not None:
        return False  # 这一晚已有记录（含 failed/missed/no_dream）——一晚一份
    in_window = window.generate_from <= now <= window.late_after
    missed_mark = (
        window.late_after
        < now
        <= window.late_after + timedelta(hours=DREAM_MISSED_MARK_HOURS)
    )
    if not (in_window or missed_mark):
        return False
    return await _enqueue_once(
        session,
        event_id=f"dream:{actor_id}:{window.sleep_date.isoformat()}",
        topic="dream.generate",
        payload={
            "actor_id": actor_id,
            "sleep_date": window.sleep_date.isoformat(),
            "bed_at": window.bed_at.isoformat(),
            "wake_at": window.wake_at.isoformat(),
            "generate_from": window.generate_from.isoformat(),
            "due_at": window.due_at.isoformat(),
            "late_after": window.late_after.isoformat(),
            "scanned_at": now.isoformat(),
            # 只让"为什么投了这一条"可解释；handler 会按自己的 now 重算窗口。
            "phase": "window" if in_window else "missed_mark",
        },
        now=now,
    )


async def _schedule_consolidation(
    session, *, actor_id: str, subject_id: str, window, now: datetime  # noqa: ANN001
) -> bool:
    """预计入睡后 30 分钟投一次睡眠期记忆整理（一晚一条，幂等键 = sleep_date）。

    ## 为什么是"预计入睡后 30 分钟"

    `life.schedule` 算出的 `night_window` 是**预计**睡眠窗口，不是"她真的
    睡着了"（设计 §3 第 13 条）。留 30 分钟是给"睡前那几句话"落库——她
    可能在 bed_at 前刚说完什么，太早整理会漏掉；太晚则拖到早上，跟醒来
    后的第一轮抢写。

    ## 为什么不在窗口结束后才投

    整理要在**夜里**做（用户对"睡眠时压缩"的理解就是这样），而且它与
    跨夜结算（`sleep.settle`）是两件事：结算算的是饥饿/精力这类数值，
    整理动的是记忆行。分开投递，一个失败不影响另一个。
    """
    from ling.infra.models import MemoryConsolidationRow

    due = window.bed_at + timedelta(minutes=CONSOLIDATION_DELAY_MINUTES)
    if now < due:
        return False
    # 窗口早已过去很久（比如停机了一整天）：不再补投。补整理的收益很小，
    # 却会在恢复时对同一批记忆做一次"补课式"归档，用户看起来莫名其妙。
    if now > window.wake_at + timedelta(hours=CONSOLIDATION_CATCHUP_HOURS):
        return False
    existing = (
        await session.execute(
            select(MemoryConsolidationRow.id)
            .where(
                MemoryConsolidationRow.actor_id == actor_id,
                MemoryConsolidationRow.subject_id == subject_id,
                MemoryConsolidationRow.sleep_date == window.sleep_date,
            )
            .limit(1)
        )
    ).first()
    if existing is not None:
        return False  # 这一晚已经整理过（含 skipped/failed）——一晚一次
    return await _enqueue_once(
        session,
        event_id=f"memory_consolidate:{actor_id}:{window.sleep_date.isoformat()}",
        topic="memory.consolidate",
        payload={
            "actor_id": actor_id,
            "subject_id": subject_id,
            "sleep_date": window.sleep_date.isoformat(),
            "bed_at": window.bed_at.isoformat(),
            "scanned_at": now.isoformat(),
        },
        now=now,
    )


async def _schedule_settlement(
    session, *, actor_id: str, window, now: datetime  # noqa: ANN001
) -> bool:
    """醒后补做跨夜结算（与梦无关；唯一键保证只结算一次）。"""
    from ling.infra.models import SleepSettlementRow

    if now < window.wake_at:
        return False  # 还没醒：结算没有意义，也不该提前打折
    existing = (
        await session.execute(
            select(SleepSettlementRow.sleep_date)
            .where(
                SleepSettlementRow.actor_id == actor_id,
                SleepSettlementRow.sleep_date == window.sleep_date,
            )
            .limit(1)
        )
    ).first()
    if existing is not None:
        return False
    return await _enqueue_once(
        session,
        event_id=f"sleep_settle:{actor_id}:{window.sleep_date.isoformat()}",
        topic="sleep.settle",
        payload={
            "actor_id": actor_id,
            "sleep_date": window.sleep_date.isoformat(),
            "wake_at": window.wake_at.isoformat(),
            "scanned_at": now.isoformat(),
        },
        now=now,
    )


@handler("life.schedule")
async def handle_life_schedule(payload: dict) -> None:
    """生活调度扫描：**只查 DB 到期边界，一次模型调用都没有**。

    每 60 秒跑一次，做五件事，全部是"到期才投递"：

    1. **过期 lease**：把租约过期的 in-flight outbox 事件放回 pending
       ——worker 被杀/重启后没确认的事件靠这一步补投；
    2. **大纲**：用 `outline_due_decision` 定"最近一个该有/该补的目标日 D 与
       相位"（21:00 后是明天/due；凌晨是今天/catchup；醒后是今天/late），
       加上"过期模型租约"指向的目标日，按幂等键投 `schedule.outline`；
    3. **午夜接缝**：本地今天已有计划行 → 投一次 `schedule.seam`（零模型）；
    4. **梦 / 跨夜结算**：对本地 `今天−1 / 今天 / 今天+1` 三晚调
       `night_window`，在梦窗口内且这一晚无 `dream_reports` 行 → 投
       `dream.generate`；`now >= wake_at` 且无 `sleep_settlements` 行 →
       投 `sleep.settle`（结算自身幂等）；
    5. **近窗细化**：距"最早未细化段"开始 ≤ 60 分钟、且未来 3 小时里确有粗段
       → 按 `refine:{plan_id}:{revision}:{window_start}` 投一次
       `schedule.refine`（零模型；规则见 `timeline.load_refine_target`）。

    **`late` 相位不凭空造行**：目标日从来没有跑过作业（库里没有 `day_plans`
    行）时，late 只说明"系统当时不在"，不能拿它伪造一份"从中午开始的一天"。
    真正需要 late 兜底的是"夜里跑过、但停在 pending/degraded"的那些行。

    幂等：事件 id 就是幂等键，先查后插 + 主键唯一约束；重复扫描只会看到
    已经存在的事件，不会重复投递。
    """
    from ling.domains.agenda.service import AgendaService
    from ling.domains.agenda.timeline import (
        outline_due_decision,
        outline_recovery_boundary,
        plan_day_for,
        resolve_plan_timezone,
    )
    from ling.domains.dream.service import night_window
    from ling.infra.models import ActorRoutineRow
    from ling.settings.user_preferences import owner_subject_id

    actor_id = str(payload.get("actor_id") or get_settings().actor_id)
    now = utcnow()
    enqueued: list[str] = []
    reclaimed = 0
    async with session_scope() as session:
        timezone, timezone_source = await resolve_plan_timezone(session)
        # 作息走 agenda 的公开读取入口；**不**用它表里的 timezone 算日界，
        # 那个字段只用于冲突检测（设计 §2）。
        routine = await AgendaService(session, actor_id=actor_id).routine()
        routine_row = await session.get(ActorRoutineRow, actor_id)
        routine_revision = int(getattr(routine_row, "revision", 0) or 0)
        wake_minute = _wake_minute_or_none(routine)
        local_day = plan_day_for(now, timezone)

        # ① 过期租约：崩溃/重启后没确认的事件重新排队。
        reclaimed = await _reclaim_expired_outbox_leases(session, now=now)

        # ② 大纲：最近一个该有/该补的目标日（+ 过期模型租约指向的目标日）。
        candidates: dict[date, str] = {}
        target, phase = outline_due_decision(
            now, timezone=timezone, wake_minute=wake_minute
        )
        candidates[target] = phase
        for stale_day in await _stale_outline_call_days(
            session, actor_id=actor_id, now=now
        ):
            # 超过明天的旧目标日不追补（设计 §3「catch-up」）；昨天以前的
            # 窗口已经结束，补出来的只是给过去编时间轴。
            if stale_day not in (local_day, local_day + timedelta(days=1)):
                continue
            _day, stale_phase = outline_due_decision(
                now,
                timezone=timezone,
                wake_minute=wake_minute,
                plan_day=stale_day,
            )
            candidates.setdefault(stale_day, stale_phase)
        boundary = outline_recovery_boundary(
            now, plan_day=local_day, timezone=timezone,
            wake_minute=routine.wake_minute, rest_minute=routine.rest_minute,
        )
        if boundary is not None:
            if await _schedule_outline_recovery(
                session, actor_id=actor_id, plan_day=local_day, boundary=boundary, now=now,
            ):
                enqueued.append(f"schedule.outline:{local_day.isoformat()}:recovery")
            candidates.pop(local_day, None)
        for plan_day, candidate_phase in candidates.items():
            if await _schedule_outline(
                session,
                actor_id=actor_id,
                plan_day=plan_day,
                phase=candidate_phase,
                now=now,
                timezone=timezone,
                timezone_source=timezone_source,
                routine_revision=routine_revision,
            ):
                enqueued.append(f"schedule.outline:{plan_day.isoformat()}:{candidate_phase}")

        # ③ 午夜接缝（当前本地日）。
        if await _schedule_seam(
            session, actor_id=actor_id, plan_day=local_day, now=now
        ):
            enqueued.append(f"schedule.seam:{local_day.isoformat()}")

        # ④ 梦与跨夜结算：三晚。`sleep_date` 是"醒来所在的本地日"，跨午夜
        # 作息下 bed 在前一天，但仍是同一晚（night_window 负责换算）。
        for offset in (-1, 0, 1):
            sleep_date = local_day + timedelta(days=offset)
            window = await night_window(
                session, actor_id=actor_id, sleep_date=sleep_date, timezone=timezone
            )
            if window is None:
                continue  # 没有有效睡眠窗：不排梦、不结算
            if await _schedule_dream(
                session, actor_id=actor_id, window=window, now=now
            ):
                enqueued.append(f"dream.generate:{sleep_date.isoformat()}")
            if await _schedule_settlement(
                session, actor_id=actor_id, window=window, now=now
            ):
                enqueued.append(f"sleep.settle:{sleep_date.isoformat()}")
            # 记忆是**按主体**存的，整理也必须按主体做。主人还没确定时
            # （全新安装、还没登录过）没有主体可整理——那就跳过，不编一个。
            owner = await owner_subject_id(session)
            if owner and await _schedule_consolidation(
                session,
                actor_id=actor_id,
                subject_id=owner,
                window=window,
                now=now,
            ):
                enqueued.append(f"memory.consolidate:{sleep_date.isoformat()}")

        # ⑤ 近窗细化（阶段 2）：距最早未细化段开始 ≤ 60 分钟、且未来 3 小时里
        # 确有粗段才投一次；幂等键含版本与窗口起点，重复扫描不会重复投。
        refine_job = await _schedule_refine(
            session, actor_id=actor_id, now=now, timezone=timezone
        )
        if refine_job:
            enqueued.append(refine_job)

    if reclaimed:
        logger.info("回收过期 outbox 租约 %d 条", reclaimed)
    if enqueued:
        logger.info("生活调度投递 %d 条: %s", len(enqueued), ", ".join(enqueued))


def _schedule_now() -> datetime:
    """大纲作业的"现在"。

    单独一个函数只为一件事：**测试要能把时钟钉住**。相位（due/catchup/late）
    由"现在"与计划日窗口的相对位置决定，直接调 `utcnow()` 的话，
    "手动生成今天"这类用例在一天里的不同时刻会落进不同相位（夜里跑是
    ``late``，零模型），测试就成了"看运气"。生产里它就是 `utcnow()`。
    """
    return utcnow()


def _parse_payload_date(payload: dict, key: str) -> date | None:
    """从载荷里取 ISO 日期；缺失/非法一律返回 None（调用方记日志并返回）。"""
    raw = str(payload.get(key) or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


@handler("schedule.outline")
async def handle_schedule_outline(payload: dict) -> None:
    """跑一次大纲作业：**模型调用在这里，而不在 outbox 的认领事务里**。

    相位只是"上限"：`outline_work` 会按**真实 now** 再判一次，取更保守的
    那个。所以这条事件即使被延迟执行（重启补投、退避重试），也不会拿一个
    过期的 `due` 去调模型——到了醒点就自动降成零模型的 `late`。
    """
    from ling.audit import behavior_event
    from ling.domains.agenda.outline_jobs import FORCE_KEY
    from ling.domains.agenda.timeline import PHASE_CATCHUP, PHASE_DUE, PHASE_LATE, outline_work
    from ling.kernel.scheduled_contact import planning_reader

    settings = get_settings()
    actor_id = str(payload.get("actor_id") or settings.actor_id)
    plan_day = _parse_payload_date(payload, "plan_day")
    if plan_day is None:
        logger.warning("schedule.outline 缺少可解析的 plan_day，跳过: %s", payload)
        return
    phase = str(payload.get("phase") or PHASE_DUE)
    if phase not in (PHASE_DUE, PHASE_CATCHUP, PHASE_LATE):
        logger.warning("schedule.outline 收到未知相位 %r，按 due 处理", phase)
        phase = PHASE_DUE
    now = _schedule_now()
    recovery_before = None
    if "recovery_before" in payload:
        raw = payload["recovery_before"]
        try:
            recovery_before = datetime.fromisoformat(str(raw))
        except ValueError:
            logger.warning("schedule.outline 补排缺少有效的时段边界，跳过")
            return
        if recovery_before.tzinfo is None:
            return
    async with session_scope() as session:
        outcome = await outline_work(
            session,
            plan_day,
            phase,
            actor_id=actor_id,
            # 路由没就绪也要走：`ensure_day_plan` 会写规则锚点 + degraded，
            # 不是"什么都不做"（否则这一天永远没有睡眠/承诺锚点）。
            router=_MEMORY_ROUTER,
            config_reader=_config_reader(session),
            now=now,
            lease_owner=f"{WORKER_ID}/{plan_day.isoformat()}",
            # 手动"重新生成"带着 force：它只放宽"已生成就短路"这一条，
            # 预算 / lease / 段的替代规则一并照旧。
            force=bool(payload.get(FORCE_KEY)),
            manual=payload.get("manual") is True,
            recovery_before=recovery_before,
            planning_reader=planning_reader(session, actor_id, settings),
        )
    if outcome.phase == "recovery" and outcome.state == "unchanged":
        diag.record("activity", "schedule_outline", "skipped", stage="reconcile",
                    code="unchanged", owner_only=True)
        return
    plan_result = {"ready": "succeeded", "degraded": "degraded", "failed": "failed",
                   "pending": "waiting", "unchanged": "skipped"}.get(outcome.state, "unknown")
    diag.record("activity", "schedule_outline", plan_result, stage="plan", owner_only=True,
                count=outcome.calls, revision=outcome.revision, called=bool(outcome.calls))
    logger.info(
        "大纲作业完成 day=%s phase=%s state=%s revision=%s segments=%s calls=%s reason=%s",
        plan_day,
        outcome.phase or phase,
        outcome.state,
        outcome.revision,
        outcome.segments,
        outcome.calls,
        outcome.reason_code or "",
    )
    behavior_event(
        "schedule_outline_committed" if outcome.state == "ready" else "schedule_outline_degraded",
        (
            f"系统为 {plan_day.isoformat()} 生成 {outcome.segments} 个意向块"
            f"（{'模型计划' if outcome.source == 'model' else '规则锚点'}）"
        ),
        outcome="ok" if outcome.state == "ready" else "degraded",
        attributes={
            "actor_id": actor_id,
            "target_plan_day": plan_day.isoformat(),
            "phase": outcome.phase or phase,
            "state": outcome.state,
            "revision": outcome.revision,
            "segments": outcome.segments,
            "source": outcome.source,
            "calls": outcome.calls,
            "reason_code": outcome.reason_code or "",
            "timezone": outcome.timezone,
            "timezone_source": outcome.timezone_source,
        },
    )


@handler("schedule.seam")
async def handle_schedule_seam(payload: dict) -> None:
    """午夜接缝校验：**零模型**，只做确定性修补，不重新生成。

    `seam_check` 结构上没有 router 参数（`calls` 恒为 0）。重复执行是安全的：
    没有变化就不写任何东西、不增 revision、不写重复原因码。
    """
    from ling.audit import behavior_event
    from ling.domains.agenda.timeline import seam_check

    settings = get_settings()
    actor_id = str(payload.get("actor_id") or settings.actor_id)
    plan_day = _parse_payload_date(payload, "plan_day")
    if plan_day is None:
        logger.warning("schedule.seam 缺少可解析的 plan_day，跳过: %s", payload)
        return
    async with session_scope() as session:
        report = await seam_check(session, plan_day, actor_id=actor_id, now=utcnow())
    logger.info(
        "接缝校验 day=%s state=%s revision=%s→%s superseded=%d frozen=%d",
        plan_day,
        report.state,
        report.revision_before,
        report.revision_after,
        len(report.superseded_segment_ids),
        len(report.frozen_segment_ids),
    )
    behavior_event(
        "schedule_seam_checked",
        (
            f"午夜接缝校验（{plan_day.isoformat()}）：{report.state}，"
            f"未调用模型"
        ),
        outcome="ok" if report.state in ("unchanged", "no_plan") else "changed",
        attributes={
            "actor_id": actor_id,
            "target_plan_day": plan_day.isoformat(),
            "state": report.state,
            "revision_before": report.revision_before,
            "revision_after": report.revision_after,
            "superseded": len(report.superseded_segment_ids),
            "frozen": len(report.frozen_segment_ids),
            "reason_codes": list(report.reason_codes),
            "calls": report.calls,
        },
    )


@handler("schedule.refine")
async def handle_schedule_refine(payload: dict) -> None:
    """跑一次近窗细化：**模型调用在这里**，不在 outbox 的认领事务里。

    `refine_work` 自己按"没有合格目标 → 这个窗口已经试过 → 滚动额度用完 →
    模型不可用 → 预算耗尽 → 模型超时/非法 → CAS 失败"的顺序判分支，
    绝大多数分支都是 0 次调用。失败一律**保留粗段**，不重试、不回填过去。
    """
    from ling.audit import behavior_event
    from ling.domains.agenda.timeline import refine_work
    from ling.kernel.scheduled_contact import planning_reader

    settings = get_settings()
    actor_id = str(payload.get("actor_id") or settings.actor_id)
    plan_day = _parse_payload_date(payload, "plan_day")
    expect_key = str(payload.get("idempotency_key") or "") or None
    now = utcnow()
    async with session_scope() as session:
        outcome = await refine_work(
            session,
            actor_id=actor_id,
            now=now,
            plan_day=plan_day,
            router=_MEMORY_ROUTER,
            config_reader=_config_reader(session),
            lease_owner=f"{WORKER_ID}/refine",
            expect_key=expect_key,
            planning_reader=planning_reader(session, actor_id, settings),
        )
    logger.info(
        "细化作业 day=%s parent=%s state=%s revision=%s→%s children=%s calls=%s reason=%s",
        outcome.plan_day or plan_day,
        outcome.parent_id or "",
        outcome.state,
        outcome.revision_before,
        outcome.revision_after,
        outcome.children,
        outcome.calls,
        outcome.reason_code or "",
    )
    # 目标日是"本次实际细化的那天"，取不到才退回请求里带的那天。
    # 提成一个变量只是为了让下面能先判空再取值：写成
    # `(outcome.plan_day or plan_day).isoformat()` 时类型仍是 `date | None`。
    target_plan_day = outcome.plan_day or plan_day
    behavior_event(
        "schedule_refined" if outcome.state == "refined" else "schedule_refine_skipped",
        (
            f"把 {outcome.plan_day.isoformat() if outcome.plan_day else '今天'} 的"
            f"{outcome.parent_id or '一段安排'}细化成 {outcome.children} 个更小的子段"
            if outcome.state == "refined"
            else "近窗细化没有改动（保留粗块，不调用或未采用模型输出）"
        ),
        outcome="ok" if outcome.state in ("refined", "unchanged", "no_target") else "skip",
        attributes={
            "actor_id": actor_id,
            "target_plan_day": target_plan_day.isoformat() if target_plan_day else "",
            "state": outcome.state,
            "parent_id": outcome.parent_id or "",
            "window_start": outcome.window_start.isoformat()
            if outcome.window_start
            else "",
            "window_end": outcome.window_end.isoformat() if outcome.window_end else "",
            "revision_before": outcome.revision_before,
            "revision_after": outcome.revision_after,
            "children": outcome.children,
            "calls": outcome.calls,
            "reason_code": outcome.reason_code or "",
        },
    )


# ---------------------------------------------------------------- 重排回话
#
# 缺口：`schedule.replan` 拒绝/推迟一次临时提议时，原来只往
# `schedule_change_requests` 与行为日志里记一笔，**用户收不到任何回话**——
# 提议像掉进了黑洞（设计文档把这条列为"最大的产品级缺口"）。下面补的就是
# "她回一句"。
#
# 三条硬规则：
# 1. **先说在本地**：话先落成会话里她的一条消息（Web 端立刻能看到），再谈
#    发到哪个平台；连落库都失败就什么都不声称。
# 2. **没有回执不声称已发送**：只有 `DeliveryOutcome.delivered` 才记 `sent`；
#    结果未知记 `uncertain` 并**不重发**；明确没发出去记 `failed`。
# 3. **回话失败不影响主线**：走到这里时计划已经改完、或已经决定不改了。这一整
#    段自己吞掉异常，绝不往外抛——一句发不出去的"今天先不折腾"不该让整条
#    `schedule.replan` 事件重试到 dead。
REPLAN_NOTICE_SCOPE = "replan_notice"
REPLAN_NOTICE_OPERATION_PREFIX = "replan_notice:"


def _record_replan_notice(
    *,
    actor_id: str,
    turn_id: str,
    reason_code: str,
    delivery: str,
    stage: str,
    window_id: str = "",
    message_id: str = "",
    operation_id: str = "",
    text: str = "",
) -> None:
    """记一条 ``replan_notice`` 行为事件：她有没有回话、回话到了哪。

    ``delivery`` 是**送达结论**，四种取值与投递状态机同名：

    - ``sent``：拿到送达回执；
    - ``uncertain``：可能到了，等对账，**不重发**；
    - ``failed``：明确没发出去；
    - ``web_only``：只落库——没有可主动推送的渠道（例如只有 Web）。

    ``stage`` 说明停在哪一步：``persist``（话都没落下来）/ ``deliver``
    （落库了，但没送到平台）/ ``done``（该做的都做完了）。分开写是因为
    "她根本没说话"和"她说了但没送到平台"对用户是两件事，事后不该长得一样。
    """
    from ling.audit import behavior_event

    behavior_event(
        "replan_notice",
        # 说明是人话：她说了什么、有没有送出去。
        f"提议没有改动安排，她{'说了一句「' + text + '」' if text else '没回成话'}"
        f"（{delivery}）",
        outcome="ok" if delivery in {"sent", "web_only"} else "skip",
        attributes={
            "actor_id": actor_id,
            "turn_id": turn_id,
            "reason_code": reason_code,
            "delivery": delivery,
            "stage": stage,
            "window_id": window_id,
            "message_id": message_id,
            "operation_id": operation_id,
        },
    )


async def _replan_notice_target(
    session: object, *, window_id: str, connector: object
) -> tuple[str, str, bool] | None:
    """回话该发到哪：`Window.id` → ``(window_ref, subject_id, is_group)``。

    两跳是必须的：``payload["window_id"]`` 是本地会话主键，连接器要的是平台
    窗口标识（``Window.title``，如 ``onebot-x:private:9001``）。把 id 当 ref
    传下去，就是"把 ``win_xxx`` 当成 QQ 号发出去"。

    只发**这条提议所在的那个窗口**（提议从群里来就回群里）。另有两条硬约束：

    - 窗口必须属于同一渠道（``Window.channel == connector_id``）：别的渠道
      解析不出这个 ref；
    - ``title`` 必须真是平台标识（``split_window_ref`` 认得）：Web 窗口的
      title 是用户随手起的名字，长得像 ref 也不能拿来当收件人。

    任何一条不满足都返回 ``None``：调用方**只落库**，不声称发送。
    """
    from ling.domains.conversation.service import split_window_ref
    from ling.infra.models import Window

    channel = str(getattr(connector, "connector_id", "") or "")
    row = (
        (
            await session.execute(  # type: ignore[attr-defined]
                select(Window).where(
                    Window.id == window_id, Window.archived.is_(False)
                )
            )
        )
        .scalars()
        .first()
    )
    if row is None or not row.platform_reference:
        return None
    if channel and str(row.channel or "") != channel:
        return None
    parsed = split_window_ref(row.platform_reference)
    if parsed is None:
        return None
    _instance, kind, _target = parsed
    return row.platform_reference, str(row.subject_id or ""), kind == "group"


async def _send_replan_notice(
    *,
    actor_id: str,
    persona_id: str,
    turn_id: str,
    window_id: str | None,
    text: str,
    reason_code: str,
) -> None:
    """把她那句"这次没改"送出去：先落库，再（有渠道时）真实投递。

    **本函数从不抛异常**：调用点在计划已经改完（或已经决定不改）之后，
    回话是附加品，不是主线。

    ## 幂等：同一 ``turn_id`` 最多一条回话，三层保证

    1. **决定层**（主闸）：`notice_for` 对 ``duplicate`` 返回 ``None``——同一轮
       被重复消费时连文案都不会产生（和"同一轮只改一次计划"是同一把锁）；
    2. **回话层**：落库前先 ``claim_event(scope="replan_notice", key=turn_id)``
       认领这一轮。重复/并发消费直接短路：即使决定记录被清理掉再跑一次，
       也不会多出第二条消息；
    3. **投递层**：``deliver(plan_id="replan_notice:<turn_id>", part_ordinal=0)``
       走段级幂等——已送达的段**跳过**，``uncertain`` **不重发**（等对账）。
       ``OutboundMessage.operation_id`` 只是这条回话的逻辑身份：``deliver``
       会把它换成它新建的本地 ``operations.id``，平台看不到它。

    ## 顺序

    落库（一个事务）→ 投递（另一个事务）。**必须先落库并且先提交**：投递
    抛异常时，Web 端那句话不能跟着回滚——"她说了但没送到平台"是可解释的，
    "她什么都没说"不是。
    """
    from ling.capabilities.delivery import DeliveryService
    from ling.contracts.v1 import OperationState, Origin
    from ling.domains.conversation.service import ConversationService
    from ling.ports.channel import ChannelError, ChannelErrorKind, OutboundMessage

    if not window_id:
        # 定位不到会话就只有事件可记：不能猜一个窗口把这句塞进去。
        logger.warning("重排回话拿不到 window_id，只记事件 turn=%s", turn_id)
        _record_replan_notice(
            actor_id=actor_id,
            turn_id=turn_id,
            reason_code=reason_code,
            delivery="failed",
            stage="persist",
            text=text,
        )
        return

    # ① 落库：Web 端立刻能看到。同时认领这一轮，重复消费在这里短路。
    message_id = ""
    try:
        async with session_scope() as session:
            conversation = ConversationService(
                session, actor_id=actor_id, persona_id=persona_id
            )
            claimed = await conversation.claim_event(
                scope=REPLAN_NOTICE_SCOPE, key=turn_id
            )
            if claimed is not None:
                logger.info("重排回话这一轮已经回过，跳过 turn=%s", turn_id)
                return
            view = await conversation.add_message(
                window_id,
                role="actor",
                text=text,
                # 用最贴近的**既有**取值：这是她说的一句话（不是用户陈述、
                # 不是外部观测），与 proactive 主动消息落库时同一种来源，
                # 见 `domains/proactive/dispatch.py::_append_web_message`。
                # `Origin` 里没有"系统固定文案"这一档，不为这一句新增枚举值。
                origin=Origin.simulated,
            )
            message_id = view.message_id
    except Exception:  # noqa: BLE001 - 回话失败绝不影响主线
        logger.warning("重排回话落库失败 turn=%s", turn_id, exc_info=True)
        _record_replan_notice(
            actor_id=actor_id,
            turn_id=turn_id,
            reason_code=reason_code,
            delivery="failed",
            stage="persist",
            window_id=window_id,
            text=text,
        )
        return

    try:
        from ling.infra.models import Window

        async with session_scope() as session:
            window = await session.get(Window, window_id)
        connector = await _connector_for_window(window) if window is not None else None
    except Exception:  # noqa: BLE001 - 无法定位渠道时保留本地消息
        logger.warning("重排回话：渠道解析失败 turn=%s", turn_id, exc_info=True)
        connector = None

    if connector is None:
        logger.info("重排回话只落库（没有可主动推送的渠道）turn=%s", turn_id)
        _record_replan_notice(
            actor_id=actor_id,
            turn_id=turn_id,
            reason_code=reason_code,
            delivery="web_only",
            stage="done",
            window_id=window_id,
            message_id=message_id,
            text=text,
        )
        return

    operation_id = ""
    delivery = "failed"
    try:
        async with session_scope() as session:
            target = await _replan_notice_target(
                session, window_id=window_id, connector=connector
            )
            if target is None:
                # 有连接器但**定位不到平台窗口**（例如 Web 会话）：同样只落库。
                logger.info(
                    "重排回话没有可投递的会话定位（window_id 不是平台窗口）turn=%s",
                    turn_id,
                )
                _record_replan_notice(
                    actor_id=actor_id,
                    turn_id=turn_id,
                    reason_code=reason_code,
                    delivery="web_only",
                    stage="done",
                    window_id=window_id,
                    message_id=message_id,
                    text=text,
                )
                return
            window_ref, subject_id, is_group = target
            outcome = await DeliveryService(session).deliver(
                connector=connector,
                message=OutboundMessage(
                    operation_id=f"{REPLAN_NOTICE_OPERATION_PREFIX}{turn_id}",
                    window_ref=window_ref,
                    text=text,
                    is_group=is_group,
                ),
                actor_id=actor_id,
                subject_id=subject_id,
                require_proactive=True,
                payload_extra={"turn_id": turn_id, "source": "schedule.replan", "message_id": message_id},
                plan_id=f"{REPLAN_NOTICE_OPERATION_PREFIX}{turn_id}",
                part_ordinal=0,
            )
        operation_id = outcome.operation_id
        if outcome.delivered:
            delivery = "sent"
        elif outcome.state is OperationState.uncertain:
            # 不确定 ≠ 失败：可能已经到了，等对账，**不重发**。
            delivery = "uncertain"
        else:
            delivery = "failed"
    except ChannelError as exc:
        delivery = "uncertain" if exc.kind is ChannelErrorKind.uncertain else "failed"
        logger.warning(
            "重排回话投递异常 turn=%s kind=%s delivery=%s", turn_id, exc.kind, delivery
        )
    except Exception:  # noqa: BLE001 - 回话失败绝不影响主线
        logger.warning("重排回话投递异常 turn=%s", turn_id, exc_info=True)
        delivery = "failed"

    _record_replan_notice(
        actor_id=actor_id,
        turn_id=turn_id,
        reason_code=reason_code,
        delivery=delivery,
        stage="done" if delivery == "sent" else "deliver",
        window_id=window_id,
        message_id=message_id,
        operation_id=operation_id,
        text=text,
    )



@handler("schedule.observation-replan")
async def handle_schedule_observation_replan(payload: dict) -> None:
    """Source change notifications and the boundary scan share one durable claim."""
    from ling.domains.agenda.state_replan import replan_on_observation_change

    settings = get_settings()
    if not settings.agenda_observation_enabled or _MEMORY_ROUTER is None:
        return
    # This isolated session owns only the short checkpoint claim and the local revision.
    # No external message or attendance is produced by a state-change revision.
    async with session_scope() as session:
        state = await replan_on_observation_change(
            session, actor_id=settings.actor_id, now=utcnow(), router=_MEMORY_ROUTER,
            config_reader=_config_reader(session), lease_owner=f"{WORKER_ID}/observation",
        )
    if state in {"revised", "invalid", "source_unavailable", "model_error", "input_budget"}:
        logger.info("schedule.observation_replan state=%s", state)


@handler("schedule.replan")
async def handle_schedule_replan(payload: dict) -> None:
    """聊天里的临时提议 → 硬门 → 意愿模型 → 局部修订（设计 §4）。

    这条事件由**会话层**在用户消息落库时投递（
    `domains/conversation/service.add_message` 的接入点），幂等键是
    ``replan:<turn_id>``。它和 ``schedule.outline`` / ``schedule.refine``
    一样把模型调用放在 handler 里、不放在 outbox 的认领事务里。

    Payload 里**没有**聊天正文（只带 ``turn_id`` / ``window_id``）：
    用户的话按 ``turn_id`` 从 ``messages`` 回读，outbox 里少存一份原文就少一处
    泄漏面。缺 payload 就跳过并记日志——绝不猜。

    分支（全部由 `replan_work` 决定，这里只负责取参数与记账）：
    没有候选提议 → 什么都不做；已决定过 → 返回原决定；硬门不过/预算满/
    模型不可用/输出非法/越界/CAS 失败 → ``defer``/``decline`` 并**已经落库**；
    接受 → 局部修订提交 ``revision+1``（旧段 superseded，不物理删）。

    最后一件事是**回一句话**（见 `_send_replan_notice`）：只有真的提过建议、
    而且**没改成**（``declined``/``deferred``）才回。这一步失败只记日志与
    行为事件，绝不让本作业失败——它走到这里时计划已经定下来了。
    """
    from ling.audit import behavior_event
    from ling.domains.agenda.replan import notice_for, replan_work, turn_user_text

    settings = get_settings()
    actor_id = str(payload.get("actor_id") or settings.actor_id)
    turn_id = str(payload.get("turn_id") or "").strip()
    if not turn_id:
        logger.warning("schedule.replan 缺少 turn_id，跳过: %s", payload)
        return
    window_id = str(payload.get("window_id") or "").strip() or None
    now = utcnow()
    async with session_scope() as session:
        user_text = await turn_user_text(session, turn_id=turn_id)
        outcome = await replan_work(
            session,
            actor_id=actor_id,
            turn_id=turn_id,
            user_text=user_text,
            window_id=window_id,
            now=now,
            router=_MEMORY_ROUTER,
            config_reader=_config_reader(session),
            lease_owner=f"{WORKER_ID}/replan",
        )
    if outcome.state == "no_proposal":
        # 绝大多数消息走这里：没有提议，**不写任何行**（连审计事件都不发，
        # 否则每一句闲聊都会在行为日志里刷一行"没有动计划"）。
        logger.debug("schedule.replan.no_proposal turn=%s", turn_id)
        return
    logger.info(
        "重排作业 turn=%s state=%s decision=%s reason=%s plan_day=%s "
        "revision=%s→%s superseded=%s created=%s calls=%s",
        turn_id,
        outcome.state,
        outcome.decision or "",
        outcome.reason_code or "",
        outcome.plan_day.isoformat() if outcome.plan_day else "",
        outcome.revision_before,
        outcome.revision_after,
        outcome.superseded,
        outcome.created,
        outcome.calls,
    )
    behavior_event(
        "schedule_replanned"
        if outcome.state == "accepted"
        else "schedule_replan_declined"
        if outcome.state == "declined"
        else "schedule_replan_deferred",
        # 说明里只说"改没改"，不复述用户的话。
        (
            f"把接下来一段时间改成了新安排（{outcome.created} 段，"
            f"版本 {outcome.revision_before}→{outcome.revision_after}）"
            if outcome.state == "accepted"
            else "这次提议没有改动时间轴"
        ),
        outcome="ok" if outcome.state == "accepted" else "skip",
        attributes={
            "actor_id": actor_id,
            "turn_id": turn_id,
            "state": outcome.state,
            "decision": outcome.decision or "",
            "reason_code": outcome.reason_code or "",
            "target_plan_day": (
                outcome.plan_day.isoformat() if outcome.plan_day else ""
            ),
            "plan_id": outcome.plan_id or "",
            "revision_before": outcome.revision_before,
            "revision_after": outcome.revision_after,
            "superseded": outcome.superseded,
            "created": outcome.created,
            "calls": outcome.calls,
            # 给用户的那句话（"暂未改动"就在里面）：调用方可以直接说给用户听。
            "notice": outcome.notice,
        },
    )

    # 回一句话：真的提过建议、而且**没改成**时，她要应一声。
    #
    # 只有 `declined` / `deferred` 才有回话：闲聊（`no_proposal`）一个字都不
    # 多说、`accepted` 的回复本来就在谈这件事、`duplicate` 是同一轮的重复消费。
    # 文案是代码固定的（`notice_for`），**不为回一句话调模型**。
    #
    # 幂等键是 `turn_id`：同一轮最多一条回话，重复消费不会刷第二遍。
    #
    # 这里再包一层 try：`_send_replan_notice` 自己已经逐段吞异常了，这层是
    # "将来有人往里加一行没护栏的代码"时的兜底——回话**永远**不许让本作业
    # 失败，它走到这里时计划已经定下来了。
    try:
        notice_text = notice_for(outcome)
        if notice_text:
            await _send_replan_notice(
                actor_id=actor_id,
                persona_id=str(settings.persona_id),
                turn_id=turn_id,
                window_id=window_id,
                text=notice_text,
                reason_code=str(outcome.reason_code or ""),
            )
    except Exception:  # noqa: BLE001 - 回话是附加品，绝不影响主线
        logger.warning("重排回话失败（不影响本次决定）turn=%s", turn_id, exc_info=True)


@handler("dream.generate")
async def handle_dream_generate(payload: dict) -> None:
    """生成某一晚的梦（一晚一份；模型调用在 outbox 事务外）。

    `DreamService.generate` 自己按"已有记录 → 没有睡眠窗 → 还没到睡前 →
    已过醒后 30 分钟 → 候选不足两源 → 模型不可用"的顺序判分支，绝大多数
    分支都是 0 次调用。所以重复投递只是多一次 DB 判断，不会多写一份梦。
    """
    from ling.audit import behavior_event
    from ling.domains.dream.service import STATUS_READY, DreamService

    settings = get_settings()
    actor_id = str(payload.get("actor_id") or settings.actor_id)
    sleep_date = _parse_payload_date(payload, "sleep_date")
    if sleep_date is None:
        logger.warning("dream.generate 缺少可解析的 sleep_date，跳过: %s", payload)
        return
    async with session_scope() as session:
        # 不传 persona_id = 用当前激活的人格（`domains/persona/current.py`）。
        # 传 `settings.persona_id` 会让"在设置里切了人格"之后，梦里的性格
        # 线索仍然取自旧人设。
        outcome = await DreamService(
            session, actor_id=actor_id
        ).generate(
            sleep_date,
            now=utcnow(),
            router=_MEMORY_ROUTER,
            config_reader=_config_reader(session),
        )
    logger.info(
        "梦作业完成 sleep_date=%s status=%s calls=%s reason=%s",
        sleep_date,
        outcome.status,
        outcome.calls,
        outcome.reason_code or "",
    )
    behavior_event(
        "dream_ready" if outcome.status == STATUS_READY else f"dream_{outcome.status}",
        (
            f"这一晚（{sleep_date.isoformat()}）记下一份梦（模拟叙事）"
            if outcome.status == STATUS_READY
            else f"这一晚（{sleep_date.isoformat()}）没有可记录的梦：{outcome.status}"
        ),
        outcome="ok" if outcome.status == STATUS_READY else "degraded",
        attributes={
            "actor_id": actor_id,
            "sleep_date": sleep_date.isoformat(),
            "status": outcome.status,
            "calls": outcome.calls,
            "reason_code": outcome.reason_code or "",
            "sources": outcome.sources,
        },
    )


@handler("memory.consolidate")
async def handle_memory_consolidate(payload: dict) -> None:
    """睡眠期记忆整理：一晚一次，**确定性、零模型**。

    用户原话：「睡眠的时候应该要对记忆进行压缩或者什么样的」。

    ## 为什么零模型

    整理会**归档**记忆并让摘要行取代它们参与召回。用模型写摘要，等于让
    模型编的一句话变成她记得的事——而记忆是这个项目里最不能编的东西。
    整理采用确定性规则。回顾保存可追溯的索引，由读取入口从仍有效的来源取摘录。

    ## 为什么"预计"而不是"真的睡着"

    调度点是 `life.schedule` 算出的 `night_window`（设计 §3 第 13 条），
    只是**预计**睡眠窗口。所以落库的 `reason` 写"预计入睡"，不宣称角色
    真的在睡梦中思考。
    """
    from ling.domains.memory.consolidate import consolidate_night

    settings = get_settings()
    actor_id = str(payload.get("actor_id") or settings.actor_id)
    subject_id = str(payload.get("subject_id") or "")
    sleep_date = _parse_payload_date(payload, "sleep_date")
    if not subject_id or sleep_date is None:
        diag.record("memory", "memory_consolidate", "skipped", stage="prepare",
                    code="invalid_task", owner_only=True)
        logger.warning("memory.consolidate 缺少必要字段，跳过")
        return
    try:
        review_bedtime = datetime.fromisoformat(str(payload.get("bed_at") or ""))
    except ValueError:
        review_bedtime = None
    diag.record("memory", "memory_consolidate", "started", stage="consolidate", owner_only=True)
    try:
        async with session_scope() as session:
            outcome = await consolidate_night(
                session,
                actor_id=actor_id,
                subject_id=subject_id,
                sleep_date=sleep_date,
                review_bedtime=review_bedtime,
            )
    except Exception:
        diag.record("memory", "memory_consolidate", "failed", stage="consolidate",
                    code="consolidation_failed", owner_only=True)
        raise
    state = {"ok": "succeeded", "skipped": "skipped", "failed": "failed"}.get(outcome.state, "unknown")
    diag.record("memory", "memory_consolidate", "skipped" if outcome.already_done else state,
                stage="consolidate", code="already_processed" if outcome.already_done else
                "consolidation_failed" if state == "failed" else "", owner_only=True)
    logger.info(
        "睡眠期记忆整理 sleep_date=%s state=%s 合并=%d 归档=%d already=%s",
        sleep_date.isoformat(),
        outcome.state,
        outcome.groups_merged,
        outcome.rows_archived,
        outcome.already_done,
    )
    # 星图是可丢弃的派生投影。和睡眠整理分开提交，图谱失败不会把本晚的
    # 记忆整理回滚，也不会让下一次重试重复归档。重建本身按主体幂等，
    # 所以每晚都会顺手清掉已经撤回/归档的来源节点。
    diag.record("memory", "graph_rebuild", "started", stage="project", owner_only=True)
    try:
        from ling.domains.memory.graph import build_memory_graph

        async with session_scope() as session:
            graph_result = await build_memory_graph(
                session,
                subject_id=subject_id,
            )
        diag.record("memory", "graph_rebuild", "succeeded", stage="project",
                    count=graph_result.events, owner_only=True)
        logger.info(
            "记忆星图重建 events=%d themes=%d sources=%d",
            graph_result.events,
            graph_result.themes,
            graph_result.sources,
        )
    except Exception as exc:  # noqa: BLE001 - 派生投影失败不影响主整理
        diag.record("memory", "graph_rebuild", "failed", stage="project",
                    code="graph_rebuild_failed", owner_only=True)
        logger.warning(
            "记忆星图重建失败 error=%s",
            type(exc).__name__,
        )


@handler("sleep.settle")
async def handle_sleep_settle(payload: dict) -> None:
    """跨夜结算（零模型，唯一键幂等）：与梦是否成功**无关**。

    迟到补做时，`AffectService.apply_sleep_settlement` 只碰 `updated_at`
    不晚于 `wake_at` 的行——醒来之后的新心情不会被回滚成睡前值。
    """
    from ling.audit import behavior_event
    from ling.domains.agenda.timeline import resolve_plan_timezone
    from ling.domains.dream.service import SleepSettlementService

    settings = get_settings()
    actor_id = str(payload.get("actor_id") or settings.actor_id)
    sleep_date = _parse_payload_date(payload, "sleep_date")
    if sleep_date is None:
        logger.warning("sleep.settle 缺少可解析的 sleep_date，跳过: %s", payload)
        return
    async with session_scope() as session:
        timezone, _source = await resolve_plan_timezone(session)
        outcome = await SleepSettlementService(session, actor_id=actor_id).settle(
            sleep_date, now=utcnow(), timezone=timezone
        )
    logger.info(
        "跨夜结算 sleep_date=%s state=%s components=%d reason=%s",
        sleep_date,
        outcome.state,
        outcome.components,
        outcome.reason_code or "",
    )
    behavior_event(
        "sleep_settled" if outcome.state == "settled" else "sleep_settle_skipped",
        (
            f"睡后心情结算完成（{sleep_date.isoformat()}）"
            if outcome.state == "settled"
            else f"睡后心情结算跳过（{sleep_date.isoformat()}）：{outcome.state}"
        ),
        attributes={
            "actor_id": actor_id,
            "sleep_date": sleep_date.isoformat(),
            "state": outcome.state,
            "components": outcome.components,
            "reason_code": outcome.reason_code or "",
        },
    )


# ---------------------------------------------------------------- outbox 事务边界
#
# ## 改之前是什么样
#
#     async with session_scope() as session:          # ← 一个事务包住整批
#         rows = select(...).with_for_update(skip_locked=True)
#         for row in rows:
#             await fn(row.payload)                    # ← 模型调用在这里
#             row.state = "done"
#
# 也就是说：一条 60 秒的大纲/梦模型调用期间，这批行的行锁一直没放。别的
# worker 用 `SKIP LOCKED` 也领不到它们（和 `pending` 队列里其它**无关**的
# 事件，只要落在同一个 limit 批次里也一样），还会把连接池里的连接一起占着。
#
# ## 现在是什么样
#
#     短事务认领并**提交**（state=in_flight + processed_by + available_at=租约到期）
#     → 事务外 `await fn(payload)`（模型调用在这里，没有任何行锁）
#     → 短事务确认（done / 退避重排 / dead）
#
# 至少一次的语义没变、也不能变：handler 必须先提交、后确认，所以"处理完了但
# 没确认"的情况一定存在。消费方按事件 id / 唯一键幂等，重复执行只是多跑一次，
# 不会多写一份数据。崩溃后没确认的 in-flight 事件由**租约到期**重新排队
# （进程正常退出时还会主动释放，见 `release_outbox_leases`）。
#
# `available_at` 在这里有**两种含义**，按 state 区分（表上没有 lease 列，
# 也不该为了这个改动加迁移）：
#   - state=pending   → "什么时候可以再试"（退避）
#   - state=in_flight → "租约什么时候到期"（认领者必须在到期前确认）

# 认领租约（秒）。必须**显著长于**单个 handler 的最坏执行时间：
# 大纲最多 2 次 60 秒模型调用（timeline.OUTLINE_MAX_CALLS × 超时），梦是 1 次
# 60 秒。租约不表达"慢"，只表达"进程可能已经死了"——超时由各服务自己的
# wait_for 负责，这里等太久只会让重启后的补投晚一点。
OUTBOX_LEASE_SECONDS = 600.0


@dataclass(frozen=True)
class OutboxClaim:
    """一条**已认领** outbox 事件的执行快照。

    认领事务已经提交，行锁已释放，ORM 行不能再当"还归我管"的东西用。
    这里只带走执行 handler 需要的字段；状态回写一律以主键重新读一遍为准。
    """

    event_id: str
    topic: str
    payload: dict
    attempts: int
    # 入队时该主体的遗忘代次。handler 写库前比对，不一致就作废。
    #
    # 为什么放在 claim 上而不是 payload 里：payload 会原样传给 handler，
    # 而 handler 是**按 topic 签名**的（`dict -> None`）。代次是调度层的
    # 元信息，不该混进业务参数；而且放 payload 里会被 `{"purged": True}`
    # 脱敏时一起抹掉——那正好抹掉了作废的依据。
    forget_generation: int = 0
    subject_id: str | None = None
    diag_trace: str | None = None
    diag_operation: str | None = None
    reclaimed: bool = False
    lease_until: datetime | None = None


async def _reclaim_expired_outbox_leases(session, *, now: datetime) -> int:  # noqa: ANN001
    """把租约过期的 in-flight 事件放回 pending（崩溃/重启后补投的唯一入口）。"""
    result = await session.execute(
        update(OutboxEvent)
        .where(
            OutboxEvent.state == "in_flight",
            OutboxEvent.available_at <= now,
        )
        .values(
            state="pending",
            available_at=now,
            # 清掉所有者：原认领者若还活着，它迟到的确认会因为"租约已不属于
            # 本实例"而被丢弃，不会把别人刚接手的事件偷偷改掉。
            processed_by=None,
            last_error="lease_expired",
        )
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def reclaim_expired_outbox_leases() -> int:
    """短事务：回收过期租约（`drain_outbox` 每轮开头调一次）。"""
    now = utcnow()
    async with session_scope() as session:
        return await _reclaim_expired_outbox_leases(session, now=now)


async def claim_next_outbox_event(
    *, exclude_topics: frozenset[str] = frozenset(), only_topic: str | None = None
) -> OutboxClaim | None:
    """短事务认领**一条**可跑的事件并立即提交。

    ## 为什么需要 topic 过滤

    裁决 §3.3 点名：现有周期与 outbox 循环都是**串行 await**，一条慢视频会
    堵住整个队列——这期间撤回、摘要、日程全都停摆。所以媒体作业必须由**专用
    worker** 跑，而普通 worker 要能把它**排除掉**（`exclude_topics`），否则
    它仍然会抓到那条事件、然后被它堵住。

    `only_topic` 是另一侧：媒体 worker 只认 `media.video.read`，绝不去抢普通
    事件——那样它就变成了"第二个普通 worker"，慢视频一样会占住它去干别的。

    为什么一次只认领一条，而不是一批：
    - 一批认领会把"还没开始跑"的行也标成 in_flight，等于用租约挡住别的
      worker——锁是没了，吞吐却没恢复，只是把等待从行锁换成了租约；
    - 一条一认领后，慢事件只拖住它自己，另一条可以立刻被另一个连接领走
      （`tests/integration/test_life_schedule_worker.py` 用两个真连接验这件事）。
    代价是每条事件多两个短事务，在这个量级上无关紧要。
    """
    now = utcnow()
    conditions = [OutboxEvent.state == "pending", OutboxEvent.available_at <= now]
    if only_topic in {None, "memory.extract"} and "memory.extract" not in exclude_topics:
        from sqlalchemy import String, cast, or_

        from ling.infra.models import Message

        # Generation commits before sending. A failed send can still resume
        # on redelivery, so only a receipt starts extraction early. After
        # one lease user facts can proceed without an unconfirmed draft.
        packet = OutboxEvent.payload
        confirmed = select(Message.id).where(
            Message.turn_id == packet["turn_id"].as_string(),
            Message.window_id == packet["window_id"].as_string(),
            Message.role == "actor", Message.delivery_confirmed_at.is_not(None),
            cast(Message.attempt, String) == packet["attempt"].as_string(),
        ).correlate(OutboxEvent).exists()
        conditions.append(or_(
            OutboxEvent.topic != "memory.extract",
            packet["read_confirmed_reply"].as_string().is_distinct_from("true"),
            packet["attempt"].as_string().is_(None),
            OutboxEvent.created_at <= now - timedelta(seconds=OUTBOX_LEASE_SECONDS),
            confirmed,
        ))
    if only_topic is not None:
        conditions.append(OutboxEvent.topic == only_topic)
    if exclude_topics:
        conditions.append(OutboxEvent.topic.not_in(tuple(exclude_topics)))
    async with session_scope() as session:
        row = (
            await session.execute(
                select(OutboxEvent)
                .where(*conditions)
                .order_by(OutboxEvent.created_at, OutboxEvent.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        row.state = "in_flight"
        row.processed_by = WORKER_ID
        row.available_at = now + timedelta(seconds=OUTBOX_LEASE_SECONDS)
        claim = OutboxClaim(
            event_id=str(row.id),
            topic=str(row.topic),
            payload=dict(row.payload or {}),
            attempts=int(row.attempts or 0),
            forget_generation=int(getattr(row, "forget_generation", 0) or 0),
            subject_id=getattr(row, "subject_id", None),
            diag_trace=getattr(row, "diag_trace", None),
            diag_operation=getattr(row, "diag_operation", None),
            reclaimed=row.last_error in {"lease_expired", "lease_released"},
            lease_until=row.available_at,
        )
        # 出 `async with` 即提交：handler 在**没有行锁**的事务外跑。
    return claim


async def settle_outbox_event(
    claim: OutboxClaim, *, ok: bool, error: str | None = None
) -> None:
    """短事务确认：成功→done；失败→按退避重排；到上限→dead。

    到 dead 时，若这是媒体读取事件，**同步终结对应的业务作业**（见下面注释）。
    """
    now = utcnow()
    went_dead = False
    retry_at: str | None = None
    async with session_scope() as session:
        row = await session.get(OutboxEvent, claim.event_id, with_for_update=True)
        if row is None:  # pragma: no cover - 事件被人工删掉
            diag.record("task", "outbox", "unknown", stage="ack", code="job_missing")
            return
        # 只有**当前**租约的所有者能确认。租约过期被别人回收以后，原认领者
        # 迟到的确认一律丢弃：宁可让这条事件多跑一次（至少一次），也不能让
        # 两个 worker 互相覆盖状态。
        if (str(row.state) != "in_flight" or str(row.processed_by or "") != WORKER_ID
                or (claim.lease_until is not None and row.available_at != claim.lease_until)):
            diag.record("task", "outbox", "skipped", stage="ack", code="lease_lost")
            logger.info("outbox 的租约已不属于本实例，跳过确认")
            return
        if ok:
            row.state = "done"
            row.processed_at = now
            row.last_error = None
        else:
            row.attempts = int(row.attempts or 0) + 1
            row.last_error = (error or "")[:500]
            if row.attempts < MAX_ATTEMPTS:
                delay = min(MAX_BACKOFF_SECONDS, 2 ** row.attempts)
                row.state = "pending"
                row.available_at = now + timedelta(seconds=delay)
                retry_at = row.available_at.isoformat()
            else:
                row.state = "dead"
                went_dead = True
            logger.warning("outbox 处理失败（第 %d 次）", row.attempts)

    # Only report an acknowledgement after the short transaction commits.
    # Acknowledging the queue never overrides a handler's business result.
    if ok:
        diag.record("task", "outbox", "recovered" if claim.attempts else "succeeded",
                    stage="ack", code="queue_acknowledged")
    elif went_dead:
        diag.record("task", "outbox", "failed", stage="ack", code="retry_exhausted", retryable=False)
    else:
        diag.record("task", "outbox", "retrying", stage="backoff", code="handler_failed",
                    next_retry_at=retry_at, retryable=True)

    # **到 dead 要同步终结业务作业**（裁决 §3.3）。
    #
    # 不终结的话媒体读取作业会永远停在 `pending`：用户看到"已安排，尚未读到
    # 结果"，而队列里什么都没有了——比报错更糟，因为它看起来像还在排队。
    #
    # 放在事务**外**：业务作业是另一张表，和这条事件的确认没有原子性要求
    # （事件已经 dead，重放由人来做；业务终态只是让用户看到确定的结论）。
    # 失败也不回滚事件确认——那会让一条已经放弃的事件又回到 pending。
    if went_dead and claim.topic in {MEDIA_READ_TOPIC, WORK_VIDEO_TOPIC}:
        call_id = str(dict(claim.payload or {}).get("call_id") or "")
        if call_id:
            try:
                from ling.domains.media.jobs import settle_dead_jobs

                await settle_dead_jobs(call_id=call_id)
            except Exception as exc:  # noqa: BLE001 - 收尾失败不影响事件确认
                diag.record("media", "video_read", "failed", stage="cleanup",
                            code="job_settle_failed", owner_only=True)
                logger.warning("outbox 到 dead，但终结业务作业失败：%s", type(exc).__name__)


async def mark_outbox_unhandled(claim: OutboxClaim) -> None:
    """没有注册 handler：标 ``unhandled`` 保留在库里，不静默丢弃。"""
    async with session_scope() as session:
        row = await session.get(OutboxEvent, claim.event_id, with_for_update=True)
        if row is None or str(row.state) != "in_flight":
            return
        row.state = "unhandled"
        row.processed_by = WORKER_ID
        row.last_error = f"没有注册 {claim.topic} 的处理器（W1/W2 模块尚未接入）"
    diag.record("task", "outbox", "failed", stage="dispatch",
                code="handler_missing", executed=False, retryable=False)


async def release_outbox_leases() -> int:
    """进程正常退出时主动释放自己的租约（不必等过期）。

    崩溃时走不到这里——那种情况由租约到期兜底。两边都留着：正常运行不该
    让重启后的 worker 白等 10 分钟，崩溃恢复也不能依赖"优雅退出"。
    """
    now = utcnow()
    async with session_scope() as session:
        result = await session.execute(
            update(OutboxEvent)
            .where(
                OutboxEvent.state == "in_flight",
                OutboxEvent.processed_by == WORKER_ID,
            )
            .values(
                state="pending",
                available_at=now,
                processed_by=None,
                last_error="lease_released",
            )
        )
        return int(getattr(result, "rowcount", 0) or 0)


async def drain_outbox(
    limit: int = 50,
    *,
    between_claims: Callable[[], Awaitable[None]] | None = None,
    exclude_topics: frozenset[str] = frozenset(),
    only_topic: str | None = None,
) -> int:
    """至少一次处理；消费方按事件 id 幂等。

    每次认领 = 一个短事务，handler 在事务外跑（见本节顶部"改之前/现在"）。
    `limit` 是"这一轮最多跑几条"，不是"一次锁几条"。

    `exclude_topics` / `only_topic` 见 `claim_next_outbox_event`：普通 worker
    排除慢媒体 topic，媒体 worker 只认它。**两个参数都要一路透传到认领查询**
    ——只在这里过滤是不够的：认领已经把行标成 in_flight 了，再"跳过"等于
    占着租约不干活，那条事件会白等一个租约周期。
    """
    await refresh_memory_router_if_stale()
    reclaimed = await reclaim_expired_outbox_leases()
    if reclaimed:
        logger.info("回收过期 outbox 租约 %d 条", reclaimed)
    processed = 0
    for _ in range(max(0, limit)):
        claim = await claim_next_outbox_event(
            exclude_topics=exclude_topics, only_topic=only_topic
        )
        if claim is None:
            break
        # The original key can contain an actor, date or message reference.
        # Lease reclamation does not increment attempts, so give each claim a
        # unique attempt_id even when the retry ordinal remains unchanged.
        run_id = diag.digest_ref(claim.event_id)
        with diag.scope(
            fresh=True, trace_id=claim.diag_trace, operation_id=claim.diag_operation or run_id,
            run_id=run_id, attempt_id=diag.new_ref(),
            task=claim.topic if claim.topic in HANDLERS else "unregistered",
            owner_only=True,
        ):
            diag.record("task", "outbox", "started", stage="claim", attempt=claim.attempts + 1,
                        code="lease_reclaimed" if claim.reclaimed else "")
            processed += int(await _run_claim(claim))
        # No lease, transaction or task context crosses the checkpoint.
        if between_claims:
            await between_claims()
    return processed


async def _run_claim(claim: OutboxClaim) -> bool:
    from ling.domains.memory.purge import bind_claim_fence, release_claim_fence

    fn = HANDLERS.get(claim.topic)
    if fn is None:
        await mark_outbox_unhandled(claim)
        return False
    # The forget generation belongs to the claim, not the mutable payload.
    fence_token = bind_claim_fence(
        topic=claim.topic,
        subject_id=claim.subject_id,
        generation=claim.forget_generation,
    )
    lease_token = reflection.active_lease.set(
        reflection.Lease(claim.event_id, WORKER_ID, claim.lease_until)
        if claim.topic in {exchange_reflection.TOPIC, "activity.intent.consider", "memory.extract", "memory.gist.refresh"}
        and claim.lease_until else None
    )
    started = time.monotonic()
    try:
        error = await _guarded(claim.topic, fn, claim.payload)
    except asyncio.CancelledError:
        diag.record("task", "outbox", "unknown", stage="execute", code="worker_interrupted")
        raise
    finally:
        reflection.active_lease.reset(lease_token)
        release_claim_fence(fence_token)
    if error is not None:
        diag.record("task", "outbox", "failed", stage="execute", code="handler_failed",
                    duration_ms=int((time.monotonic() - started) * 1000))
    try:
        await settle_outbox_event(
            claim,
            ok=error is None,
            error=None if error is None else type(error).__name__,
        )
    except Exception:
        diag.record("task", "outbox", "unknown", stage="ack", code="ack_unconfirmed")
        raise
    return error is None


async def run_forever(poll_seconds: float = 2.0) -> None:
    from ling.kernel.agenda_observation import install_default_agenda_sources

    install_default_agenda_sources()
    warn_deprecated_env()
    settings = get_settings()
    init_engine(settings)
    last_maintenance = 0.0
    last_alert_check = 0.0
    await init_memory_router()
    if not await wait_for_schema():
        diag.record("service", "worker", "failed", stage="startup", code="schema_unavailable")
        logger.error("数据库 schema 迟迟未就绪，worker 退出（由 Compose 重启策略重试）")
        await dispose_engine()
        raise SystemExit(1)
    await recover_dangling_turns()
    stop = asyncio.Event()
    receipt_task: asyncio.Task[None] | None = None
    receipt_run: _ReceiptRun | None = None

    def _stop(*_: object) -> None:
        if stop.is_set():
            return
        stop.set()
        if receipt_run is not None and receipt_run.lookup is not None:
            receipt_run.lookup.cancel()
        elif receipt_task is not None:
            receipt_task.cancel()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):  # pragma: no cover - 某些平台
            loop.add_signal_handler(sig, _stop)

    logger.info("worker 启动 env=%s handlers=%s", settings.env, sorted(HANDLERS))
    # 启动即投递一次维护任务，避免"刚部署还没到整点"的窗口
    try:
        await enqueue_maintenance()
        # 摘要重写跟维护同一个节奏：都是小时级、都不影响主回复，
        # 但**必须有调度来源**，否则 handler 等于不存在。
        await enqueue_window_summaries()
    except Exception as exc:  # noqa: BLE001 - 维护投递失败不阻塞主循环
        logger.warning("维护任务投递失败: %s", exc)

    # **媒体 worker 是同进程的第二条循环**（不是第二个进程）。
    #
    # 为什么必须在这里 create_task：主循环用 `exclude_topics` 把
    # `media.video.read` 排除掉了，如果没有人消费它，那条事件会**永远**停在
    # pending——入口返回 202「已安排，尚未读到结果」，而永远不会有结果。这比
    # 报错更糟：它看起来像还在排队。
    #
    # 传给它的是**主循环的 stop 事件**：一次 SIGTERM 同时停两条线，不用装
    # 第二套信号处理器，也不用重复 init（见 `_media_worker_loop` 的说明）。
    from ling.kernel.onebot_intake import run_sync
    from ling.kernel.onebot_ipc import report_worker
    from ling.kernel.work.runtime import run as run_work

    work_task = asyncio.create_task(run_work(stop, settings, lambda: _MEMORY_ROUTER), name="work-worker")
    intake_sync = asyncio.create_task(run_sync(settings), name="onebot-intake-worker")
    onebot_reports = asyncio.create_task(report_worker(settings), name="onebot-ipc-worker")
    media_task = asyncio.create_task(
        _media_worker_loop(stop, poll_seconds=poll_seconds), name="media-worker"
    )
    logger.info("媒体 worker 已随主循环启动（topic=media.video.read 并发=1）")
    shadow_task = None
    if settings.phone_shadow_enabled and _MEMORY_ROUTER is not None:
        from ling.kernel.phone_shadow import run as run_phone_shadow

        shadow_task = asyncio.create_task(run_phone_shadow(stop, settings, _MEMORY_ROUTER), name="phone-shadow")

    from contextlib import AsyncExitStack

    from ling.ops.event_archive import archive_events

    archive = AsyncExitStack()
    try:
        await archive.enter_async_context(archive_events("worker"))
        diag.record("service", "worker", "started", stage="startup")
        last_progress = None
        # 周期任务统一走注册表：加了一个 handler 就必须在 PERIODIC_JOBS
        # 里登记，否则 test_worker_dispatch 会红。这样"注册了但没人派发"
        # 在结构上就不可能——media.describe 和 self.timeline 就是这么白躺的。
        last_run: dict[str, float] = {}
        reconcile = next((job for job in PERIODIC_JOBS if job.topic == "delivery.reconcile"), None)

        async def dispatch(job: PeriodicJob, payload: dict) -> None:
            now = time.monotonic()
            with diag.scope(fresh=True, task=job.topic, run_id=diag.new_ref(), owner_only=True):
                # Frequent empty scans must not evict useful history.
                report_scan = job.interval >= 300 and job.topic != "embedding.backfill"
                if report_scan:
                    diag.record("task", "periodic", "started", stage="dispatch")
                failure = await _guarded(job.topic, job.run, payload)
                if failure is not None or report_scan:
                    diag.record("task", "periodic", "failed" if failure is not None else "succeeded",
                                stage="dispatch", code="handler_failed" if failure else "",
                                duration_ms=int((time.monotonic() - now) * 1000))

        async def run_due(job: PeriodicJob) -> None:
            now = time.monotonic()
            if job.topic in last_run and not _should_run_maintenance(last_run[job.topic], now, interval=job.interval):
                return
            last_run[job.topic] = now
            await dispatch(job, job.payload)

        # 主循环和计时器共享同一次认领。慢处理期间只有查证到期，续发仍等串行边界。
        # 在事件循环内先认领再 await，两个入口不会同时运行整批，也不会积攒待执行的 tick。
        next_query = next_recovery = 0.0

        async def check_receipts(*, background: bool = False) -> None:
            nonlocal next_query, next_recovery, receipt_run
            if reconcile is None or stop.is_set() or receipt_run is not None:
                return
            now = time.monotonic()
            query = now >= next_query
            recover = not background and now >= next_recovery
            if not (query or recover):
                return
            receipt_run = _ReceiptRun(query, recover, stop)
            try:
                await dispatch(reconcile, {**reconcile.payload, "_receipt_run": receipt_run})
            finally:
                deadline = time.monotonic() + reconcile.interval
                if query:
                    next_query = deadline
                if recover:
                    next_recovery = deadline
                receipt_run = None

        async def watch_receipts() -> None:
            while not stop.is_set():
                delay = poll_seconds if receipt_run is not None else min(poll_seconds, next_query - time.monotonic())
                try:
                    await asyncio.wait_for(stop.wait(), timeout=max(0.01, delay))
                except TimeoutError:
                    await check_receipts(background=True)

        await check_receipts()
        if reconcile is not None and not stop.is_set():
            receipt_task = asyncio.create_task(watch_receipts(), name="delivery-receipts")

        while not stop.is_set():
            await check_receipts()
            try:
                if _should_run_maintenance(last_maintenance, time.monotonic()):
                    await enqueue_maintenance()
                    await enqueue_window_summaries()
                    last_maintenance = time.monotonic()
            except Exception as exc:  # noqa: BLE001
                logger.warning("维护任务投递失败: %s", exc)
            for job in PERIODIC_JOBS:
                if stop.is_set():
                    break
                if job is not reconcile:
                    await check_receipts()
                    await run_due(job)
            await check_receipts()
            # 告警检查与维护分开计时：维护是小时级，告警要分钟级，
            # 否则"worker 刚挂"这类事要等一小时才发现。
            if _should_run_maintenance(last_alert_check, time.monotonic(), interval=ALERT_CHECK_SECONDS):
                try:
                    await check_and_notify_alerts()
                    last_alert_check = time.monotonic()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("告警检查异常: %s", exc)
            try:
                # **排除媒体 topic**：慢视频会把这条串行循环堵住，而撤回/摘要/
                # 日程都排在同一条队列上。媒体由 `_media_worker_loop` 这条
                # 独立循环消费（并发 1，见上面 create_task），两条线互不影响。
                await check_receipts()
                count = await drain_outbox(exclude_topics=MEDIA_EXCLUDED_FROM_MAIN_WORKER, between_claims=check_receipts)
                last_progress = _poll_progress("main_poll", last_progress)
                if count:
                    logger.info("outbox 处理 %d 条", count)
            except Exception as exc:  # noqa: BLE001 - worker 不能因一次失败退出
                diag.record("service", "worker", "failed", stage="main_poll", code="poll_failed")
                logger.error("outbox 轮询异常: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(stop.wait(), timeout=poll_seconds)
            except TimeoutError:
                continue
    finally:
        _stop()
        if receipt_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await receipt_task
        # 先停媒体线：它可能正卡在 `wait_for(stop.wait())` 或一次 drain 里。
        # `cancel()` 之后**必须 await**——不 await 的话任务可能还在跑，而
        # 下面已经 `dispose_engine()` 了，那条连接池被拆时会报一堆
        # "Event loop is closed"。`suppress(CancelledError)` 是因为这里正是
        # 我们自己取消的，那个异常是预期结果而不是错误。
        work_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await work_task
        intake_sync.cancel()
        onebot_reports.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await onebot_reports
        with contextlib.suppress(asyncio.CancelledError):
            await intake_sync
        media_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await media_task
        if shadow_task is not None:
            shadow_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await shadow_task
        # 正常退出时主动放掉自己持有的 outbox 租约：否则重启后的 worker 要
        # 白等一个租约周期（10 分钟）才补投。崩溃走不到这里，那种情况由
        # 租约到期兜底——两条路都要有，不能只依赖优雅退出。
        with contextlib.suppress(Exception):
            released = await release_outbox_leases()
            if released:
                logger.info("已释放 outbox 租约 %d 条", released)
        try:
            diag.record("service", "worker", "cancelled", stage="shutdown", code="worker_stopping")
            await archive.aclose()
        finally:
            await dispose_engine()
        logger.info("worker 已停止")


@dataclass(frozen=True)
class PeriodicJob:
    """一个周期性后台任务。

    存在的理由：handler 注册了却没有任何调度来源时，它**等于不存在**——
    代码在这儿、测试全绿、日志无异常，功能就是不发生。
    `media.describe` 和 `self.timeline` 都这样躺了很久
    （前者让整条媒体描述链路是死的，后者让她的时间线永远为空）。

    所以定时任务统一收进 `PERIODIC_JOBS`，配合
    `tests/unit/test_worker_dispatch.py` 的闸：
    **每个注册的 topic 必须出现在这里、`OUTBOX_TOPICS`、或
    `LEGACY_MANUAL_TOPICS` 三者之一**。
    """

    topic: str
    run: object  # async (payload: dict) -> None
    payload: dict
    interval: float


PERIODIC_JOBS: tuple[PeriodicJob, ...] = (
    # 决定要回之后**是否真的生成并投递**，看已发布配置
    # `group_reply_delivery_enabled`，不看 payload。
    # 这里曾经写死过 `{"shadow": True}`（群里她永远不开口），后来又写死成
    # `{"shadow": False}`——两次都是硬编码，用户没有开关可选。
    PeriodicJob("attention.tick", handle_attention_tick, {}, ATTENTION_TICK_SECONDS),
    PeriodicJob("embedding.backfill", handle_embedding_backfill, {}, EMBEDDING_BACKFILL_SECONDS),
    # 出站投递对账 + 续发。**独立 topic**：它只查 operations 表，
    # 与生活时间轴（life.schedule）互不依赖，不能塞进那边的循环。
    PeriodicJob(
        "delivery.reconcile",
        handle_delivery_reconcile,
        {},
        DELIVERY_RECONCILE_SECONDS,
    ),
    PeriodicJob("intent.tick", handle_intent_tick, {}, PROACTIVE_COLLECT_SECONDS),
    # 生活调度：只查 DB 到期边界（21:00 目标日、00:00 接缝、梦窗口、结算），
    # 到期才把真正干活的作业投进 outbox。**这里不调模型**。
    PeriodicJob("life.schedule", handle_life_schedule, {}, LIFE_SCHEDULE_SECONDS),
    PeriodicJob("schedule.observation-replan", handle_schedule_observation_replan, {}, LIFE_SCHEDULE_SECONDS),
    # `life.plan`（旧的"醒后排 1–3 件小事"）**不在这里**：新时间轴接管后，
    # 两套并行生成就是两份日程。它被移进 `LEGACY_MANUAL_TOPICS`，只剩手工
    # 触发；旧 `agenda_plans` 仍可读，手工小事仍走 AgendaService。
    PeriodicJob("life.tick", handle_life_tick, {}, LIFE_TICK_SECONDS),
    PeriodicJob("media.describe", handle_media_describe, {}, MEDIA_DESCRIBE_SECONDS),
    # 视频后台取证作业的**零模型**清理：排队超时→expired、租约过期→
    # 退回排队或记 unknown（按 `model_started_at` 分岔，见 jobs.py）。
    # 它只读作业表，不碰证据、不碰模型——"没有新作业的定时扫描必须零模型"。
    PeriodicJob(
        "media.read.cleanup",
        handle_media_read_cleanup,
        {},
        MEDIA_READ_CLEANUP_SECONDS,
    ),
    # 延后回复的到期扫描：**她主动选择"过一会儿再回"之后**，到点由这里
    # 认领并另开一个新逻辑轮次去回。
    #
    # 为什么是周期任务而不是 outbox topic：到期是**时间驱动**的，没有"某件事
    # 发生了"可以投递。幂等不靠事件重投，靠两道库级闸——
    # `uq_deferred_replies_source_turn`（同一轮只一条记录）+
    # `turns.uq_turn_client`（同一记录只建一个新轮次）。
    #
    # 扫描本身**零模型**（只查索引、回收租约、终结过期）；模型调用发生在认领
    # 之后的短事务外，一次扫描最多一条。这个区分有断言（空扫描时
    # `behavior_model_calls` 行数为 0）——它每 5 秒跑一次，一旦退化成"每次
    # 调一次模型"，账单会以 17280 次/天 的速度烧。
    PeriodicJob(
        "deferred.reply.sweep",
        handle_deferred_reply_sweep,
        {},
        DEFERRED_REPLY_SWEEP_SECONDS,
    ),
    # 收集阶段没有开关：它只登记候选，发不发由 proactive.dispatch 与
    # `proactive_delivery_enabled` 决定（见 handle_proactive_collect）。
    PeriodicJob("proactive.collect", handle_proactive_collect, {}, PROACTIVE_COLLECT_SECONDS),
    PeriodicJob("proactive.scheduled", handle_scheduled_contact, {}, LIFE_SCHEDULE_SECONDS),
    PeriodicJob("proactive.draft", handle_proactive_draft, {}, PROACTIVE_DRAFT_SECONDS),
    PeriodicJob("proactive.dispatch", handle_proactive_dispatch, {}, PROACTIVE_DISPATCH_SECONDS),
    PeriodicJob("session.purge", handle_session_purge, {}, SESSION_PURGE_SECONDS),
    # 记忆真删的清理阶段兜底：请求阶段会投一次 memory.purge，但那次投递
    # 可能失败、清理本身也可能失败。没有这个扫描，墓碑会永远停在 pending，
    # 而用户以为已经删干净了——这是"删除"链上唯一保证最终一致的东西。
    PeriodicJob(
        "memory.purge.sweep",
        handle_memory_purge_sweep,
        {},
        MEMORY_PURGE_SECONDS,
    ),
    PeriodicJob("self.timeline", handle_self_timeline, {}, SELF_TIMELINE_SECONDS),
)

#: 普通 worker **不认领**的 topic：它们慢（分钟级），放进串行循环会把整条
#: 队列堵死。每一个都必须有专用 worker 消费，否则事件会永远 pending。
MEDIA_EXCLUDED_FROM_MAIN_WORKER = frozenset(MEDIA_CONSUMER_TOPICS)

# 由 outbox 投递的 topic（不是周期任务，是事件驱动）。
# `schedule.*` / `dream.*` / `sleep.*` 由 `life.schedule` 在到期边界投递，
# 真正的模型调用发生在这些 handler 里（认领事务之外，见 outbox 小节）。
OUTBOX_TOPICS: frozenset[str] = frozenset({
    "living.project",
    "qq.action.reserved",
    "qq.action.observed",
    "qq.action.check_claim",
    PLUGIN_COMPLETED_TOPIC,
    "commitment.dispatch",
    # 已确认送达后由 activity_promises.offer 入队，无定时扫描。
    "activity.notice.recognize",
    "work.notice.recognize",
    "life.bedtime",
    "activity.intent.consider",
    "activity.intent.step",
    "proactive.scheduled",  # 原样表达会在开始时唤醒定时联系任务
    "private_practice.run",
    "dream.generate",
    "livestream.decide",
    "livestream.speech",
    "memory.archive",
    "memory.extract",
    "memory.gist.refresh",
    exchange_reflection.TOPIC,
    GROUP_JARGON_TOPIC,
    # 真删的清理阶段：由 `POST /v1/memory/forget` 在**同一事务**里投递。
    # 不能做成周期任务——墓碑 id 在 payload 里，清理要跟着那次请求走。
    # 它与 `memory.purge.sweep` 互补：一条保证"请求必然触发立即清理"，
    # 一条保证"投递失败/清理失败也迟早会被捡起来"。
    "memory.purge",
    "memory.shared_arrangement",
    "relationship.update",
    "schedule.outline",
    "schedule.refine",
    # 聊天里的临时提议：会话层在消息落库时投递（见
    # `domains/conversation/service.add_message` 的接入点），handler 在这里跑
    # 硬门 + 意愿模型 + 局部修订。**不是**周期任务：没有提议就没有事件。
    "schedule.replan",
    "schedule.observation-replan",
    "schedule.seam",
    "sleep.settle",
    # 睡眠期记忆整理：由 `life.schedule` 在**预计入睡后 30 分钟**投递，
    # 一晚一条（幂等键 = sleep_date）。确定性、零模型。
    "memory.consolidate",
    "window.summary",
    # 视频后台取证（裁决 §3.3）。由入口端点同事务投递，**由专用媒体 worker
    # 消费**：普通 worker 在 `run_forever` 里用 `exclude_topics` 排除它，
    # 否则一条慢视频会把撤回/摘要/日程全堵在后面。
    MEDIA_READ_TOPIC,
    WORK_VIDEO_TOPIC,
    STICKER_TAG_TOPIC,
})

# **只保留手工触发**的 handler。注册它们不是为了自动跑，而是为了：
# - 运维/接口能显式重放一次（旧数据修复、排查）；
# - 派发闸门能区分"忘了接调度"和"有意不接"——两者长得一模一样，
#   所以必须在代码里写出意图，而不是让 handler 独自躺着。
# `life.plan` 在这里的理由：新时间轴（`life.schedule` + `day_plans`）已经
# 接管"今天/明天做什么"，旧路径再自动生成就是第二份日程。
LEGACY_MANUAL_TOPICS: frozenset[str] = frozenset({"life.plan"})


# New requests go through activity.intent.consider. Keep draining old installations.
LEGACY_OUTBOX_TOPICS = frozenset({"desktop.activity.decide"})


def dispatch_manifest() -> dict[str, tuple[str, ...]]:
    """核对当前进程的装配，只返回主题和触发方式，不执行任务。"""
    periodic: set[str] = set()
    for job in PERIODIC_JOBS:
        if job.topic in periodic or HANDLERS.get(job.topic) is not job.run or job.interval <= 0:
            raise ValueError(f"周期任务重复或绑定无效 {job.topic}")
        periodic.add(job.topic)
    media = set(MEDIA_CONSUMER_TOPICS)
    if len(media) != len(MEDIA_CONSUMER_TOPICS) or media != MEDIA_EXCLUDED_FROM_MAIN_WORKER or not media <= OUTBOX_TOPICS:
        raise ValueError(f"媒体任务与主队列排除项不一致 {sorted(media | MEDIA_EXCLUDED_FROM_MAIN_WORKER)}")
    sources = {
        "periodic": periodic, "outbox": OUTBOX_TOPICS - media, "media": media,
        "legacy": LEGACY_OUTBOX_TOPICS, "manual": LEGACY_MANUAL_TOPICS,
    }
    topics = set(HANDLERS).union(*sources.values())
    manifest = {}
    for topic in sorted(topics):
        kinds = tuple(kind for kind, names in sources.items() if topic in names)
        if topic not in HANDLERS or not kinds:
            raise ValueError(f"缺少后台任务处理器或派发来源 {topic}")
        if len(kinds) > 1 and kinds != ("periodic", "outbox"):
            raise ValueError(f"后台派发来源冲突 {topic}")
        manifest[topic] = kinds
    return manifest


async def _guarded(name: str, fn, payload: dict) -> BaseException | None:  # noqa: ANN001
    """跑一个后台任务，失败只记日志并**返回**异常（不抛）。

    每件事各自隔离：原来四件事共用一个 try，收集器一炸后面全跳过，
    而它们彼此无关。后台任务之间**不该有隐式依赖**。

    返回异常而不是 None/True：outbox 的确认步骤要拿"这次到底成没成"决定
    done / 退避重排。周期任务的调用方忽略返回值即可，语义不变。
    """
    try:
        await fn(payload)
    except Exception as exc:  # noqa: BLE001 - worker 不能因一次失败退出
        logger.warning("%s异常: %s", name if name in HANDLERS else "后台任务", type(exc).__name__)
        return exc
    return None


def registered_topics() -> list[str]:
    return sorted(HANDLERS)


def main() -> None:
    dispatch_manifest()
    asyncio.run(run_forever())


if __name__ == "__main__":
    main()
